import contextlib
import ctypes
import ctypes.wintypes
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Generator
from typing import Any
from unittest.mock import Mock

import psutil
import pytest
from agent_toolkit._common import windows_security
from agent_toolkit._testing import helpers, late_descendant, process_state
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles_job  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_INSTALL_COUNT = "\x1b[2mInstalled \x1b[1m3 packages\x1b[0m in 6ms\x1b[0m"
_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="fake uvとUnixシグナルはPOSIXで検証する")


@pytest.fixture(name="project")
def _project(tmp_path: pathlib.Path) -> tuple[pathlib.Path, dict[str, str]]:
    root = tmp_path / "project with spaces"
    (root / "libexec").mkdir(parents=True)
    (root / "bin").mkdir()
    shutil.copy2(_ROOT / "libexec/update_dotfiles_job.py", root / "libexec/update_dotfiles_job.py")
    common = root / "agent-toolkit/agent_toolkit/_common"
    common.mkdir(parents=True)
    shutil.copy2(_ROOT / "agent-toolkit/agent_toolkit/_common/windows_job.py", common / "windows_job.py")
    shutil.copy2(_ROOT / "bin/update-dotfiles", root / "bin/update-dotfiles")
    for name in (
        "update_bootstrap.sh",
        "update_stage.sh",
        "uv_output.sh",
        "uv_output_patterns.txt",
        "update_script_run.py",
        "update_stopped_services.py",
    ):
        shutil.copy2(_ROOT / "libexec" / name, root / "libexec" / name)
    (root / "libexec/update_uv.sh").write_text('"$1" self update\n', encoding="utf-8")
    child_source = (
        "import os,pathlib; pathlib.Path(os.environ['CHILD_READY']).write_text(str(os.getpid())); "
        + late_descendant.held_source(tmp_path / "output.release")
    )
    (root / "libexec/update_dotfiles.py").write_text(
        "from update_script_run import restore_stderr\nrestore_stderr()\n"
        "import os, pathlib, subprocess, sys, time\n"
        "if set(sys.argv[1:]) & {'logs', '-h', '--help'}:\n"
        "    print('saved log or help')\n"
        "    raise SystemExit(0)\n"
        "print('更新出力', flush=True)\n"
        "print('更新診断', file=sys.stderr, flush=True)\n"
        "assert os.environ['DOTFILES_PRUNE_OUTSIDE_UV'] == '1'\n"
        "if os.environ.get('SPAWN_CHILD') == '1':\n"
        f"    child = subprocess.Popen([sys.executable, '-c', {child_source!r}])\n"
        "    while not pathlib.Path(os.environ['CHILD_READY']).exists():\n"
        "        time.sleep(0.01)\n"
        "pathlib.Path(os.environ['READY']).write_text(str(os.getpid()), encoding='utf-8')\n"
        "try:\n"
        "    while os.environ.get('HOLD') == '1' and not pathlib.Path(os.environ['RELEASE']).exists():\n"
        "        time.sleep(0.02)\n"
        "except KeyboardInterrupt:\n"
        "    time.sleep(0.3)\n"
        "    pathlib.Path(os.environ['READY']).with_suffix('.restored').touch()\n"
        "    raise SystemExit(130)\n"
        "raise SystemExit(int(os.environ.get('RUN_EXIT', '0')))\n",
        encoding="utf-8",
    )
    home = tmp_path / "home"
    native = home / ".local/bin"
    native.mkdir(parents=True)
    environment = dict(os.environ)
    environment.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "CODEX_THREAD_ID": "own-thread",
            "CALLS": str(tmp_path / "calls"),
            "READY": str(tmp_path / "ready"),
            "RELEASE": str(tmp_path / "release"),
            "CHILD_READY": str(tmp_path / "child-ready"),
            "NATIVE_PYTHON": sys.executable,
            "PYTHONIOENCODING": "utf-8:replace",
        }
    )
    for name in (
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "LOCALAPPDATA",
        "APPDATA",
        "PROGRAMDATA",
    ):
        environment[name] = str(tmp_path / name)
    environment["WIN_PD_OVERRIDE_LOCAL_APPDATA"] = environment["LOCALAPPDATA"]
    environment.pop("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", None)
    (native / "uv").write_text(
        "#!/usr/bin/env bash\n"
        'printf "%s\\n" "$*" >> "$CALLS"\n'
        'if [[ "$1 $2" == "python find" && -n "${REAL_UV:-}" ]]; then\n'
        '  arguments=(); for argument in "$@"; do\n'
        '    if [[ "$argument" == 3.15 ]]; then arguments+=("$NATIVE_PYTHON"); else arguments+=("$argument"); fi\n'
        "  done\n"
        '  exec "$REAL_UV" "${arguments[@]}"\n'
        "fi\n"
        'if [[ "$1 $2" == "python find" ]]; then\n'
        '  if [[ "${INSTALL_REQUIRED:-0}" == 1 && ! -f "$HOME/installed" ]]; then exit 2; fi\n'
        '  printf "%s\\n" "$NATIVE_PYTHON"; exit 0\nfi\n'
        'if [[ "$1 $2" == "python list" ]]; then\n'
        '  [[ "$*" != *--only-downloads ]] || echo cpython-3.15.4-linux-x86_64-gnu; exit 0\nfi\n'
        'if [[ "$1 $2" == "python install" ]]; then touch "$HOME/installed"; exit "${PYTHON_EXIT:-0}"; fi\n'
        'if [[ "$1 $2" == "self update" ]]; then exit "${SELF_EXIT:-0}"; fi\n'
        f'if [[ "$1" == run ]]; then echo "{_INSTALL_COUNT}" >&2; shift 3; exec "$NATIVE_PYTHON" "$@"; fi\n'
        "exit 33\n",
        encoding="utf-8",
    )
    (native / "uv").chmod(0o755)
    (native / "dotfiles-post-apply").write_text(
        '#!/usr/bin/env bash\nprintf "prune %s\\n" "$*" >> "$CALLS"\nexit "${PRUNE_EXIT:-0}"\n',
        encoding="utf-8",
    )
    (native / "dotfiles-post-apply").chmod(0o755)
    return root, environment


