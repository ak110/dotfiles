import contextlib
import os
import pathlib
import shlex
import subprocess
import sys
import threading
import time

import psutil
import pytest

from agent_toolkit._common import process_scan, process_tree
from agent_toolkit._testing import helpers

pytestmark = [pytest.mark.windows, pytest.mark.real_host]


@pytest.mark.cpu_limit(3.0, reason="取消で実プロセスとその子を回収する代表例。")
def test_cancelled_run_reclaims_owned_child_before_returning(tmp_path):
    pids = tmp_path / "pids"
    cancelled = threading.Event()
    script = (
        "import os, pathlib, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"pathlib.Path({str(pids)!r} + '.new').write_text(f'{{os.getpid()}} {{child.pid}}'); "
        f"os.replace({str(pids)!r} + '.new', {str(pids)!r}); time.sleep(60)"
    )
    known = []

    def cancel_after_child_starts():
        while (published := helpers.read_published(pids)) is None:
            time.sleep(0.02)
        try:
            if published is not None:
                known.extend(psutil.Process(int(pid)) for pid in published.split())
        finally:
            cancelled.set()

    trigger = threading.Thread(target=cancel_after_child_starts, daemon=True)
    trigger.start()
    try:
        with pytest.raises(process_tree.ProcessCancelled):
            process_tree.run_with_timeout(
                [_python_without_launcher(), "-c", script], capture_output=True, timeout=20, cancelled=cancelled
            )
        assert len(known) == 2
        for process in known:
            with contextlib.suppress(psutil.NoSuchProcess):
                if sys.platform == "win32":
                    # Windowsのpsutilは終了直後を実行中と報告するため、ハンドルの待機で確かめる。
                    # pyfltr: allow-comment(外部制約)
                    process.wait()
                else:
                    assert not process.is_running() or process.status() == psutil.STATUS_ZOMBIE
    finally:
        trigger.join(11)
        for process in known:
            with contextlib.suppress(psutil.NoSuchProcess):
                process.kill()


def _start_root_that_leaves_holder(tmp_path: pathlib.Path) -> tuple[str, pathlib.Path]:
    pids = tmp_path / "pids"
    holder = "import time; time.sleep(60)"
    root = (
        "import os, pathlib, subprocess, sys; "
        f"holder = subprocess.Popen([sys.executable, '-c', {holder!r}]); "
        f"pathlib.Path({str(pids)!r} + '.tmp').write_text(f'{{os.getpid()}} {{holder.pid}}'); "
        f"os.replace({str(pids)!r} + '.tmp', {str(pids)!r})"
    )
    return root, pids


def _cancel_after_root_exits(pids: pathlib.Path, cancelled: threading.Event, holders: list[psutil.Process]) -> threading.Thread:
    def run() -> None:
        try:
            deadline = time.monotonic() + 20
            while (published := helpers.read_published(pids)) is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert published is not None, "起点と孫のPIDが公開されなかった"
            root_pid, holder_pid = map(int, published.split())
            with contextlib.suppress(psutil.NoSuchProcess):
                holders.append(psutil.Process(holder_pid))
            with contextlib.suppress(psutil.NoSuchProcess):
                root = psutil.Process(root_pid)
                if sys.platform == "win32":
                    root.wait(timeout=20)
                else:
                    while root.status() != psutil.STATUS_ZOMBIE and time.monotonic() < deadline:
                        time.sleep(0.02)
        finally:
            cancelled.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


@pytest.mark.cpu_limit(3.0, reason="起点が先に終わり出力を保持する孫が残る実プロセス2つで、取消が孫まで止めることを確かめる。")
def test_cancel_after_root_exits_stops_the_output_holder(tmp_path):
    root, pids = _start_root_that_leaves_holder(tmp_path)
    cancelled = threading.Event()
    holders: list[psutil.Process] = []
    trigger = _cancel_after_root_exits(pids, cancelled, holders)
    try:
        with pytest.raises(process_tree.ProcessCancelled):
            process_tree.run_with_timeout(
                [_python_without_launcher(), "-c", root], capture_output=True, timeout=30, cancelled=cancelled
            )
        trigger.join(25)
        (holder,) = holders
        if sys.platform == "win32":
            # Windowsのpsutilは終了した直後のプロセスを実行中と報告しうるので、終了の待機で確かめる。
            # pyfltr: allow-comment(外部制約)
            holder.wait()
        else:
            assert _exited(holder), "取消の後も出力を保持する孫が動いている"
    finally:
        for holder in holders:
            with contextlib.suppress(psutil.Error):
                holder.kill()


