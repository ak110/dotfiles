import subprocess
import typing
from unittest import mock

import psutil
import pytest

from agent_toolkit._common import process_tree
from agent_toolkit._testing import process_snapshot

pytestmark = pytest.mark.windows


def test_run_with_timeout_raises_reclaim_error_and_retry_reclaims_same_target(monkeypatch):
    process = mock.Mock(pid=900001, args=["owned"], stdin=None, stdout=None, stderr=None)
    process.poll.return_value = None
    process.communicate.side_effect = subprocess.TimeoutExpired(["owned"], 0.05)
    owned = process_snapshot.fake_process(900002, 900001)

    def leave_survivor(_process, **kwargs):
        process.poll.return_value = 0
        return process_tree.ReclaimError(["900002: survivor"], [owned], context=kwargs["context"])

    monkeypatch.setattr(subprocess, "Popen", mock.Mock(return_value=process))
    monkeypatch.setattr(process_tree, "stop_owned_process", leave_survivor)
    with pytest.raises(process_tree.ReclaimError) as raised:
        process_tree.run_with_timeout(["owned"], timeout=0.05)
    error = raised.value
    assert not isinstance(error, (subprocess.SubprocessError, OSError))
    assert isinstance(error.__cause__, subprocess.TimeoutExpired)
    assert error.processes == [owned]

    def reclaim(root, **kwargs):
        assert root is None and kwargs["known"] == [owned]
        owned.kill()
        return process_tree.TreeStopResult([owned], [], [])

    monkeypatch.setattr(process_tree, "stop_tree", reclaim)
    assert error.retry() == []
    assert not owned.is_running()


@pytest.mark.parametrize(
    ("failing_call", "final_wait_error"),
    [
        ("wait", subprocess.TimeoutExpired("child", 5)),
        ("wait", OSError("wait failed")),
        ("kill", OSError("kill failed")),
    ],
    ids=["wait-timeout", "wait-oserror", "kill-oserror"],
)
def test_unconfirmed_final_wait_keeps_reclaim_error(monkeypatch, failing_call, final_wait_error):
    process = mock.Mock(pid=1234, args=["child"], stdin=None, stdout=None, stderr=None)
    process.poll.return_value = None
    process.communicate.side_effect = subprocess.TimeoutExpired("child", 1)
    getattr(process, failing_call).side_effect = final_wait_error
    owned = mock.Mock(pid=1234)

    def leave_child(_process: subprocess.Popen, **kwargs) -> process_tree.ReclaimError:
        return process_tree.ReclaimError(["1234: child"], [owned], context=kwargs["context"])

    monkeypatch.setattr(subprocess, "Popen", mock.Mock(return_value=process))
    monkeypatch.setattr(process_tree, "stop_owned_process", leave_child)
    with pytest.raises(process_tree.ReclaimError) as raised:
        process_tree.run_with_timeout(["child"], timeout=1)
    assert raised.value.processes == [owned]
    assert raised.value.residual == ["1234: child"]


@pytest.mark.parametrize(
    ("status", "kill_error", "unresolved", "expected"),
    [
        (psutil.STATUS_DISK_SLEEP, None, [], True),
        (psutil.STATUS_ZOMBIE, None, [], True),
        (psutil.STATUS_RUNNING, None, [], False),
        (psutil.STATUS_DISK_SLEEP, psutil.AccessDenied(900001), [], False),
        (psutil.STATUS_DISK_SLEEP, None, ["一時停止できない"], False),
    ],
    ids=["kernel-wait", "zombie-leader", "running", "kill-refused", "unresolved"],
)
def test_reclaim_error_tells_a_late_exit_from_a_process_that_keeps_running(status, kill_error, unresolved, expected):
    process = process_snapshot.unkillable_process(status, kill_error=kill_error)
    error = process_tree.ReclaimError(["900001: 回収未確認"], [process], context="fixture", unresolved=unresolved)
    assert error.only_waits_in_kernel() is expected


def test_retry_keeps_unconfirmed_generation_stop(monkeypatch):
    target = mock.Mock(pid=1234)
    error = process_tree.ReclaimError(["1234: child"], [target], context="fixture")
    calls: list[list[object]] = []

    def stop_tree(root, **kwargs) -> process_tree.TreeStopResult:
        assert root is None
        calls.append(list(kwargs["known"]))
        unresolved = ["一時停止できない"] if len(calls) == 1 else []
        return process_tree.TreeStopResult([target], [], unresolved)

    monkeypatch.setattr(process_tree, "stop_tree", stop_tree)
    assert error.retry() == ["生成の停止を確認できない: 一時停止できない"]
    assert error.retry() == ["生成の停止を確認できない: 一時停止できない"]
    assert calls == [[target], [target]]


def test_retry_keeps_unreaped_direct_child(monkeypatch):
    class StuckChild:
        pid = 4321
        args = ["fixture-child"]

        def __init__(self) -> None:
            self.reaped = False

        def wait(self, timeout=None):
            if not self.reaped:
                raise subprocess.TimeoutExpired(self.args, timeout or 0)
            return 0

        def kill(self) -> None:
            pass

        def poll(self):
            return 0 if self.reaped else None

    child = StuckChild()
    monkeypatch.setattr(process_tree, "RECLAIM_TIMEOUT_SECONDS", 0)

    monkeypatch.setattr(process_tree, "stop_tree", lambda *_args, **_kwargs: process_tree.TreeStopResult([], [], []))
    error = process_tree.ReclaimError(
        ["4321: 回収未確認"], [], context="fixture", child=typing.cast(subprocess.Popen[typing.Any], child)
    )
    assert error.retry() == ["4321: 回収未確認"]
    child.reaped = True
    assert not error.retry()
    assert error.child is None