def _invoke(project: tuple[pathlib.Path, dict[str, str]], *arguments: str) -> subprocess.CompletedProcess[str]:
    root, environment = project
    return subprocess.run(
        [str(root / "bin/update-dotfiles"), *arguments],
        env=environment,
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )


def _wait_file(path: pathlib.Path) -> str:
    deadline = time.monotonic() + 15
    while (text := helpers.read_published(path)) is None:
        if time.monotonic() >= deadline:
            pytest.fail(f"同期点に到達しません: {path}")
        time.sleep(0.02)
    return text


def _job(project: tuple[pathlib.Path, dict[str, str]]) -> pathlib.Path:
    _root, environment = project
    paths = list((pathlib.Path(environment["XDG_STATE_HOME"]) / "agent-toolkit/update-jobs").glob("*/input.json"))
    assert len(paths) == 1
    return paths[0].parent


@pytest.mark.parametrize("run_exit,prune_exit,self_exit", [(0, 0, 0), (23, 0, 0), (0, 9, 7)])
@_POSIX
def test_public_codex_job_orders_pipeline_and_retrieves_same_result(
    project: tuple[pathlib.Path, dict[str, str]],
    run_exit: int,
    prune_exit: int,
    self_exit: int,
) -> None:
    _root, environment = project
    environment.update(
        {"RUN_EXIT": str(run_exit), "PRUNE_EXIT": str(prune_exit), "SELF_EXIT": str(self_exit), "INSTALL_REQUIRED": "1"}
    )
    result = _invoke(project, "--prune")
    assert result.returncode == (run_exit or prune_exit), result.stdout + result.stderr
    job = _job(project)
    assert "更新出力" in result.stdout and "更新診断" in result.stderr
    assert "3 packages" not in result.stderr
    assert (job.parent.parent / "uv-更新本体の依存準備.log").read_bytes() == (_INSTALL_COUNT + "\n").encode()
    metadata = json.loads((job / "input.json").read_text(encoding="utf-8"))
    assert metadata["arguments"] == ["--prune"] and metadata["thread_id"] == "own-thread"
    calls = pathlib.Path(environment["CALLS"]).read_text(encoding="utf-8").splitlines()
    assert calls[:5] == [
        "self update",
        "python list cpython-3.15 --managed-python --no-cache --color never --only-downloads",
        "python list cpython-3.15 --managed-python --no-cache --color never --only-installed",
        "python install cpython-3.15.4",
        "python find --no-cache 3.15",
    ]
    assert calls[5].startswith("run --no-project --script ")
    assert calls[6:] == ([] if run_exit else ["prune --prune-only-if-minimal --prune"])
    explicit = _invoke(project, "job", job.name)
    own = _invoke(project, "job")
    assert explicit.returncode == own.returncode == result.returncode
    assert "更新出力" in own.stdout and "更新診断" in explicit.stderr
    assert pathlib.Path(environment["CALLS"]).read_text(encoding="utf-8").splitlines().count("self update") == 1


def test_own_job_is_found_among_broken_jobs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "jobs"
    monkeypatch.setattr(update_dotfiles_job, "state_root", lambda: root)
    monkeypatch.setenv("CODEX_THREAD_ID", "own-thread")

    def add(name: str, text: str) -> pathlib.Path:
        job = root / name
        job.mkdir(parents=True)
        (job / "input.json").write_text(text, encoding="utf-8")
        return job

    def own(hour: int) -> str:
        return json.dumps({"thread_id": "own-thread", "started_at": f"2026-12-26T{hour:02}:00:00+00:00"})

    add(str(uuid.uuid4()), own(1))
    latest = add(str(uuid.uuid4()), own(2))
    for text in ("{", "[]", "{}", '{"thread_id": "own-thread"}', '{"thread_id": "own-thread", "started_at": 3}'):
        add(str(uuid.uuid4()), text)
    add("not-a-uuid", own(3))
    removed = add(str(uuid.uuid4()), own(4)) / "input.json"
    read_text = pathlib.Path.read_text

    def read(path: pathlib.Path, *args: Any, **kwargs: Any) -> str:
        if path == removed:
            path.unlink()
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", read)
    for name in ("stdout.log", "stderr.log"):
        (latest / name).touch()
    (latest / "result.json").write_text('{"exit_code": 7, "finished_at": "2026-12-26T02:01:00+00:00"}', encoding="utf-8")
    assert update_dotfiles_job.main(["job"]) == 7
    assert latest.name in capsys.readouterr().out


