import contextlib
import ctypes
import ctypes.wintypes
import logging
import subprocess
import sys
from unittest import mock

import psutil
import pytest

from agent_toolkit._common import process_scan, process_tree
from agent_toolkit._testing import process_snapshot

pytestmark = pytest.mark.windows


@pytest.mark.cpu_limit(
    3.0,
    reason=(
        "既知cohortの全終了を検収し、不要な全OS再走査による"
        + "タイムアウトを防ぐ。 実Python親1つの正常終了と保持済み世代を"
        + "使い、不要な全OS再走査を拒否する。Windows同種CPU2.203"
        + "秒。"
    ),
)
@pytest.mark.parametrize("listed_after_exit", [False, True], ids=["observed-exit", "listed-after-exit"])
def test_retained_root_cohort_can_finish_normally(monkeypatch, listed_after_exit):
    with (
        subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.readline()"], stdin=subprocess.PIPE) as parent,
        process_tree.ProcessIdentityPins() as pins,
    ):
        known = process_tree.collect_descendants(parent.pid, pins=pins, include_root=True)
        assert parent.pid in {process.pid for process in known}
        assert parent.stdin is not None
        parent.stdin.close()
        assert parent.wait() == 0
        monkeypatch.setattr(process_scan, "scan_descendants", lambda *_args, **_kwargs: pytest.fail("終了済み所有の再走査"))
        observed = psutil.Process.is_running
        with (
            mock.patch.object(psutil.Process, "is_running", lambda target: target.pid == parent.pid or observed(target))
            if listed_after_exit
            else contextlib.nullcontext()
        ):
            assert process_tree.stop_owned_process(parent, context="既知の起点", known=known, pins=pins) is None
        assert not process_tree.wait_until_released(known, timeout=process_tree.RECLAIM_TIMEOUT_SECONDS)


