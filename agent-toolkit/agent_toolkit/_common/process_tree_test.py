import contextlib
import os
import pathlib
import secrets
import subprocess
import sys
import time
from collections.abc import Generator
from unittest import mock

import psutil
import pytest

from agent_toolkit._common import process_scan, process_tree
from agent_toolkit._testing import helpers, late_descendant, process_snapshot

pytestmark = pytest.mark.windows


def test_unreaped_direct_child_and_retry_do_not_report_argv(monkeypatch) -> None:
    marker = secrets.token_hex()
    child = mock.Mock(pid=1234, args=["tool", marker])
    child.poll.return_value = None
    result = mock.Mock(residual=[], targets=[], unresolved=[])
    result.descriptions.return_value = []
    monkeypatch.setattr(process_tree, "stop_tree_by_pid", lambda *_args, **_kwargs: result)
    monkeypatch.setattr(process_tree, "stop_tree", lambda *_args, **_kwargs: result)
    monkeypatch.setattr(process_tree, "_reap_owned_child", lambda _child: False)
    monkeypatch.setattr(psutil, "Process", lambda _pid: mock.Mock(pid=1234))
    failure = process_tree.stop_owned_process(child, context="検証")
    assert failure is not None
    for value in (str(failure), *failure.residual, *failure.retry()):
        if marker in value:
            pytest.fail("直接の子の引数が回収診断にある", pytrace=False)
        assert "1234" in value and "回収未確認" in value


@pytest.mark.parametrize(
    ("status", "kill_error", "allowed", "stopped"),
    [
        (psutil.STATUS_DISK_SLEEP, None, True, True),
        (psutil.STATUS_DISK_SLEEP, None, False, False),
        (psutil.STATUS_DISK_SLEEP, psutil.AccessDenied(900001), True, False),
        (psutil.STATUS_RUNNING, None, True, False),
    ],
    ids=["kernel-wait", "not-allowed", "kill-refused", "running"],
)
def test_only_killed_processes_waiting_in_the_kernel_count_as_stopped(monkeypatch, status, kill_error, allowed, stopped):
    monkeypatch.setattr(process_tree, "KERNEL_WAIT_SECONDS", 0.05)
    process = process_snapshot.unkillable_process(status, kill_error=kill_error)
    process_snapshot.replace(monkeypatch, [])
    pins = mock.Mock(retain=mock.Mock(return_value=True))
    expected = [] if stopped else [process]
    assert process_tree.stop_tree(process, pins=pins, timeout=0.2, allow_kernel_wait=allowed).residual == expected
    assert process_tree.reclaim_processes([process], timeout=0.2, allow_kernel_wait=allowed) == expected