@_POSIX
def test_python_lookup_does_not_wait_for_uv_cache_cleanup(
    project: tuple[pathlib.Path, dict[str, str]], tmp_path: pathlib.Path, host_environ: Callable[[], dict[str, str]]
) -> None:
    import fcntl  # noqa: PLC0415  # POSIX専用でありWindowsには存在しない。

    _root, environment = project
    # 試験用のPATHは各ディレクトリを別名で写すため、miseのshimを名前で除けない。 pyfltr: allow-comment(判断の理由)
    native_path = os.pathsep.join(
        part for part in host_environ()["PATH"].split(os.pathsep) if pathlib.Path(part).name != "shims"
    )
    real_uv = shutil.which("uv", path=native_path)
    assert real_uv is not None
    cache = tmp_path / "uv-cache"
    cache.mkdir()
    environment.update({"REAL_UV": real_uv, "UV_CACHE_DIR": str(cache), "UV_LOCK_TIMEOUT": "2"})
    with (cache / ".lock").open("a", encoding="utf-8") as cleanup:
        fcntl.flock(cleanup, fcntl.LOCK_EX)
        result = _invoke(project)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "更新出力" in result.stdout


@pytest.mark.parametrize("arguments", [["logs"], ["logs", "--request", "a"], ["--help"], ["--prune", "-h"]])
@_POSIX
def test_codex_logs_and_help_do_not_start_jobs(
    project: tuple[pathlib.Path, dict[str, str]],
    arguments: list[str],
) -> None:
    _root, environment = project
    result = _invoke(project, *arguments)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "saved log or help" in result.stdout
    assert not pathlib.Path(environment["READY"]).exists()
    calls = pathlib.Path(environment["CALLS"]).read_text(encoding="utf-8").splitlines()
    assert len(calls) == 1 and calls[0].startswith("run --no-project --script ")
    assert not (pathlib.Path(environment["XDG_STATE_HOME"]) / "agent-toolkit/update-jobs").exists()


# test-copy-contract: process-loop環境で公開ランチャーを実行し、自己更新を省いた本体とpruneの実argvを観測する。
@_POSIX
def test_process_loop_job_skips_uv_self_update(project: tuple[pathlib.Path, dict[str, str]]) -> None:
    _root, environment = project
    environment["AGENT_TOOLKIT_PROCESS_LOOP_SESSION"] = "1"
    result = _invoke(project)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = pathlib.Path(environment["CALLS"]).read_text(encoding="utf-8").splitlines()
    assert len(calls) == 3
    assert calls[0] == "python find --no-cache 3.15" and calls[1].startswith("run --no-project --script ")
    assert calls[2] == "prune --prune-only-if-minimal"


@_POSIX
def test_worker_drops_a_distribution_pythonpath_before_post_apply(project: tuple[pathlib.Path, dict[str, str]]) -> None:
    root, environment = project
    package = root / "agent-toolkit/agent_toolkit"
    for name in (
        "__init__.py",
        "_common/__init__.py",
        "_common/atomic_file.py",
        "_common/inherited_venv.py",
        "_common/private_directory.py",
    ):
        shutil.copy2(_ROOT / "agent-toolkit/agent_toolkit" / name, package / name)
    distribution = root.parent / "plugin-input" / "agent-toolkit"
    (distribution / "agent_toolkit").mkdir(parents=True)
    (distribution / "agent_toolkit/__init__.py").write_text("", encoding="utf-8")
    other = root.parent / "user-lib"
    environment["PYTHONPATH"] = os.pathsep.join([str(distribution), str(other)])
    native = pathlib.Path(environment["HOME"]) / ".local/bin"
    (native / "dotfiles-post-apply").write_text(
        '#!/usr/bin/env bash\nprintf "prune PYTHONPATH=%s\\n" "${PYTHONPATH-}" >> "$CALLS"\n', encoding="utf-8"
    )
    result = _invoke(project)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = pathlib.Path(environment["CALLS"]).read_text(encoding="utf-8").splitlines()
    assert calls[-1] == f"prune PYTHONPATH={other}"


@_POSIX
def test_python_upgrade_failure_continues_with_existing_python(project: tuple[pathlib.Path, dict[str, str]]) -> None:
    _root, environment = project
    environment["PYTHON_EXIT"] = "17"
    environment["RUN_EXIT"] = "1"
    result = _invoke(project)
    assert result.returncode == 1, result.stdout + result.stderr
    calls = pathlib.Path(environment["CALLS"]).read_text(encoding="utf-8").splitlines()
    assert "python install cpython-3.15.4" in calls
    assert pathlib.Path(environment["READY"]).exists()