@pytest.mark.parametrize("ownership", ["unknown", "known", "finished"])
@pytest.mark.parametrize("depth", [1, 2])
@pytest.mark.cpu_limit(
    8.0,
    reason=(
        "起点をwaitした後も既知の子を回収し、未観測の所有を成功へ変換しない"
        + "。 実親子の深さ1/2と既知/未知/終了済みを区別し、未知の所有を成功"
        + "へ変換しない。Windows CPU最大3.750秒。"
    ),
)
def test_owned_stop_after_parent_exit_preserves_known_or_unconfirmed_ownership(ownership, depth):
    leaf = "import time; time.sleep(30)"
    middle = (
        f"import subprocess,sys; child=subprocess.Popen([sys.executable,'-c',{leaf!r}]); "
        "print(child.pid,flush=True); sys.stdin.readline()"
    )
    source = (
        middle
        if depth == 1
        else (
            f"import subprocess,sys; middle=subprocess.Popen([sys.executable,'-c',{middle!r}], "
            "stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True); "
            "print(middle.stdout.readline(),end='',flush=True); sys.stdin.readline(); "
            "middle.stdin.close(); middle.wait(timeout=10)"
        )
    )
    with contextlib.ExitStack() as cleanup:
        parent = cleanup.enter_context(
            subprocess.Popen(
                [sys.executable, "-c", source],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
        )
        assert parent.stdout is not None and parent.stdin is not None
        child = psutil.Process(int(parent.stdout.readline()))
        cleanup.callback(process_tree.stop_tree, None, known=[child], timeout=1)
        with process_tree.ProcessIdentityPins() as pins:
            known = process_tree.collect_descendants(parent.pid, pins=pins)
            assert child.pid in {target.pid for target in known}
            parent.stdin.write("exit\n")
            parent.stdin.flush()
            assert parent.wait() == 0
            if ownership == "finished":
                assert not process_tree.stop_tree(
                    None, known=known, pins=pins, timeout=process_tree.RECLAIM_TIMEOUT_SECONDS
                ).residual
            result = process_tree.stop_owned_process(
                parent, context="起点終了試験", known=() if ownership == "unknown" else known, pins=pins
            )
            if ownership == "unknown":
                assert result is not None and result.unresolved
                assert result.retry(timeout=0.1)
                assert child.is_running()
            else:
                assert result is None
                assert not process_tree.wait_until_released(known, timeout=process_tree.RECLAIM_TIMEOUT_SECONDS)


@pytest.mark.parametrize("has_descendant", [False, True], ids=["exited-leaf", "unretained-parent"])
def test_stop_tree_keeps_unretained_generation_unresolved(monkeypatch, has_descendant):
    root, leaf, descendant = (
        mock.Mock(pid=900001),
        mock.Mock(pid=900002, info={"ppid": 900001}),
        mock.Mock(pid=900003, info={"ppid": 900002}),
    )
    for index, process in enumerate((root, leaf, descendant), start=1):
        process.create_time.return_value = float(index)
        process.is_running.return_value = False
        process.cmdline.return_value = ["owned"]
    pins = mock.Mock()
    pins.retain.side_effect = lambda process: process is root
    entries = [leaf, descendant] if has_descendant else [leaf]
    process_snapshot.replace(monkeypatch, entries)
    monkeypatch.setattr(sys, "platform", "win32")
    result = process_tree.stop_tree(root, pins=pins, timeout=0)
    assert {process.pid for process in result.targets} == {root.pid, leaf.pid}
    assert not result.residual
    assert result.unresolved
    descendant.suspend.assert_not_called()
    descendant.kill.assert_not_called()


def test_stop_tree_retains_leaf_before_it_spawns_and_exits(monkeypatch):
    root = mock.Mock(pid=900001)
    spawner = mock.Mock(pid=900002, info={"ppid": root.pid})
    holder = mock.Mock(pid=900003, info={"ppid": spawner.pid})
    for number, process in enumerate((root, spawner, holder), 1):
        process.create_time.return_value = float(number)
        process.is_running.return_value = True
        process.status.return_value = psutil.STATUS_RUNNING
        process.cmdline.return_value = ["owned"]

        def kill(target=process, **_kwargs):
            target.is_running.return_value = False

        process.kill.side_effect = kill
    held: set[int] = set()
    before_spawn: list[int] = []
    entries = [spawner]
    pins = mock.Mock()

    def retain(process, **_kwargs):
        if process.is_running():
            held.add(process.pid)
        return process.pid in held

    pins.retain.side_effect = retain
    original = process_scan.scan_descendants

    def scan(parents, **kwargs):
        found = original(parents, **kwargs)
        if not before_spawn:
            before_spawn.extend(sorted(held))
            entries.append(holder)
            spawner.is_running.return_value = False
        return found

    monkeypatch.setattr(process_scan, "scan_descendants", scan)
    process_snapshot.replace(monkeypatch, entries)
    monkeypatch.setattr(sys, "platform", "win32")
    result = process_tree.stop_tree(root, pins=pins, timeout=0)
    assert before_spawn == [root.pid, spawner.pid]
    assert {process.pid for process in result.targets} == {root.pid, spawner.pid, holder.pid}
    assert not result.residual and not result.unresolved
    assert not holder.is_running()


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_stop_tree_does_not_adopt_children_of_an_exited_pid_generation(monkeypatch, platform):
    kernel = mock.Mock()
    kernel.OpenProcess.return_value = 0
    monkeypatch.setattr(ctypes, "WinDLL", mock.Mock(return_value=kernel), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 87, raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    parent = mock.Mock(pid=900001)
    parent.create_time.return_value = 1.0
    parent.is_running.return_value = False
    parent.status.return_value = psutil.STATUS_DEAD
    parent.cmdline.return_value = ["owned"]
    foreign = mock.Mock(pid=900002, info={"ppid": parent.pid})
    foreign.create_time.return_value = 3.0
    foreign.status.return_value = psutil.STATUS_RUNNING
    foreign.is_running.return_value = True
    foreign.cmdline.return_value = ["unrelated"]
    process_snapshot.replace(monkeypatch, [foreign])
    result = process_tree.stop_tree(parent, timeout=0)
    assert foreign not in result.targets
    foreign.suspend.assert_not_called()
    foreign.terminate.assert_not_called()
    foreign.kill.assert_not_called()


@pytest.mark.parametrize(
    ("same_generation", "handle", "running"), [(False, 0, False), (False, 123, False), (True, 123, True), (True, 123, False)]
)
def test_windows_parent_handle_is_checked_and_closed(monkeypatch, caplog, same_generation, handle, running):
    kernel = mock.Mock()
    kernel.OpenProcess.return_value = handle

    def times(_handle, creation, *_args, **_kwargs):
        ticks = 116444736000000000 + (10000000 if same_generation else 20000000)
        timestamp = ctypes.cast(creation, ctypes.POINTER(ctypes.wintypes.FILETIME)).contents
        timestamp.dwLowDateTime = ticks & 0xFFFFFFFF
        timestamp.dwHighDateTime = ticks >> 32
        return True

    kernel.GetProcessTimes.side_effect = times
    monkeypatch.setattr(ctypes, "WinDLL", mock.Mock(return_value=kernel), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 87, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    process = mock.Mock(pid=42)
    process.create_time.return_value = 1.0
    process.is_running.return_value = running
    caplog.set_level(logging.INFO)
    with pytest.raises(RuntimeError, match="列挙失敗"), process_scan.retain_windows_process(process) as retained:
        assert retained is same_generation
        kernel.CloseHandle.assert_not_called()
        raise RuntimeError("列挙失敗")
    kernel.OpenProcess.assert_called_once_with(0x1000, False, process.pid)
    if not handle:
        assert "reason=open-process error=87" in caplog.text
        assert {record.levelno for record in caplog.records} == {logging.INFO}
    elif not same_generation:
        assert "reason=creation-time" in caplog.text
        assert "handle_created_at=2.0" in caplog.text
    else:
        assert "Windows親世代保持診断" not in caplog.text
    if handle:
        kernel.CloseHandle.assert_called_once_with(handle)
    else:
        kernel.CloseHandle.assert_not_called()


def test_windows_retention_diagnostic_keeps_snapshot_children(monkeypatch, caplog):
    parent = mock.Mock(pid=900001)
    parent.create_time.return_value = 1.0
    parent.is_running.return_value = False
    parent.cmdline.return_value = ["owned"]
    child = mock.Mock(pid=900002, info={"ppid": parent.pid})
    child.create_time.return_value = 2.0
    unrelated = mock.Mock(pid=900003, info={"ppid": 0})
    pins = mock.Mock()
    pins.retain.return_value = False
    process_snapshot.replace(monkeypatch, [child, unrelated])
    monkeypatch.setattr(process_scan, "identity", lambda pid, **_kwargs: {"pid": pid, "status": "observed"})
    monkeypatch.setattr(sys, "platform", "win32")
    result = process_tree.stop_tree(parent, pins=pins, timeout=0)
    assert result.targets == [parent]
    assert not result.residual
    assert result.unresolved == ["pid 900001 の親世代を終了前に保持できなかった"]
    assert "stage=known" in caplog.text
    assert "snapshot_present=False" in caplog.text
    assert "'snapshot_ppid': 900001" in caplog.text
    assert "900002" in caplog.text
    assert "900003" not in caplog.text
    for process in (child, unrelated):
        process.suspend.assert_not_called()
        process.terminate.assert_not_called()
        process.kill.assert_not_called()
