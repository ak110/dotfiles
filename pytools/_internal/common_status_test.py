import secrets
import subprocess
import typing
from unittest import mock

import psutil
import pytest
from agent_toolkit._testing.process_observation import ObservedProcess

from pytools._internal import common


@pytest.mark.parametrize("name_available", [True, False])
def test_unreaped_direct_child_reports_identity_not_argv(monkeypatch, name_available: bool) -> None:
    marker = secrets.token_hex()
    child = mock.Mock(pid=1234, args=["tool", marker])
    child.poll.return_value = None
    observed = mock.Mock(pid=1234)
    observed.children.return_value = []
    if name_available:
        observed.name.return_value = "tool"
    else:
        observed.name.side_effect = psutil.AccessDenied
    monkeypatch.setattr(psutil, "Process", lambda _pid: observed)
    monkeypatch.setattr(common, "_reclaim_targets", lambda _targets: [])
    monkeypatch.setattr(common, "_reap_owned_child", lambda _child: False)
    residual, _ = common.stop_owned_process(child)
    if any(marker in value for value in residual):
        pytest.fail("直接の子の引数が回収診断にある", pytrace=False)
    assert residual == [f"1234: {'tool' if name_available else '実行ファイル名を取得できない'}"]


@pytest.mark.parametrize("observation", ["running", "zombie", "dead", "pid-reused", "access-denied"])
def test_stop_process_tree_keeps_owned_wait_and_reports_only_live_descendants(monkeypatch, observation):
    child = ObservedProcess(state=observation, arguments=("fake-descendant",))
    parent = ObservedProcess(pid=2147483001, state="zombie", descendants=[child])

    class OwnedPopen:
        pid = parent.pid
        args = ("fake-owner",)
        returncode: int | None = None
        waits = []

        def wait(self, *, timeout=None):
            self.waits.append(timeout)
            self.returncode = 0
            return 0

        def poll(self):
            return self.returncode

        def kill(self):
            pytest.fail("終了した所有Popenへ強制終了を追加した")

    owned = OwnedPopen()
    clock = [0.0]

    def advance(_seconds, **_kwargs):
        clock[0] += 5.0

    monkeypatch.setattr(psutil, "Process", lambda _pid, **_kwargs: parent)
    monkeypatch.setattr(common.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(common.time, "sleep", advance)
    residual = common.stop_owned_process(typing.cast(subprocess.Popen, owned))[0]
    assert residual == ([f"{child.pid}: {child.name()}"] if observation == "running" else [])
    assert all("fake-descendant" not in description for description in residual)
    assert child.calls == (["terminate", "kill"] if observation == "running" else ["terminate"])
    assert len(owned.waits) == 1 and owned.returncode == 0