@pytest.mark.parametrize("arguments", [[], ["--mode", "minimal"], ["--mode", "full", "--prune"]])
@_POSIX
def test_success_passes_mode_and_prune_to_outside_cleanup(
    project: tuple[pathlib.Path, dict[str, str]], arguments: list[str]
) -> None:
    result = _invoke(project, *arguments)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = pathlib.Path(project[1]["CALLS"]).read_text(encoding="utf-8").splitlines()
    assert calls[-1] == " ".join(["prune", "--prune-only-if-minimal", *arguments])


@pytest.fixture(name="output_child")
def _output_child(project: tuple[pathlib.Path, dict[str, str]]) -> pathlib.Path:
    root, environment = project
    child = root / "libexec/child.py"
    child.write_text(
        "import os, pathlib, sys, time\n"
        "ready = pathlib.Path(os.environ['CHILD_READY'])\n"
        "temporary = ready.with_suffix('.tmp')\n"
        "temporary.write_text(str(os.getpid()), encoding='utf-8')\n"
        "temporary.replace(ready)\n"
        "while not pathlib.Path(os.environ['RELEASE']).exists():\n"
        "    time.sleep(0.01)\n"
        "sys.stdout.write('後続出力' * 20000); sys.stdout.flush()\n"
        "sys.stderr.write('後続診断' * 20000); sys.stderr.flush()\n",
        encoding="utf-8",
    )
    (root / "libexec/update_dotfiles.py").write_text(
        "from update_script_run import restore_stderr\nrestore_stderr()\n"
        "import os, pathlib, subprocess, sys\n"
        f"child_process = subprocess.Popen([sys.executable, {str(child)!r}], "
        "start_new_session=os.environ.get('CHILD_SESSION') == '1')\n"
        "ready = pathlib.Path(os.environ['READY'])\n"
        "temporary = ready.with_suffix('.tmp')\n"
        "temporary.write_text(str(os.getpid()), encoding='utf-8')\n"
        "temporary.replace(ready)\n"
        "os._exit(int(os.environ.get('RUN_EXIT', '0')))\n",
        encoding="utf-8",
    )
    return pathlib.Path(environment["CHILD_READY"])


@contextlib.contextmanager
def _pending_output_job(
    project: tuple[pathlib.Path, dict[str, str]], output_child: pathlib.Path
) -> Generator[tuple[subprocess.Popen[str], pathlib.Path]]:
    root, environment = project
    with subprocess.Popen(
        [str(root / "bin/update-dotfiles")],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
    ) as controller:
        try:
            _wait_file(output_child)
            ready = int(_wait_file(pathlib.Path(environment["READY"])))
            with contextlib.suppress(psutil.NoSuchProcess):
                psutil.Process(ready).wait(timeout=15)
            yield controller, _job(project)
        finally:
            pathlib.Path(environment["RELEASE"]).touch()
            controller.communicate(timeout=20)
            _wait_file(_job(project) / "result.json")


@pytest.mark.parametrize("run_exit", [0, 23])
@_POSIX
def test_public_job_collects_output_after_parent_exit(
    project: tuple[pathlib.Path, dict[str, str]], output_child: pathlib.Path, run_exit: int
) -> None:
    project[1]["RUN_EXIT"] = str(run_exit)
    with _pending_output_job(project, output_child) as (controller, job):
        pending = _invoke(project, "job", job.name)
        assert pending.returncode == 1 and "未完了" in pending.stdout
        pathlib.Path(project[1]["RELEASE"]).touch()
        stdout, stderr = controller.communicate(timeout=20)
        assert controller.returncode == run_exit, stdout + stderr
        assert "後続出力" * 20000 in stdout
        saved = (job / "stderr.log").read_text(encoding="utf-8")
        notice, diagnostics = saved.split("\n", 1)
        assert "更新本体の起動" in notice and "Ctrl+C" in notice
        assert diagnostics == "後続診断" * 20000
        assert stderr[stderr.index(notice) :] == saved
        retrieved = _invoke(project, "job", job.name)
        assert retrieved.returncode == run_exit
        assert retrieved.stdout == (job / "stdout.log").read_text(encoding="utf-8") + f"job {job.name}: 終了 exit={run_exit}\n"
        assert retrieved.stderr[retrieved.stderr.index(notice) :] == saved