@pytest.mark.skipif(sys.platform == "win32", reason="プロセスグループへの終了要求を差し替える。WindowsはJobの終了で止める")
@pytest.mark.cpu_limit(3.0, reason="起点が先に終わり孫が止まらない実プロセス2つで、取消の完了と回収不能を区別する。")
def test_cancel_that_cannot_stop_the_holder_is_not_a_plain_cancel(tmp_path, monkeypatch):
    root, pids = _start_root_that_leaves_holder(tmp_path)
    cancelled = threading.Event()
    holders: list[psutil.Process] = []
    kill, terminate = psutil.Process.kill, psutil.Process.terminate
    monkeypatch.setattr(psutil.Process, "kill", lambda target: None if target in holders else kill(target))
    monkeypatch.setattr(psutil.Process, "terminate", lambda target: None if target in holders else terminate(target))
    killpg = os.killpg
    monkeypatch.setattr(process_tree.os, "killpg", lambda pgid, signum: killpg(pgid, 0) if signum == 0 else None)
    monkeypatch.setattr(process_tree, "RECLAIM_TIMEOUT_SECONDS", 0.5)
    trigger = _cancel_after_root_exits(pids, cancelled, holders)
    try:
        with pytest.raises(process_tree.ReclaimError) as raised:
            process_tree.run_with_timeout(
                [_python_without_launcher(), "-c", root], capture_output=True, timeout=30, cancelled=cancelled
            )
        trigger.join(25)
        (holder,) = holders
        assert any(entry.startswith(f"{holder.pid}:") for entry in raised.value.residual)
        assert isinstance(raised.value.__cause__, process_tree.ProcessCancelled)
    finally:
        for holder in holders:
            with contextlib.suppress(psutil.Error):
                kill(holder)


def _exited(process: psutil.Process) -> bool:
    try:
        return process.status() == psutil.STATUS_ZOMBIE and process.num_threads() <= 1
    except psutil.NoSuchProcess:
        return True


def _cancel_and_expect_empty_group(root: str, pids: pathlib.Path) -> int:
    cancelled = threading.Event()
    holders: list[psutil.Process] = []
    trigger = _cancel_after_root_exits(pids, cancelled, holders)
    try:
        with pytest.raises(process_tree.ProcessCancelled):
            process_tree.run_with_timeout(
                [_python_without_launcher(), "-c", root], capture_output=True, timeout=30, cancelled=cancelled
            )
        trigger.join(25)
        root_pid = int(pids.read_text().split()[0])
        survivors = []
        for pid in psutil.pids():
            with contextlib.suppress(psutil.Error, OSError):
                if os.getpgid(pid) == root_pid and not _exited(psutil.Process(pid)):
                    survivors.append(pid)
        assert survivors == [], "取消の後もグループに動いている所属が残った"
        return root_pid
    finally:
        for holder in holders:
            with contextlib.suppress(psutil.Error):
                holder.kill()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIXのプロセスグループの回収。WindowsはJobの所属数で確かめる")