@pytest.mark.skipif(os.name == "nt", reason="Windowsの停止に終了要求の猶予はない")
@pytest.mark.parametrize(
    ("status", "is_graced", "shortened"),
    [(psutil.STATUS_DISK_SLEEP, True, True), (psutil.STATUS_DISK_SLEEP, False, False), (psutil.STATUS_SLEEPING, True, False)],
    ids=["graced", "descendant", "sleeping"],
)
def test_grace_is_shortened_only_while_the_graced_process_waits_in_the_kernel(monkeypatch, status, is_graced, shortened):
    clock = [0.0]
    killed: list[float] = []
    monkeypatch.setattr(process_tree.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(process_tree.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    process = process_snapshot.unkillable_process(status)

    def kill() -> None:
        killed.append(clock[0])
        process.is_running.return_value = False

    process.kill.side_effect = kill
    process_snapshot.replace(monkeypatch, [])
    pins = mock.Mock(retain=mock.Mock(return_value=True))
    graced = process if is_graced else process_snapshot.fake_process(900002, 0)
    assert not process_tree.stop_tree(process, pins=pins, timeout=5, graced=graced).residual
    assert (killed[0] < 2) is shortened


@pytest.mark.skipif(sys.platform != "win32", reason="終了済み親のWindowsのカーネルハンドルを検証する")
@pytest.mark.cpu_limit(
    4.75,
    reason=(
        "Windowsの実際のカーネルハンドルを保持した終了済み親から子を回収する代表例。親1と子1が必要で、CPU合計最大実測2.141秒。"
    ),
)
def test_stop_tree_reclaims_children_of_exited_parent_with_retained_handle(tmp_path):
    with _reporting_root(tmp_path) as parent:
        descendants = parent.children(recursive=True)
        try:
            with process_scan.retain_windows_process(parent) as retained:
                assert retained
                parent.kill()
                parent.wait()
                # 負荷の高いWindows CIでは、強制終了した子の消滅までに1秒を超えることがある（約2.2秒を観測）。
                # pyfltr: allow-comment(外部制約)
                result = process_tree.stop_tree(parent, timeout=process_tree.RECLAIM_TIMEOUT_SECONDS)
                assert not result.residual and not result.unresolved
                assert not _still_holding_resources(descendants)
        finally:
            process_tree.stop_tree(None, known=descendants, timeout=1)


@pytest.mark.cpu_limit(
    4.75,
    reason=("実OSの列挙後に生成した子孫の資源解放と、木の外の1プロセスの生存を同時に確認する代表例。Windows CPU合計2.219秒。"),
)
def test_stop_tree_keeps_unrelated_process_while_reclaiming_late_descendants(tmp_path, monkeypatch):
    with late_descendant.held_process(tmp_path) as unrelated:
        with process_tree.process_scope(late_descendant.cli_command(tmp_path)) as owned:
            late_descendant.wait_spawner(tmp_path)
            late_descendant.arm(tmp_path, monkeypatch.setattr)
            assert process_tree.stop_process_tree(owned) == []
        late_descendant.assert_released(tmp_path)
        assert unrelated.poll() is None


@pytest.mark.cpu_limit(
    4.5,
    reason=(
        "psutilの実Processキャッシュへ旧世代を与え、現在の実子を回収するAPI境界。自然なPID再利用を待たず親1と"
        "子1で確認し、Windows CPU合計2.031秒。"
    ),
)
def test_stop_tree_reclaims_child_despite_cached_pid_generation(tmp_path, monkeypatch):
    with _reporting_root(tmp_path) as root:
        descendants = root.children(recursive=True)
        # psutil 7.2のprocess_iterはPIDごとにProcessを再利用し、Windowsではppidもキャッシュする。
        # pyfltr: allow-comment(外部制約)
        for child in descendants:
            stale = psutil.Process(child.pid)
            monkeypatch.setattr(stale, "_create_time", 0.0)
            monkeypatch.setattr(stale, "_ident", (child.pid, 0.0))
            monkeypatch.setattr(stale, "_ppid", 99999999)
            monkeypatch.setitem(vars(psutil)["_pmap"], child.pid, stale)
        try:
            result = process_tree.stop_tree(root, timeout=process_tree.RECLAIM_TIMEOUT_SECONDS)
            assert {child.pid for child in descendants} <= {target.pid for target in result.targets}
            assert not result.residual and not result.unresolved
            assert not _still_holding_resources(descendants)
        finally:
            process_tree.stop_tree(None, known=descendants, timeout=1.0)


@pytest.mark.cpu_limit(
    5.0,
    reason=(
        "本体例外時は起点の終了後も既知子孫を回収し、残存は再試行可能にする。 "
        + "実親子2つの本体例外で既知cohortを回収し、模擬残存だけ再試行する"
        + "。Windows CPU最大2.203秒。"
    ),
)
@pytest.mark.parametrize("parent_exits", [False, True])
@pytest.mark.parametrize("residual", [False, True])
def test_process_scope_exception_reclaims_known_cohort(tmp_path, monkeypatch, parent_exits, residual):
    release = tmp_path / "child.release"
    known: list[psutil.Process] = []
    stop = process_tree.stop_owned_process
    pins = process_tree.ProcessIdentityPins()

    def leave_owned(_process, **kwargs):
        return process_tree.ReclaimError(["owned child"], known, context=kwargs["context"])

    try:
        with (
            pytest.raises(process_tree.ReclaimError if residual else ValueError) as raised,
            process_tree.process_scope(
                [sys.executable, "-c", _parent_source(late_descendant.held_source(release), tmp_path / "parent.release")],
                known=known,
                pins=pins,
            ) as parent,
        ):
            _wait_for_ready_marker(release.with_suffix(".ready"))
            known.extend(process_tree.collect_descendants(parent.pid, pins=pins, include_root=True))
            assert any(target.pid != parent.pid for target in known)
            if parent_exits:
                parent.kill()
                parent.wait()
            if residual:
                monkeypatch.setattr(process_tree, "stop_owned_process", leave_owned)
            raise ValueError("本体失敗")
        if residual:
            assert isinstance(raised.value, process_tree.ReclaimError)
            assert not raised.value.retry()
        assert not process_tree.wait_until_released(known, timeout=process_tree.RECLAIM_TIMEOUT_SECONDS)
    finally:
        monkeypatch.setattr(process_tree, "stop_owned_process", stop)
        try:
            assert not process_tree.stop_tree(
                None, known=known, pins=pins, timeout=process_tree.RECLAIM_TIMEOUT_SECONDS
            ).residual
        finally:
            pins.close()


def test_process_scope_reaps_child_after_stop_failure(monkeypatch):
    process = mock.Mock()
    process.poll.return_value = None
    monkeypatch.setattr(subprocess, "Popen", mock.Mock(return_value=process))
    monkeypatch.setattr(process_tree, "_retained_root", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(process_tree, "stop_owned_process", mock.Mock(side_effect=RuntimeError("停止失敗")))
    with pytest.raises(RuntimeError, match="停止失敗"), process_tree.process_scope([]):
        pass
    process.kill.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=process_tree.RECLAIM_TIMEOUT_SECONDS)
    for stream in (process.stdin, process.stdout, process.stderr):
        stream.close.assert_called_once_with()


_LEADER_EXITED_CHILD = """
import ctypes, pathlib, signal, sys, threading, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
def hold():
    deadline = time.monotonic() + 120
    while not pathlib.Path(sys.argv[1] + '.release').exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)
threading.Thread(target=hold).start()
pathlib.Path(sys.argv[1]).touch()
ctypes.CDLL(None).pthread_exit(None)
"""


@pytest.mark.skipif(sys.platform != "linux", reason="pthread_exitで主スレッドだけを終了させる再現はLinux限定")
@pytest.mark.cpu_limit(
    1.25,
    reason=(
        "Linuxのpthread_exitで主スレッドだけがゾンビとなる実子を回収する固有API境界。既存CIの通常上限"
        "0.5秒未満での成功を基準に有限の余裕を持つ。"
    ),
)
def test_stop_process_tree_reaps_owned_child_whose_leader_is_zombie(tmp_path: pathlib.Path) -> None:
    ready = tmp_path / "ready"
    with subprocess.Popen([sys.executable, "-c", _LEADER_EXITED_CHILD, str(ready)]) as process:
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not (
                ready.exists() and psutil.Process(process.pid).status() == psutil.STATUS_ZOMBIE
            ):
                time.sleep(0.01)
            assert psutil.Process(process.pid).status() == psutil.STATUS_ZOMBIE, "リーダーがゾンビ表示にならなかった"
            assert process.poll() is None

            assert process_tree.stop_process_tree(process) == []
            assert process.poll() is not None
        finally:
            if process.poll() is None:
                process.kill()


def _stubborn_child_source(ready_marker: pathlib.Path) -> str:
    return (
        "import pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"pathlib.Path({str(ready_marker)!r}).touch(); " + late_descendant.held_source(ready_marker.with_suffix(".release"))
    )


def _parent_source(child_source: str, release: pathlib.Path) -> str:
    return f"import subprocess,sys; subprocess.Popen([sys.executable,'-c',{child_source!r}]); " + late_descendant.held_source(
        release
    )


@contextlib.contextmanager
def _spawn_parent(child_source: str, release: pathlib.Path) -> Generator[subprocess.Popen]:
    with process_tree.process_scope([sys.executable, "-c", _parent_source(child_source, release)]) as process:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            ready = False
            with contextlib.suppress(psutil.Error, OSError):
                ready = bool(psutil.Process(process.pid).children(recursive=True))
            if ready:
                yield process
                return
            time.sleep(0.05)
        raise AssertionError("起点プロセスの子プロセス起動を確認できませんでした")


@pytest.fixture(name="spawn_parent")
def _spawn_parent_fixture(tmp_path):
    with contextlib.ExitStack() as owned:
        number = 0

        def factory(child_source: str | None = None) -> subprocess.Popen:
            nonlocal number
            number += 1
            source = (
                child_source if child_source is not None else late_descendant.held_source(tmp_path / f"child-{number}.release")
            )
            return owned.enter_context(_spawn_parent(source, tmp_path / f"parent-{number}.release"))

        yield factory


@pytest.mark.cpu_limit(
    1.25,
    reason=(
        "起点の終了後、実際に列挙した子の世代を使って既知対象を回収する代表例。既存CIの通常CPU上限0.5秒未満での成功を基準"
        "にする。"
    ),
)
def test_descendants_are_reclaimed_after_the_starting_point_ends(spawn_parent):
    parent = spawn_parent()
    descendants = process_tree.collect_descendants(parent.pid)
    assert descendants, "起点プロセスの子孫を列挙できませんでした"
    parent.kill()
    parent.wait(timeout=30)

    residual = process_tree.reclaim_descendants(descendants, timeout=5.0)

    assert residual == []
    assert not _still_holding_resources(descendants)


@pytest.mark.cpu_limit(
    1.25,
    reason=(
        "POSIXの実SIGTERM無視から強制終了へ移る固有境界を親1と子1で確認する。既存CIの通常CPU上限0.5秒未満での成功を基準にする。"
    ),
)
def test_descendants_ignoring_termination_are_force_stopped(spawn_parent, tmp_path: pathlib.Path):
    if os.name == "nt":
        pytest.skip("SIGTERMの無視はPOSIX固有の前提")
    ready_marker = tmp_path / "sigterm-ignored"
    parent = spawn_parent(_stubborn_child_source(ready_marker))
    _wait_for_ready_marker(ready_marker)
    descendants = process_tree.collect_descendants(parent.pid)
    assert descendants

    residual = process_tree.reclaim_descendants(descendants, timeout=0.5)

    assert residual == []
    assert not _still_holding_resources(descendants)


@pytest.mark.parametrize(
    ("failure", "survives", "expected"),
    [
        (psutil.AccessDenied(0), True, "を一時停止できない"),
        (psutil.AccessDenied(0), False, None if sys.platform == "win32" else "を一時停止できない"),
        (psutil.NoSuchProcess(0), False, None),
    ],
    ids=["suspend-denied-and-survives", "suspend-denied-then-stopped", "vanished"],
)
def test_stop_tree_distinguishes_suspend_failure_from_vanished_target(monkeypatch, failure, survives, expected):
    root, child = process_snapshot.fake_process(900001, 0), process_snapshot.fake_process(900002, 900001)
    process_snapshot.replace(monkeypatch, [child])
    root.suspend.side_effect = failure
    if survives:
        root.terminate.side_effect = root.kill.side_effect = None
    result = process_tree.stop_tree(root, pins=mock.Mock(retain=mock.Mock(return_value=True)), timeout=0)
    if expected is None:
        assert not result.unresolved and not result.residual
    else:
        assert [reason for reason in result.unresolved if expected in reason and str(root.pid) in reason]
        assert [item.pid for item in result.residual] == ([root.pid] if survives else [])
    assert not child.is_running()


def test_stop_tree_keeps_suspended_targets_when_listing_fails(monkeypatch):
    root, child = process_snapshot.fake_process(900001, 0), process_snapshot.fake_process(900002, 900001)
    process_snapshot.replace(monkeypatch, [child])
    original = process_scan.scan_descendants
    calls = 0

    def scan(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise psutil.AccessDenied(0)
        return original(*args, **kwargs)

    monkeypatch.setattr(process_scan, "scan_descendants", scan)
    result = process_tree.stop_tree(root, pins=mock.Mock(retain=mock.Mock(return_value=True)), timeout=0)
    assert [reason for reason in result.unresolved if "子孫を列挙できない" in reason]
    assert {item.pid for item in result.targets} == {root.pid, child.pid}
    assert not root.is_running() and not child.is_running()


def test_stop_tree_reports_round_limit_and_still_stops_found_targets(monkeypatch):
    root, child = process_snapshot.fake_process(900001, 0), process_snapshot.fake_process(900002, 900001)
    process_snapshot.replace(monkeypatch, [child])
    monkeypatch.setattr(process_tree, "_FREEZE_MAX_ROUNDS", 1)
    result = process_tree.stop_tree(root, pins=mock.Mock(retain=mock.Mock(return_value=True)), timeout=0)
    assert [reason for reason in result.unresolved if "回の一時停止と列挙の後も" in reason]
    assert "生成の停止を確認できない" in result.descriptions()[-1]
    assert not root.is_running() and not child.is_running()


def test_stop_tree_does_not_leave_suspended_targets_on_exception(monkeypatch):
    root, child = process_snapshot.fake_process(900001, 0), process_snapshot.fake_process(900002, 900001)
    process_snapshot.replace(monkeypatch, [child])
    monkeypatch.setattr(process_tree, "describe", mock.Mock(side_effect=RuntimeError("記述の失敗")))
    with pytest.raises(RuntimeError, match="記述の失敗"):
        process_tree.stop_tree(root, pins=mock.Mock(retain=mock.Mock(return_value=True)), timeout=0)
    assert not root.is_running() and not child.is_running()


@contextlib.contextmanager
def _reporting_root(tmp_path: pathlib.Path) -> Generator[psutil.Process]:
    """Windowsの仮想環境の`python.exe`は本体を子として起動する中継役であり、`Popen.pid`は本体の親になる。
    pyfltr: allow-comment(外部制約)
    """
    marker = tmp_path / "root.pid"
    source = (
        "import os, pathlib, subprocess, sys, time; "
        f"child=subprocess.Popen([sys.executable, '-c', {late_descendant.held_source(tmp_path / 'reported.release')!r}]); "
        f"pathlib.Path({str(marker)!r} + '.tmp').write_text(str(os.getpid())); "
        f"os.replace({str(marker)!r} + '.tmp', {str(marker)!r}); "
        + late_descendant.held_source(tmp_path / "reported-root.release")
    )
    with process_tree.process_scope([sys.executable, "-c", source]):
        deadline = time.monotonic() + 30.0
        while (published := helpers.read_published(marker)) is None:
            assert time.monotonic() < deadline, "起点のPIDが公開されなかった"
            time.sleep(0.05)
        root = psutil.Process(int(published))
        deadline = time.monotonic() + 30.0
        while not root.children(recursive=True) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert root.children(recursive=True), "起点の子プロセス起動を確認できませんでした"
        try:
            yield root
        finally:
            with contextlib.suppress(psutil.Error, OSError):
                root.kill()


def test_stop_tree_keeps_processes_outside_the_tree_and_the_excluded_root(monkeypatch):
    root, child, other = (
        process_snapshot.fake_process(900001, 0),
        process_snapshot.fake_process(900002, 900001),
        process_snapshot.fake_process(900003, 0),
    )
    process_snapshot.replace(monkeypatch, [child, other])
    result = process_tree.stop_tree(root, include_root=False, pins=mock.Mock(retain=mock.Mock(return_value=True)), timeout=0)
    assert [item.pid for item in result.targets] == [child.pid]
    assert not child.is_running()
    for outside in (root, other):
        assert outside.is_running()
        outside.suspend.assert_not_called()
        outside.terminate.assert_not_called()
        outside.kill.assert_not_called()


_GRACEFUL_SOURCE = """
import os, pathlib, signal, subprocess, sys, time

directory = pathlib.Path(sys.argv[1])
def handle(_signum, _frame):
    (directory / "graceful").touch()
    if len(sys.argv) > 2:
        # 終了猶予中に資源を保持する子を起動し、起動したPIDを記録して準備を上限付きで待ってから終了する。
        # 停止処理は猶予中に見つけた子へすぐ終了を要求するため、子が準備前に終了することもある。
        child = subprocess.Popen([sys.executable, sys.argv[2], "holder", str(directory)])
        (directory / "spawned.pid.tmp").write_text(str(child.pid))
        os.replace(directory / "spawned.pid.tmp", directory / "spawned.pid")
        deadline = time.monotonic() + 10
        # 準備前に終了した子は準備の印を作らないため、子の生存も待機の条件に含める。
        while child.poll() is None and not (directory / "holder.pid").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        deadline = time.monotonic() + 10
        while child.poll() is None and not (directory / "graceful.release").exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
    sys.exit(0)
signal.signal(signal.SIGTERM, handle)
(directory / "ready").touch()
deadline = time.monotonic() + 30
while not (directory / "parent.release").exists():
    assert time.monotonic() < deadline
    time.sleep(0.01)
"""


@pytest.mark.skipif(os.name == "nt", reason="SIGTERMのハンドラーによる正常終了はPOSIX固有の契約")
@pytest.mark.parametrize("spawn_in_grace", [False, True], ids=["graceful", "spawn-in-grace"])
@pytest.mark.cpu_limit(
    1.25,
    reason=(
        "POSIXのSIGTERMハンドラーと猶予中の子生成を各1系列で検証する。既存CIの通常CPU上限0.5秒未満での成功を"
        "基準に有限の余裕を持つ。"
    ),
)
def test_stop_tree_keeps_posix_graceful_exit_and_reclaims_children_started_in_grace(tmp_path: pathlib.Path, spawn_in_grace):
    script = late_descendant.prepare(tmp_path)
    source = tmp_path / "graceful.py"
    source.write_text(_GRACEFUL_SOURCE, encoding="utf-8")
    command = [sys.executable, str(source), str(tmp_path)] + ([str(script)] if spawn_in_grace else [])
    with process_tree.process_scope(command) as process:
        _wait_for_ready_marker(tmp_path / "ready")

        result = process_tree.stop_tree(psutil.Process(process.pid), timeout=late_descendant.READY_TIMEOUT_SECONDS)
        process.wait()
    assert (tmp_path / "graceful").exists()
    assert not result.unresolved
    if spawn_in_grace:
        spawned = int((tmp_path / "spawned.pid").read_text())
        assert spawned in {item.pid for item in result.targets}
        assert not _still_holding_resources([item for item in result.targets if item.pid == spawned])
        if (tmp_path / "holder.pid").exists():
            late_descendant.assert_released(tmp_path)


def _wait_for_ready_marker(ready_marker: pathlib.Path) -> None:
    deadline = time.monotonic() + 30.0
    while not ready_marker.exists():
        if time.monotonic() >= deadline:
            raise AssertionError("子孫プロセスがSIGTERMの無視を設定したことを確認できませんでした")
        time.sleep(0.05)


def _still_holding_resources(descendants: list[psutil.Process]) -> list[int]:
    holding: list[int] = []
    for process in descendants:
        try:
            if process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                holding.append(process.pid)
        except psutil.Error, OSError:
            continue
    return holding


@pytest.mark.cpu_limit(
    2.5,
    reason=(
        "実Popenの時間上限とパイプ保持を含む孫の解放が、TimeoutExpiredより先に成立する代表1系列。準備完了後"
        "に計時しWindows CPU合計1.125秒。"
    ),
)
def test_run_with_timeout_stops_descendants(monkeypatch, tmp_path):
    marker = tmp_path / "child.ready"
    started: list[psutil.Process] = []

    class ReadyPopen(subprocess.Popen):
        def communicate(self, input=None, timeout=None):
            if timeout is not None and not started:
                _wait_for_ready_marker(marker)
                started.extend([psutil.Process(self.pid), *process_tree.collect_descendants(self.pid)])
            return super().communicate(input, timeout=timeout)

    child = late_descendant.held_source(marker.with_suffix(".release"))
    monkeypatch.setattr(subprocess, "Popen", ReadyPopen)
    try:
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            process_tree.run_with_timeout(
                [sys.executable, "-c", _parent_source(child, tmp_path / "parent.release")],
                timeout=0.05,
                capture_output=True,
            )
        error = raised.value
        assert isinstance(error, OSError) and not isinstance(error, TimeoutError)
        assert error.cmd[0] == sys.executable and error.timeout == 0.05 and isinstance(error.stdout, bytes)
        assert started and not _still_holding_resources(started)
    finally:
        process_tree.reclaim_descendants(started, timeout=0.1)


def test_identity_limits_fields_and_keeps_unavailable(monkeypatch):
    process = mock.Mock(pid=123)
    process.create_time.return_value = 12.5
    process.ppid.return_value = 99
    process.status.return_value = "running"
    monkeypatch.setattr(psutil, "Process", mock.Mock(return_value=process))
    assert process_scan.identity(123) == {"pid": 123, "created_at": 12.5, "ppid": 99, "status": "running"}
    process.cmdline.assert_not_called()
    process.environ.assert_not_called()
    process.ppid.side_effect = psutil.AccessDenied(123)
    assert process_scan.identity(123) == {"pid": 123, "created_at": 12.5, "unavailable": "AccessDenied"}
    monkeypatch.setattr(psutil, "Process", mock.Mock(side_effect=psutil.NoSuchProcess(123)))
    assert process_scan.identity(123) == {"pid": 123, "unavailable": "NoSuchProcess"}