@pytest.mark.parametrize("cancel", [False, True], ids=["deadline", "stop"])
@pytest.mark.skipif(sys.platform != "linux", reason="親終了後の子孫はLinux subreaperで所有する")
def test_public_job_limits_output_wait_after_parent_exit(
    project: tuple[pathlib.Path, dict[str, str]], output_child: pathlib.Path, cancel: bool
) -> None:
    script = project[0] / "libexec/update_dotfiles_job.py"
    source = script.read_text(encoding="utf-8")
    script.write_text(source.replace("_TIMEOUT = 7200", "_TIMEOUT = 2"), encoding="utf-8")
    if cancel:
        environment = project[1]
        environment["CHILD_SESSION"] = "1"
        probe = project[0] / "pgid-probe"
        probe.mkdir()

        (probe / "sitecustomize.py").write_text(
            "import os, pathlib\n"
            "original_killpg = os.killpg\n"
            "def guarded_killpg(pid, sig):\n"
            "    ready = pathlib.Path(os.environ['READY'])\n"
            "    if ready.with_suffix('.reaped').exists() and pid == int(ready.read_text()):\n"
            "        raise RuntimeError('終了済み親のPGIDを操作した')\n"
            "    return original_killpg(pid, sig)\n"
            "os.killpg = guarded_killpg\n",
            encoding="utf-8",
        )
        environment["PYTHONPATH"] = os.pathsep.join(filter(None, (str(probe), environment.get("PYTHONPATH", ""))))
    with _pending_output_job(project, output_child) as (controller, job):
        if cancel:
            pathlib.Path(project[1]["READY"]).with_suffix(".reaped").touch()
            (job / "stop").touch()
        stdout, stderr = controller.communicate(timeout=20)
        assert controller.returncode == (130 if cancel else 124), stdout + stderr
        if not cancel:
            assert str(job / "stdout.log") in stderr
            assert str(job / "stderr.log") in stderr
            assert "update-dotfilesを再実行" in stderr
        assert process_state.stopped(int(output_child.read_text(encoding="utf-8")))
        retrieved = _invoke(project, "job", job.name)
        assert retrieved.returncode == controller.returncode
        saved = (job / "stderr.log").read_text(encoding="utf-8")
        assert (
            retrieved.stderr[retrieved.stderr.index("更新本体の起動:") :] == stderr[stderr.index("更新本体の起動:") :] == saved
        )


@_POSIX
def test_public_job_preserves_service_with_closed_output(project: tuple[pathlib.Path, dict[str, str]]) -> None:
    root, environment = project
    release = pathlib.Path(environment["CHILD_READY"]).with_suffix(".release")
    child_source = (
        "import os,pathlib; p=pathlib.Path(os.environ['CHILD_READY']); t=p.with_suffix('.tmp'); "
        "t.write_text(str(os.getpid())); t.replace(p); " + late_descendant.held_source(release)
    )
    (root / "libexec/update_dotfiles.py").write_text(
        "from update_script_run import restore_stderr\nrestore_stderr()\n"
        "import os, pathlib, subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', {child_source!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)\n",
        encoding="utf-8",
    )
    service: psutil.Process | None = None
    try:
        result = _invoke(project)
        assert result.returncode == 0, result.stdout + result.stderr
        service = psutil.Process(int(_wait_file(pathlib.Path(environment["CHILD_READY"]))))
        assert service.is_running() and service.status() != psutil.STATUS_ZOMBIE
    finally:
        if service is not None:
            service.kill()
            try:
                service.wait(timeout=1)
            except psutil.TimeoutExpired:
                assert service.status() == psutil.STATUS_ZOMBIE


