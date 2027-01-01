import ctypes
import os
import pathlib
import subprocess
import sys
import time
from typing import Any, cast

import psutil
import pytest

from agent_toolkit._common import plugin_environment, windows_job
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
            while not ready.exists():
                time.sleep(0.01)
            job.terminate()
            job.close()
            closed = True
            root.wait()
            late_descendant.assert_released(tmp_path)
            release.touch()
            while (published := helpers.read_published(outside)) is None:
                time.sleep(0.01)
            assert published == "outside"
        finally:
            release.touch()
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
@pytest.mark.skipif(sys.platform != "win32", reason="元世代のWindowsハンドルと別の所有プロセスを実物で照合する")
def test_job_rejects_mismatched_handle_and_leaves_unrelated_process_alive(tmp_path):
    command = [sys.executable, "-c", late_descendant.held_source(tmp_path / "suspended.release")]
    with WindowsJob() as job, subprocess.Popen(command, creationflags=CREATE_SUSPENDED) as root:
        try:
            with subprocess.Popen(command, creationflags=CREATE_SUSPENDED) as unrelated:
                try:
                    with pytest.raises(OSError, match="ハンドルとPIDが一致"):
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


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="離脱を許さないWindows Jobの拒否を実APIで確かめる")
def test_processes_start_inside_a_job_that_refuses_breakaway(tmp_path: pathlib.Path) -> None:
    log, output = tmp_path / "log", tmp_path / "out"
    source = (
        "import subprocess, sys, time\n"
        "from agent_toolkit._common import windows_job\n"
        "command = [sys.executable, '-c', 'print(\"started\")']\n"
        f"with open({str(output)!r}, 'wb') as out, open({str(log)!r}, 'wb') as err:\n"
        "    process = windows_job.start_independent_process(command, windows=True, stdout=out, stderr=err)\n"
        "child, left = windows_job.start_detached_process(command, windows=True)\n"
        "assert child.wait() == 0 and not left\n"
        "while process.poll() is None: time.sleep(0.01)\n"
    )
    with WindowsJob() as job:
        limits = windows_job._ExtendedLimits()  # noqa: SLF001
        limits.basic.flags = 0x00002000
        assert job._kernel.SetInformationJobObject(  # noqa: SLF001
            job._handle,  # noqa: SLF001
            9,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        )
        # venvのpython.exeが作るJobは子を自動で離脱させるため、拒否が起きる元のPythonで始める。
        # pyfltr: allow-comment(外部制約)
        environment = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
        root = start_owned_process([str(plugin_environment.base_python()), "-c", source], job=job, env=environment)
        assert root.wait() == 0
    assert output.read_text(encoding="utf-8").strip() == "started"
    assert "離脱を許可していない" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize("starter", [windows_job.start_detached_process, windows_job.start_independent_process])
@pytest.mark.parametrize(
    ("windows", "refused", "flags"),
    [(False, 0, [0]), (True, 0, [0x09000200]), (True, 1, [0x09000200, 0x08000200]), (True, 2, [0x09000200, 0x08000200])],
)
def test_detached_process_stays_in_the_job_only_when_it_refuses_breakaway(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, starter: Any, windows: bool, refused: int, flags: list[int]
) -> None:
    independent = starter is windows_job.start_independent_process
    calls: list[dict[str, Any]] = []
    commands: list[list[str]] = []
    real_popen = subprocess.Popen

    def popen(command: list[str], **options: Any) -> Any:
        calls.append(options)
        commands.append(command)
        if len(calls) <= refused:
            raise PermissionError
        return real_popen([sys.executable, "-c", "print(1)"], stdout=options["stdout"])

    monkeypatch.setattr(windows_job.subprocess, "Popen", popen)
    log = tmp_path / "log"
    with log.open("wb") as stderr:
        options = {"stdout": subprocess.DEVNULL, "stderr": stderr} if independent else {}
        if refused == 2:
            with pytest.raises(PermissionError):
                starter(["tool"], windows=windows, **options)
        else:
            started = starter(["tool"], windows=windows, **options)
            if not independent:
                assert started[0].wait() == 0
                assert started[1] is not (refused == 1)
    assert [call["creationflags"] for call in calls] == flags
    assert all(call["start_new_session"] is not windows for call in calls)
    if independent:
        assert [command[-2:] for command in commands] == [[str(value), "tool"] for value in flags]
        assert ("離脱を許可していない" in log.read_text(encoding="utf-8")) is (refused == 1)


@pytest.mark.windows
def test_independent_process_keeps_its_output_and_reports_its_end_and_launch_failure(tmp_path: pathlib.Path) -> None:
    script = "import os, sys; print(os.getcwd(), sys.argv[1]); print('err', file=sys.stderr); sys.exit(3)"

    def start(command: list[str]) -> windows_job.IndependentProcess:
        with (tmp_path / "out").open("wb") as out, (tmp_path / "err").open("wb") as err:
            return windows_job.start_independent_process(
                command, windows=sys.platform == "win32", cwd=tmp_path, stdout=out, stderr=err
            )

    ended = start([sys.executable, "-X", "utf8", "-c", script, '依頼 "文"\n2行目'])
    while ended.poll() is None:
        time.sleep(0.02)
    assert (tmp_path / "out").read_text(encoding="utf-8").split(" ", 1)[1] == '依頼 "文"\n2行目\n'
    assert (tmp_path / "err").read_text(encoding="utf-8") == "err\n"
    release = tmp_path / "held.release"
    held = start([sys.executable, "-c", late_descendant.held_source(release)])
    assert held.poll() is None
    release.touch()
    while held.poll() is None:
        time.sleep(0.02)
    with pytest.raises(FileNotFoundError):
        start([str(tmp_path / "missing")])


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows Jobへ入れる前の強制終了を実APIで確かめる")
def test_a_launcher_killed_before_the_assignment_leaves_no_suspended_child(tmp_path: pathlib.Path) -> None:
    ready = tmp_path / "ready"
    source = (
        "import os, pathlib, sys, time\n"
        "from agent_toolkit._common import windows_job\n"
        "def hang(_self, _handle, pid):\n"
        f"    ready = pathlib.Path({str(ready)!r})\n"
        "    ready.with_suffix('.tmp').write_text(str(pid), encoding='utf-8')\n"
        "    os.replace(ready.with_suffix('.tmp'), ready)\n"
        "    time.sleep(60)\n"
        "windows_job.WindowsJob.assign_suspended = hang\n"
        "windows_job.contain_children()\n"
        "windows_job.start_owned_process([sys.executable, '-c', ''], job=windows_job.WindowsJob())\n"
    )
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
    with subprocess.Popen([str(plugin_environment.base_python()), "-c", source], env=environment) as launcher:
        try:
            while (pid := helpers.read_published(ready)) is None:
                assert launcher.poll() is None
                time.sleep(0.01)
            child = psutil.Process(int(pid))
        finally:
            launcher.kill()
    child.wait(timeout=30)
