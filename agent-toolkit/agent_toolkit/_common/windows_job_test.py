"""Windows実APIで、列挙を使わない所属回収と明示離脱を検証する。"""

import pathlib
import subprocess
import sys
import time
from typing import Any, cast

import pytest

from agent_toolkit._common import windows_job
from agent_toolkit._common.windows_job import CREATE_SUSPENDED, WindowsJob, start_owned_process
from agent_toolkit._testing import helpers, late_descendant


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows Jobの所属・離脱と実際のプロセス回収を検証する")
def test_job_reclaims_orphan_and_preserves_explicit_breakaway(tmp_path):
    script = tmp_path / "inner.py"
    outside = tmp_path / "outside.txt"
    release = tmp_path / "outside.release"
    ready = tmp_path / "outside.ready"
    outside_source = (
        "from pathlib import Path\n"
        "import sys, time\n"
        "Path(sys.argv[3]).touch()\n"
        "deadline = time.monotonic() + 45\n"
        "while not Path(sys.argv[2]).exists():\n"
        "    if time.monotonic() >= deadline: raise SystemExit(1)\n"
        "    time.sleep(0.01)\n"
        "path = Path(sys.argv[1])\n"
        "pending = path.with_suffix('.tmp')\n"
        "pending.write_text('outside', encoding='utf-8')\n"
        "pending.replace(path)\n"
    )
    script.write_text(
        "import subprocess, sys\n"
        "from agent_toolkit._common.windows_job import start_independent_process\n"
        f"start_independent_process([sys.executable, '-c', {outside_source!r}, sys.argv[1], sys.argv[2], sys.argv[3]], "
        "windows=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        + late_descendant.held_source(tmp_path / "job.release"),
        encoding="utf-8",
    )
    with (
        WindowsJob() as job,
        start_owned_process(
            late_descendant.cli_command(tmp_path, str(script), str(outside), str(release), str(ready)),
            job=job,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as root,
    ):
        closed = False
        try:
            late_descendant.wait_spawner(tmp_path)
            late_descendant.trigger(tmp_path)
            deadline = time.monotonic() + 10
            while not ready.exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError("明示離脱したコマンドの起動を確認できませんでした")
                time.sleep(0.01)
            job.terminate()
            job.close()
            closed = True
            root.wait()
            late_descendant.assert_released(tmp_path)
            release.touch()
            deadline = time.monotonic() + 10
            while (published := helpers.read_published(outside)) is None:
                if time.monotonic() >= deadline:
                    raise TimeoutError("明示離脱したコマンドが完了しませんでした")
                time.sleep(0.01)
            assert published == "outside"
        finally:
            release.touch()
            # Popen.__exit__が待つ前に、失敗時もJobの全所属を停止する。
            try:
                if not closed:
                    job.terminate()
            finally:
                try:
                    job.close()
                finally:
                    if root.poll() is None:
                        root.kill()
                    root.wait()


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="元世代のWindows handleと別の所有プロセスを実物で照合する")
def test_job_rejects_mismatched_handle_and_leaves_unrelated_process_alive(tmp_path):
    """異なる世代のhandleを所属へ変換せず、無関係な同時起動プロセスを終了しない。"""
    command = [sys.executable, "-c", late_descendant.held_source(tmp_path / "suspended.release")]
    with WindowsJob() as job, subprocess.Popen(command, creationflags=CREATE_SUSPENDED) as root:
        try:
            with subprocess.Popen(command, creationflags=CREATE_SUSPENDED) as unrelated:
                try:
                    with pytest.raises(OSError, match="handleとPIDが一致"):
                        job.assign_suspended(
                            int(cast(Any, unrelated)._handle),  # noqa: SLF001
                            root.pid,
                        )
                    job.assign_suspended(
                        int(cast(Any, root)._handle),  # noqa: SLF001
                        root.pid,
                    )
                    job.terminate()
                    root.wait()
                    assert unrelated.poll() is None
                finally:
                    unrelated.kill()
                    unrelated.wait()
        finally:
            if root.poll() is None:
                root.kill()
            root.wait()


@pytest.mark.parametrize(
    ("windows", "breakaway", "flags"), [(False, True, 0), (True, True, 0x09000200), (True, False, 0x08000200)]
)
def test_independent_process_and_its_intermediary_leave_the_console_group_and_job(
    monkeypatch: pytest.MonkeyPatch, windows: bool, breakaway: bool, flags: int
) -> None:
    """期待する値はWin32のフラグの和とする。  pyfltr: allow-comment

    CREATE_NO_WINDOW=0x08000000、CREATE_NEW_PROCESS_GROUP=0x200、CREATE_BREAKAWAY_FROM_JOB=0x01000000。
    """
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def popen(command: list[str], **options: Any) -> Any:
        calls.append((command, options))
        raise PermissionError

    monkeypatch.setattr(windows_job.subprocess, "Popen", popen)
    with pytest.raises(PermissionError):
        windows_job.start_independent_process(
            ["tool"], windows=windows, breakaway=breakaway, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    ((command, options),) = calls
    assert (options["creationflags"], options["start_new_session"]) == (flags, not windows)
    assert command[-3:] == ["0", str(flags), "tool"]


@pytest.mark.windows
def test_independent_process_reports_its_output_exit_code_and_launch_failure(tmp_path: pathlib.Path) -> None:
    script = "import os, sys; print(os.getcwd(), sys.argv[1]); print('err', file=sys.stderr); sys.exit(3)"

    def start(command: list[str], watch: float) -> windows_job.IndependentProcess:
        with (tmp_path / "out").open("wb") as out, (tmp_path / "err").open("wb") as err:
            return windows_job.start_independent_process(
                command, windows=sys.platform == "win32", cwd=tmp_path, stdout=out, stderr=err, watch=watch
            )

    ended = start([sys.executable, "-X", "utf8", "-c", script, '依頼 "文"\n2行目'], 30)
    assert (ended.returncode, ended.poll()) == (3, 3)
    assert (tmp_path / "out").read_text(encoding="utf-8").split(" ", 1)[1] == '依頼 "文"\n2行目\n'
    assert (tmp_path / "err").read_text(encoding="utf-8") == "err\n"
    release = tmp_path / "held.release"
    held = start([sys.executable, "-c", late_descendant.held_source(release)], 0.1)
    assert (held.returncode, held.poll()) == (None, None)
    release.touch()
    while held.poll() is None:
        time.sleep(0.02)
    with pytest.raises(FileNotFoundError):
        start([str(tmp_path / "missing")], 0)