@pytest.mark.parametrize(
    "scenario",
    [
        *[
            pytest.param(
                scenario,
                marks=[pytest.mark.windows, pytest.mark.skipif(sys.platform != "win32", reason="実Win32 APIの検証")],
            )
            for scenario in ("late", "deadline", "stop", "detached")
        ],
        "read-error",
    ],
)
def test_native_worker_output_contract(
    project: tuple[pathlib.Path, dict[str, str]], output_child: pathlib.Path, scenario: str
) -> None:
    root, environment = project
    environment["AGENT_TOOLKIT_PROCESS_LOOP_SESSION"] = "1"
    state = pathlib.Path(environment["LOCALAPPDATA"] if sys.platform == "win32" else environment["XDG_STATE_HOME"])
    job = state / "agent-toolkit/update-jobs" / str(uuid.uuid4())
    job.mkdir(parents=True)
    (job / "input.json").write_text(json.dumps({"arguments": []}), encoding="utf-8")
    if scenario == "detached":
        parent = root / "libexec/update_dotfiles.py"
        source = parent.read_text(encoding="utf-8")
        original = (
            f"subprocess.Popen([sys.executable, {str(root / 'libexec/child.py')!r}], "
            "start_new_session=os.environ.get('CHILD_SESSION') == '1')"
        )
        assert source.count(original) == 1
        parent.write_text(
            source.replace(
                original,
                f"subprocess.Popen([sys.executable, {str(root / 'libexec/child.py')!r}], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)",
            ),
            encoding="utf-8",
        )
    driver = root / "libexec/native_worker_test_driver.py"
    driver.write_text(
        "import pathlib, subprocess, sys, unittest.mock\n"
        "import update_dotfiles_job as job\n"
        f"scenario = {scenario!r}\n"
        "job._TIMEOUT = 2 if scenario == 'deadline' else 20\n"
        "run = job._run_command\n"
        "def mapped(command, directory, deadline, env):\n"
        "    native = [sys.executable, str(pathlib.Path(__file__).with_name('update_dotfiles.py'))] "
        "if pathlib.Path(command[1]).name == 'update_script_run.py' else [sys.executable, '-c', 'pass']\n"
        "    return run(native, directory, deadline, env)\n"
        "job._run_command = mapped\n"
        "if scenario == 'read-error':\n"
        "    popen = subprocess.Popen\n"
        "    def broken_read(*args, **kwargs):\n"
        "        process = popen(*args, **kwargs)\n"
        "        process.stdout = unittest.mock.Mock(wraps=process.stdout)\n"
        "        process.stdout.read.side_effect = OSError('injected pipe read failure')\n"
        "        return process\n"
        "    subprocess.Popen = broken_read\n"
        f"raise SystemExit(job.main(['--worker', {job.name!r}]))\n",
        encoding="utf-8",
    )
    child: psutil.Process | None = None
    with (
        (job / "stdout.log").open("wb") as stdout,
        (job / "stderr.log").open("wb") as stderr,
        subprocess.Popen(
            [sys.executable, str(driver)],
            env=environment,
            stdout=stdout,
            stderr=stderr,
        ) as worker,
    ):
        try:
            if scenario != "read-error":
                child = psutil.Process(int(_wait_file(output_child)))
                ready = int(_wait_file(pathlib.Path(environment["READY"])))
                with contextlib.suppress(psutil.NoSuchProcess):
                    psutil.Process(ready).wait(timeout=15)
                if scenario == "late":
                    pathlib.Path(environment["RELEASE"]).touch()
                if scenario == "stop":
                    (job / "stop").touch()
            code = worker.wait(timeout=25)
            expected = {"deadline": 124, "stop": 130, "read-error": 1}.get(scenario, 0)
            assert code == expected, (job / "stderr.log").read_text(encoding="utf-8")
            assert json.loads((job / "result.json").read_text(encoding="utf-8"))["exit_code"] == code
            if scenario == "late":
                assert (job / "stdout.log").read_text(encoding="utf-8") == "後続出力" * 20000
                notice, diagnostics = (job / "stderr.log").read_text(encoding="utf-8").split("\n", 1)
                assert notice == "更新本体の起動: uvキャッシュの整理中は待つ場合があります。Ctrl+Cで中断できます。"
                assert diagnostics == "後続診断" * 20000
            if scenario == "detached":
                assert child is not None and child.is_running()
            if scenario in ("deadline", "stop"):
                assert child is not None and not child.is_running()
            if scenario == "read-error":
                assert "injected pipe read failure" in (job / "stderr.log").read_text(encoding="utf-8")
        finally:
            pathlib.Path(environment["RELEASE"]).touch()
            if worker.poll() is None:
                (job / "stop").touch()
            worker.wait(timeout=25)
            if child is not None:
                with contextlib.suppress(psutil.NoSuchProcess):
                    child.wait(timeout=15)