@pytest.mark.cpu_limit(
    3.0, reason="次の子を起動して自分は終わる孫の連鎖を実プロセスで回し、取消が連鎖の全世代を止めることを確かめる。"
)
def test_cancel_stops_grandchildren_that_keep_replacing_themselves(tmp_path):
    pids = tmp_path / "pids"
    generations = tmp_path / "generations"
    chain = f'echo $$ >> {shlex.quote(str(generations))}; sh -c "$CHAIN" &'
    root = (
        "import os, pathlib, subprocess, sys, time; "
        f"first = subprocess.Popen(['sh', '-c', {chain!r}], env={{**os.environ, 'CHAIN': {chain!r}}}); "
        f"path = pathlib.Path({str(generations)!r}); deadline = time.monotonic() + 20\n"
        "while (not path.exists() or len(path.read_text().split()) < 50) and time.monotonic() < deadline: time.sleep(0.02)\n"
        f"pathlib.Path({str(pids)!r} + '.tmp').write_text(f'{{os.getpid()}} {{first.pid}}'); "
        f"os.replace({str(pids)!r} + '.tmp', {str(pids)!r})"
    )
    _cancel_and_expect_empty_group(root, pids)
    count = len(generations.read_text().split())
    time.sleep(0.5)
    assert len(generations.read_text().split()) == count, "取消の後も孫の連鎖が次の世代を起動した"
    for pid in map(int, generations.read_text().split()):
        with contextlib.suppress(psutil.NoSuchProcess):
            assert _exited(psutil.Process(pid)), f"孫の連鎖の{pid}が動いている"


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="リーダースレッドだけを終了させる手順がLinuxのpthreadに依存する"
)
@pytest.mark.cpu_limit(
    3.0, reason="リーダースレッドだけが終わり別のスレッドが出力を保持する孫を実プロセスで作り、取消が止めることを確かめる。"
)
def test_cancel_stops_grandchild_whose_leader_thread_exited(tmp_path):
    pids = tmp_path / "pids"
    holder = (
        "import ctypes, threading, time; "
        "threading.Thread(target=time.sleep, args=(60,)).start(); "
        "ctypes.CDLL(None).pthread_exit(None)"
    )
    root = (
        "import os, pathlib, subprocess, sys, time; "
        f"holder = subprocess.Popen([sys.executable, '-c', {holder!r}]); "
        "deadline = time.monotonic() + 20\n"
        "while not pathlib.Path(f'/proc/{holder.pid}/task').exists() or "
        "len(os.listdir(f'/proc/{holder.pid}/task')) < 2: time.sleep(0.02)\n"
        "while open(f'/proc/{holder.pid}/stat').read().rsplit(')', 1)[1].split()[0] != 'Z' and time.monotonic() < deadline: "
        "time.sleep(0.02)\n"
        f"pathlib.Path({str(pids)!r} + '.tmp').write_text(f'{{os.getpid()}} {{holder.pid}}'); "
        f"os.replace({str(pids)!r} + '.tmp', {str(pids)!r})"
    )
    _cancel_and_expect_empty_group(root, pids)
    holder_pid = int(pids.read_text().split()[1])
    with contextlib.suppress(psutil.NoSuchProcess):
        assert _exited(psutil.Process(holder_pid)), "リーダースレッドだけが終了した孫の別のスレッドが動いている"


@pytest.mark.cpu_limit(
    3.0,
    reason=(
        "起点が出力を継承した子を残して先に終了する実プロセス2つで、時間切れの後に子の自然終了を待たず回収する代表例。"
        "回収のための子孫の走査を含む。"
    ),
)
def test_run_with_timeout_reclaims_output_holder_left_by_exited_root(tmp_path, monkeypatch):
    pids = tmp_path / "pids"
    finished = tmp_path / "holder.finished"

    holder = f"import pathlib, time; time.sleep(20); pathlib.Path({str(finished)!r}).touch()"
    root = (
        "import os, pathlib, subprocess, sys; "
        f"holder = subprocess.Popen([sys.executable, '-c', {holder!r}]); "
        f"pathlib.Path({str(pids)!r} + '.tmp').write_text(f'{{os.getpid()}} {{holder.pid}}'); "
        f"os.replace({str(pids)!r} + '.tmp', {str(pids)!r})"
    )

    class ExitedRootPopen(subprocess.Popen):
        def communicate(self, input=None, timeout=None):
            if timeout is not None:
                self.wait(timeout=30)
            return super().communicate(input, timeout=timeout)

    monkeypatch.setattr(subprocess, "Popen", ExitedRootPopen)
    if sys.platform != "win32":
        _observe_exited_parent_like_windows(monkeypatch, pids)
    with pytest.raises(subprocess.TimeoutExpired):
        process_tree.run_with_timeout([_python_without_launcher(), "-c", root], capture_output=True, timeout=1)
    assert not finished.exists(), "時間切れの後、出力を保持する子の自然終了まで待った"