@pytest.mark.parametrize("result", [{"finished_at": "2026-11-19T00:00:00+00:00"}, {"exit_code": "0", "finished_at": "x"}, []])
def test_job_retrieval_rejects_result_without_exit_code(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], result: object
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", str(tmp_path))
    job = update_dotfiles_job.state_root() / str(uuid.uuid4())
    job.mkdir(parents=True)
    for name in ("stdout.log", "stderr.log"):
        (job / name).write_bytes(b"")
    (job / "result.json").write_text(json.dumps(result), "utf-8")
    assert update_dotfiles_job.main(["job", job.name]) == 1
    assert "ジョブの結果に終了コードか終了時刻がありません" in capsys.readouterr().err


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="置換で公開中の名前を開けない共有違反はWindowsの挙動")
def test_job_retrieval_waits_for_result_publication(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", str(tmp_path))
    job = update_dotfiles_job.state_root() / str(uuid.uuid4())
    job.mkdir(parents=True)
    for name in ("stdout.log", "stderr.log"):
        (job / name).write_bytes(b"")
    (job / "result.json").write_text(json.dumps({"exit_code": 7, "finished_at": "2026-11-19T00:00:00+00:00"}), "utf-8")
    kernel = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)  # noqa: B009
    kernel.CreateFileW.restype = ctypes.wintypes.HANDLE
    kernel.CreateFileW.argtypes = [
        ctypes.wintypes.LPCWSTR,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.HANDLE,
    ]
    kernel.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    handle = kernel.CreateFileW(str(job / "result.json"), 0x00010000, 0x7, None, 3, 0, None)
    assert handle not in (None, ctypes.c_void_p(-1).value), getattr(ctypes, "get_last_error")()  # noqa: B009
    released = threading.Timer(0.5, kernel.CloseHandle, (handle,))
    released.start()
    try:
        assert update_dotfiles_job.main(["job", job.name]) == 7
    finally:
        released.join()
    assert f"job {job.name}: 終了 exit=7" in capsys.readouterr().out


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="共有違反と同じPermissionErrorになる権限の拒否はWindowsの挙動")
def test_job_retrieval_does_not_wait_on_denied_result(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", str(tmp_path))
    job = update_dotfiles_job.state_root() / str(uuid.uuid4())
    job.mkdir(parents=True)
    for name in ("stdout.log", "stderr.log"):
        (job / name).write_bytes(b"")
    result = job / "result.json"
    result.write_text(json.dumps({"exit_code": 7, "finished_at": "2026-11-19T00:00:00+00:00"}), "utf-8")
    user = f"*{windows_security.user_sid()}"
    subprocess.run(["icacls", str(result), "/deny", f"{user}:(RD)"], check=True, capture_output=True, timeout=30)
    monkeypatch.setattr(update_dotfiles_job.time, "sleep", lambda _seconds: pytest.fail("権限の拒否を共有違反として読み直した"))
    try:
        assert update_dotfiles_job.main(["job", job.name]) == 1
    finally:
        subprocess.run(["icacls", str(result), "/remove:d", user], check=True, capture_output=True, timeout=30)
    assert "更新ジョブを取得・開始できません" in capsys.readouterr().err


@pytest.mark.parametrize("cancel", [False, True], ids=["controller-killed", "ctrl-c"])
@_POSIX
def test_controller_lifetime_and_cancel_are_distinct(
    project: tuple[pathlib.Path, dict[str, str]],
    cancel: bool,
) -> None:
    root, environment = project
    environment["HOLD"] = "1"
    with subprocess.Popen(
        [str(root / "bin/update-dotfiles")],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        start_new_session=True,
    ) as controller:
        try:
            _wait_file(pathlib.Path(environment["READY"]))
            job = _job(project)
            pending = _invoke(project, "job", job.name)
            assert pending.returncode != 0 and "未完了" in pending.stdout
            if cancel:
                os.killpg(controller.pid, signal.SIGINT)
            else:
                os.killpg(controller.pid, signal.SIGKILL)
                pathlib.Path(environment["RELEASE"]).touch()
            controller.communicate(timeout=20)
            _wait_file(job / "result.json")
            result = _invoke(project, "job", job.name)
            assert result.returncode == (130 if cancel else 0), result.stdout + result.stderr
            if sys.platform == "linux":
                assert pathlib.Path(environment["READY"]).with_suffix(".restored").exists() is cancel
        finally:
            pathlib.Path(environment["RELEASE"]).touch()
            if controller.poll() is None:
                controller.kill()
            controller.communicate(timeout=20)
            if pathlib.Path(environment["READY"]).exists():
                _wait_file(_job(project) / "result.json")


@pytest.mark.parametrize(
    "ps_missing",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(sys.platform != "linux", reason="procfsで子孫を列挙するのはLinuxだけである"),
        ),
    ],
    ids=["default", "ps-missing"],
)
@_POSIX
def test_job_timeout_records_failure_and_reaps_child(
    project: tuple[pathlib.Path, dict[str, str]],
    tmp_path: pathlib.Path,
    ps_missing: bool,
) -> None:
    root, environment = project
    ps_used = tmp_path / "ps-used"
    if ps_missing:
        fake_bin = tmp_path / "no-procps-bin"
        fake_bin.mkdir()
        (fake_bin / "ps").write_text(f'#!/bin/sh\ntouch "{ps_used}"\nexit 127\n', encoding="utf-8")
        (fake_bin / "ps").chmod(0o755)
        environment["PATH"] = f"{fake_bin}{os.pathsep}{environment['PATH']}"
    script = root / "libexec/update_dotfiles_job.py"
    source = script.read_text(encoding="utf-8")
    assert source.count("_TIMEOUT = 7200") == 1
    script.write_text(source.replace("_TIMEOUT = 7200", "_TIMEOUT = 1"), encoding="utf-8")
    environment["HOLD"] = "1"
    environment["SPAWN_CHILD"] = "1"
    try:
        result = _invoke(project)
        assert result.returncode == 124, result.stdout + result.stderr
        record = json.loads((_job(project) / "result.json").read_text(encoding="utf-8"))
        assert record["exit_code"] == 124 and "未完了" in result.stderr
        assert str(_job(project) / "stdout.log") in result.stderr
        assert str(_job(project) / "stderr.log") in result.stderr
        assert "原因を解消してupdate-dotfilesを再実行" in result.stderr
        for marker in ("READY", "CHILD_READY"):
            pid = int(pathlib.Path(environment[marker]).read_text(encoding="utf-8"))
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        assert not ps_used.exists()
    finally:
        pathlib.Path(environment["RELEASE"]).touch()
        child_marker = pathlib.Path(environment["CHILD_READY"])
        if child_marker.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(child_marker.read_text(encoding="utf-8")), signal.SIGKILL)


@pytest.mark.skipif(os.name == "nt", reason="POSIXのプロセスグループとSIGKILLの停止経路を検証する")
def test_tree_listing_failure_still_reaps_direct_child(monkeypatch: pytest.MonkeyPatch) -> None:
    process = Mock(spec=subprocess.Popen)
    process.pid = 42
    process.poll.return_value = None
    monkeypatch.setattr(update_dotfiles_job.sys, "platform", "linux")
    kill_group = Mock()
    monkeypatch.setattr(update_dotfiles_job.os, "killpg", kill_group)

    def fail_listing() -> None:
        raise PermissionError("/proc")

    monkeypatch.setattr(update_dotfiles_job, "_procfs_parents", fail_listing)
    with pytest.raises(PermissionError):
        update_dotfiles_job._stop_tree(process)
    kill_group.assert_called_once_with(42, signal.SIGKILL)
    process.kill.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=30)


@pytest.mark.parametrize("identifier", ["../other", "not-a-uuid", "x; echo injected"])
def test_job_rejects_non_uuid_without_running_update(identifier: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert update_dotfiles_job.main(["job", identifier]) == 1
    assert "更新ジョブ" in capsys.readouterr().err


@pytest.mark.parametrize(
    "platform,expected", [("linux", {"start_new_session": True}), ("win32", {"creationflags": 0x09000200})]
)
def test_worker_separation_is_platform_specific(platform: str, expected: dict[str, object]) -> None:
    assert update_dotfiles_job.separation_options(platform) == expected


@pytest.mark.parametrize("finished", [False, True])
def test_only_expired_completed_jobs_are_collected(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    finished: bool,
) -> None:
    monkeypatch.setattr(update_dotfiles_job, "state_root", lambda: tmp_path)
    old = tmp_path / str(uuid.uuid4())
    old.mkdir()
    (old / "input.json").write_text(json.dumps({"thread_id": "old", "started_at": "old"}), encoding="utf-8")
    if finished:
        (old / "result.json").write_text(
            json.dumps({"exit_code": 0, "finished_at": "2000-01-01T00:00:00+00:00"}), encoding="utf-8"
        )

    def unavailable(*_args: object, **_kwargs: object) -> None:
        raise OSError("test: worker unavailable")

    monkeypatch.setattr(update_dotfiles_job.subprocess, "Popen", unavailable)
    assert update_dotfiles_job.main([]) == 1
    assert old.exists() is not finished


def test_unreadable_jobs_are_skipped_during_collection(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update_dotfiles_job, "state_root", lambda: tmp_path)
    unreadable, expired = (tmp_path / str(uuid.uuid4()) for _ in range(2))
    (unreadable / "result.json").mkdir(parents=True)
    expired.mkdir()
    (expired / "result.json").write_text(
        json.dumps({"exit_code": 0, "finished_at": "2000-01-01T00:00:00+00:00"}), encoding="utf-8"
    )

    started: list[object] = []

    def unavailable(*args: object, **_kwargs: object) -> None:
        started.append(args)
        raise OSError("test: worker unavailable")

    monkeypatch.setattr(update_dotfiles_job.subprocess, "Popen", unavailable)
    assert update_dotfiles_job.main([]) == 1
    assert started, "回収で止まらず更新ワーカーの起動まで進む"
    assert unreadable.exists()
    assert not expired.exists()


@pytest.mark.parametrize("platform", ["linux", "win32", "darwin"])
def test_state_root_stays_in_isolated_platform_directory(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", str(tmp_path / "override"))
    monkeypatch.setattr(pathlib.Path, "home", lambda: tmp_path / "home")
    base = {
        "linux": tmp_path / "state",
        "win32": tmp_path / "override",
        "darwin": tmp_path / "home/Library/Application Support",
    }[platform]
    assert update_dotfiles_job.state_root(platform) == base / "agent-toolkit/update-jobs"


@pytest.mark.parametrize("value", ["", None])
def test_state_root_defaults_to_the_home_directory(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    monkeypatch.setattr(pathlib.Path, "home", lambda: tmp_path)
    if value is None:
        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_STATE_HOME", value)
    assert update_dotfiles_job.state_root("linux") == tmp_path / ".local/state/agent-toolkit/update-jobs"


@_POSIX
def test_fallback_does_not_claim_reclaimed_group_after_root_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = (
        "import subprocess,sys; child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
        "print(child.pid,flush=True)"
    )
    with subprocess.Popen(
        [sys.executable, "-c", source], stdout=subprocess.PIPE, start_new_session=True, encoding="utf-8"
    ) as process:
        assert process.stdout is not None
        child = psutil.Process(int(process.stdout.readline()))
        try:
            assert process.wait() == 0
            monkeypatch.setattr(update_dotfiles_job.sys, "platform", "darwin")
            with pytest.raises(RuntimeError, match="所有を確認できません"):
                update_dotfiles_job._stop_tree(process)  # noqa: SLF001  # 所有消失の停止境界を検証する。
            assert child.is_running()
        finally:
            with contextlib.suppress(psutil.NoSuchProcess):
                child.kill()
            with contextlib.suppress(psutil.NoSuchProcess, psutil.TimeoutExpired):
                child.wait(timeout=5)