@pytest.mark.skipif(sys.platform == "win32", reason="中間プロセスの終了で子孫を親から切り離す手順がPOSIXの親子関係に依存する")
@pytest.mark.cpu_limit(
    3.0, reason="起点・中間・保持者の実プロセス3つで、観測できない出力保持者が残っても時間上限内に戻ることを確かめる。"
)
@pytest.mark.timeout(25)
def test_run_with_timeout_returns_while_unobserved_holder_keeps_output(tmp_path, monkeypatch):
    holder_pid = tmp_path / "holder.pid"
    holder = (
        "import os, pathlib, sys, time\n"
        "while os.getppid() == int(sys.argv[1]): time.sleep(0.01)\n"
        f"pathlib.Path({str(holder_pid)!r} + '.tmp').write_text(str(os.getpid())); "
        f"os.replace({str(holder_pid)!r} + '.tmp', {str(holder_pid)!r}); time.sleep(60)"
    )
    intermediate = f"import os, subprocess, sys; subprocess.Popen([sys.executable, '-c', {holder!r}, str(os.getpid())])"
    root = f"import subprocess, sys, time; subprocess.run([sys.executable, '-c', {intermediate!r}], check=True); time.sleep(60)"
    holders: list[psutil.Process] = []

    class ReadyPopen(subprocess.Popen):
        def communicate(self, input=None, timeout=None):
            while not holders:
                if (published := helpers.read_published(holder_pid)) is None:
                    time.sleep(0.01)
                else:
                    holders.append(psutil.Process(int(published)))
            return super().communicate(input, timeout=timeout)

    monkeypatch.setattr(subprocess, "Popen", ReadyPopen)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            process_tree.run_with_timeout([_python_without_launcher(), "-c", root], capture_output=True, timeout=1)
        assert holders[0].is_running(), "出力を保持する子孫の終了まで待った"
    finally:
        for process in holders:
            with contextlib.suppress(psutil.Error):
                process.kill()


@pytest.mark.cpu_limit(1.0, reason="出力を閉じて正常終了する実プロセス1つで、終了後の全OS走査を省くことを確かめる。")
def test_run_with_timeout_skips_rescan_after_normal_exit(monkeypatch):
    roots: list[int] = []

    class RecordingPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            roots.append(self.pid)

    observed = psutil.Process.is_running
    monkeypatch.setattr(subprocess, "Popen", RecordingPopen)
    monkeypatch.setattr(psutil.Process, "is_running", lambda target: target.pid in roots or observed(target))
    monkeypatch.setattr(process_scan, "scan_descendants", lambda *_args, **_kwargs: pytest.fail("正常終了した所有の再走査"))
    result = process_tree.run_with_timeout(
        [_python_without_launcher(), "-c", "print('完了')"], capture_output=True, encoding="utf-8", timeout=30
    )
    assert (result.returncode, result.stdout) == (0, "完了\n")


def _python_without_launcher() -> str:
    """Windowsの仮想環境の`python.exe`は本体を子として起動する中継役であり、`Popen.pid`が子を起動した本体にならない。
    pyfltr: allow-comment(外部制約)
    """
    return getattr(sys, "_base_executable", sys.executable)


def _observe_exited_parent_like_windows(monkeypatch: pytest.MonkeyPatch, pids: pathlib.Path) -> None:
    """Windowsは保持したハンドルで終了後の起点の世代を確かめられ（PIDと起動時刻で識別する）、子の親PIDを書き換えない。
    pyfltr: allow-comment(外部制約)
    """
    parent_pids = process_scan._parent_pids
    retain = process_tree.ProcessIdentityPins.retain

    def recorded() -> tuple[int, int] | None:
        if not pids.exists():
            return None
        root, holder = map(int, pids.read_text().split())
        return root, holder

    def keep_parent(requested: set[int]) -> dict[int, int]:
        observed = parent_pids(requested)
        if (pair := recorded()) is not None and pair[0] in requested:
            observed[pair[1]] = pair[0]
        return observed

    def retain_root(self: process_tree.ProcessIdentityPins, process: psutil.Process) -> bool:
        return ((pair := recorded()) is not None and process.pid == pair[0]) or retain(self, process)

    monkeypatch.setattr(process_scan.process_identity, "start_id", lambda _process: None)
    monkeypatch.setattr(process_scan, "_parent_pids", keep_parent)
    monkeypatch.setattr(process_tree.ProcessIdentityPins, "retain", retain_root)
