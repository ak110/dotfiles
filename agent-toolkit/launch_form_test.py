import contextlib
import importlib.util
import io
import json
import os
import pathlib
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import venv
from collections.abc import Callable, Generator
from types import ModuleType, SimpleNamespace
from typing import Any

import platformdirs
import psutil
import pytest
from agent_toolkit._agents_server import logging_config
from agent_toolkit._common import plugin_environment, process_tree, windows_job
from agent_toolkit._testing import late_descendant, subprocess_diagnostics

_PROJECT_ROOT = pathlib.Path(__file__).resolve().parent
_LAUNCH_RUNTIME = _PROJECT_ROOT / "agent_toolkit/_agents_server/launch_runtime.py"


def _prepared(environment: dict[str, str]) -> None:
    temporary = plugin_environment.project_environment(_PROJECT_ROOT, environment)
    executable = plugin_environment.python_path(temporary)
    executable.parent.mkdir(parents=True)
    shutil.copyfile(sys.executable, executable)
    executable.chmod(0o755)
    shutil.copyfile(pathlib.Path(sys.prefix) / "pyvenv.cfg", temporary / "pyvenv.cfg")
    (temporary / "lib").symlink_to(pathlib.Path(sys.prefix) / "lib", target_is_directory=True)
    plugin_environment.publish_prepared_environment(_PROJECT_ROOT, environment)


@pytest.fixture(name="launcher")
def _launcher(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setattr(sys, "path", sys.path.copy())
    spec = importlib.util.spec_from_file_location("tested_launch", _LAUNCH_RUNTIME)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# test-copy-contract: 公開ランチャーの--helpを実起動し、準備前にサーバー診断依存をインポートしない境界を観測する。
def test_launcher_help_does_not_import_server_logging() -> None:
    result = subprocess.run(
        [sys.executable, "-X", "importtime", str(_PROJECT_ROOT / "scripts" / "launch.py"), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "agent_toolkit._agents_server.logging_config" not in result.stderr


def _plugin_root(root: pathlib.Path) -> pathlib.Path:
    script = root / plugin_environment.DEPENDENCY_SCRIPT
    script.parent.mkdir(parents=True)
    script.write_text('# /// script\n# requires-python = ">=3.15"\n# dependencies = []\n# ///\n', encoding="utf-8")
    plugin_environment.dependency_lock(root).write_text("lock", encoding="utf-8")
    return root


def test_session_start_persists_claude_environment_without_site_packages(tmp_path: pathlib.Path) -> None:
    root = _plugin_root(tmp_path / "plugin")
    commit_hook = root / "agent_toolkit/_hooks/git_commit_msg.py"
    commit_hook.parent.mkdir(parents=True)
    commit_hook.touch()
    hook = root / "agent_toolkit/hook.py"
    hook.write_text("import sys; print(sys.prefix)", encoding="utf-8")
    env_file = tmp_path / "sessionstart-hook-0.sh"
    environment = dict(os.environ)
    environment["CLAUDE_ENV_FILE"] = str(env_file)
    environment[plugin_environment.RUNTIME_DATA_ENV] = str(tmp_path / "runtime")
    cache_home = tmp_path / "cache home"
    environment.update(WIN_PD_OVERRIDE_LOCAL_APPDATA=str(cache_home), XDG_CACHE_HOME=str(cache_home))
    cache = cache_home / "agent-toolkit"
    if os.name == "nt":
        cache /= "Cache"
    cache /= "launch-uv-cache"
    selected = plugin_environment.project_environment(root, environment)
    venv.EnvBuilder(with_pip=False).create(selected)
    plugin_environment.publish_prepared_environment(root, environment)

    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            str(_PROJECT_ROOT / "scripts/launch.py"),
            "--project",
            str(root),
            "--persist-claude-env",
            str(hook.relative_to(root)),
            "rules_context",
        ],
        cwd=tmp_path,
        env=environment,
        input=json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(tmp_path)}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert pathlib.Path(result.stdout.strip()) == selected
    assert (
        f"export AGENT_TOOLKIT_COMMIT_CLAUDE_LAUNCH_CACHE={shlex.quote(cache.as_posix())}"
        in env_file.read_text(encoding="utf-8").splitlines()
    )


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="Windowsの既知フォルダーと環境変数の差を検証する")
def test_launch_cache_uses_local_appdata_known_folder(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WIN_PD_OVERRIDE_LOCAL_APPDATA", raising=False)
    local_app_data = pathlib.Path(os.environ["LOCALAPPDATA"])
    assert local_app_data.is_relative_to(tmp_path)
    expected = platformdirs.user_cache_path("agent-toolkit", appauthor=False) / "launch-uv-cache"
    assert not expected.is_relative_to(local_app_data)
    assert plugin_environment.launch_uv_cache() == expected


def test_launcher_uses_same_environment_in_directory_with_virtualenv(
    tmp_path: pathlib.Path, host_environ: Callable[[], dict[str, str]]
) -> None:
    root = _plugin_root(tmp_path / "plugin")
    (root / "probe.py").write_text("import sys; print(sys.prefix)\n", encoding="utf-8")
    environment = host_environ()
    environment[plugin_environment.RUNTIME_DATA_ENV] = str(tmp_path / "runtime")
    for key in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "UV_PYTHON"):
        environment.pop(key, None)
    uv = shutil.which("uv", path=environment["PATH"])
    assert uv is not None
    without = tmp_path / "without"
    without.mkdir()
    caller = tmp_path / "with"
    caller.mkdir()
    venv.EnvBuilder(with_pip=False, symlinks=False).create(caller / ".venv")
    caller_python = plugin_environment.python_path(caller / ".venv")
    assert not caller_python.is_symlink()
    selected = plugin_environment.project_environment(root, environment)
    venv.EnvBuilder(with_pip=False, symlinks=False).create(selected)
    plugin_environment.publish_prepared_environment(root, environment)
    command = [uv, *plugin_environment.launch_uv_arguments(tmp_path / "launch-cache")[1:]]
    chosen = subprocess.run(
        [*command, "-c", "import sys; print(sys.executable)"],
        cwd=caller,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=15,
    )
    assert chosen.returncode == 0, chosen.stderr
    assert pathlib.Path(chosen.stdout.strip()) == caller_python
    for directory in (without, caller):
        result = subprocess.run(
            [*command, str(_PROJECT_ROOT / "scripts/launch.py"), "--project", str(root), "probe.py"],
            cwd=directory,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        assert pathlib.Path(result.stdout.strip()) == selected


@pytest.mark.skipif(os.name == "nt", reason="uvのキャッシュロックをfcntlで保持して再現する")
def test_outer_launch_does_not_wait_for_uv_cache_cleanup(
    tmp_path: pathlib.Path, host_environ: Callable[[], dict[str, str]]
) -> None:
    import fcntl  # noqa: PLC0415

    root = _plugin_root(tmp_path / "plugin")
    (root / "probe.py").write_text("import sys; print(sys.prefix)\n", encoding="utf-8")
    environment = host_environ()
    environment[plugin_environment.RUNTIME_DATA_ENV] = str(tmp_path / "runtime")
    for key in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "UV_PYTHON"):
        environment.pop(key, None)
    shared = tmp_path / "uv-cache"
    shared.mkdir()
    environment.update({"UV_CACHE_DIR": str(shared), "UV_LOCK_TIMEOUT": "2"})
    uv = shutil.which("uv", path=environment["PATH"])
    assert uv is not None
    selected = plugin_environment.project_environment(root, environment)
    venv.EnvBuilder(with_pip=False, symlinks=False).create(selected)
    plugin_environment.publish_prepared_environment(root, environment)
    cache = tmp_path / "launch-cache"
    outer = [uv, *plugin_environment.launch_uv_arguments(cache)[1:]]
    entries: list[list[str]] = []
    with (shared / ".lock").open("a", encoding="utf-8") as cleanup:
        fcntl.flock(cleanup, fcntl.LOCK_EX)
        waited = subprocess.run(
            [uv, "run", "--no-config", "--no-project", "--python", "3.15", "python", "-c", "pass"],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=30,
        )
        assert waited.returncode != 0 and "when waiting for lock" in waited.stderr, waited.stderr
        for _ in range(2):
            result = subprocess.run(
                [*outer, str(_PROJECT_ROOT / "scripts/launch.py"), "--project", str(root), "probe.py"],
                cwd=tmp_path,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                timeout=15,
            )
            assert result.returncode == 0, result.stderr
            assert pathlib.Path(result.stdout.strip()) == selected
            entries.append(sorted(str(path.relative_to(cache)) for path in cache.rglob("*") if path.is_file()))
    assert (cache / "CACHEDIR.TAG").is_file()
    assert any(entry.startswith("interpreter-v") for entry in entries[0])
    assert entries[0] == entries[1]


@pytest.mark.parametrize("stage", ["signal", "reader", "wait", "stop"])
def test_agents_server_launcher_reclaims_resources_on_failure(
    stage: str,
    launcher: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    request: pytest.FixtureRequest,
) -> None:
    if stage == "signal" and os.name == "nt":
        pytest.skip("POSIXのシグナルハンドラー準備の故障を注入する")
    rescue = contextlib.ExitStack()
    request.addfinalizer(rescue.close)
    processes: list[subprocess.Popen] = []
    readers: list[threading.Thread] = []
    release = tmp_path / "bootstrap.release"
    original_start = threading.Thread.start
    original_signal = launcher.signal.signal
    original_stop = launcher._stop_server_process
    previous = {
        name: launcher.signal.getsignal(getattr(launcher.signal, name))
        for name in launcher._FORWARDED_SIGNALS
        if hasattr(launcher.signal, name)
    }

    class ObservedProcess(subprocess.Popen):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            processes.append(self)
            assert self.stderr is not None
            rescue.callback(self.stderr.close)
            rescue.callback(process_tree.stop_process_tree, self)

        def wait(self, timeout: float | None = None) -> int:
            if stage == "wait" and timeout == 0.1:
                await_ready()
                raise RuntimeError("wait失敗")
            return super().wait(timeout=timeout)

    def await_ready() -> None:
        deadline = time.monotonic() + 30
        while not release.with_suffix(".ready").exists():
            assert processes[0].poll() is None and time.monotonic() < deadline
            time.sleep(0.01)

    def start(reader: threading.Thread) -> None:
        readers.append(reader)
        if stage == "reader":
            await_ready()
            raise RuntimeError("reader失敗")
        original_start(reader)

    def set_signal(signum: int, handler: Any) -> Any:
        if stage == "signal" and signum == launcher.signal.SIGTERM and callable(handler):
            await_ready()
            raise RuntimeError("signal失敗")
        return original_signal(signum, handler)

    def stop(process: subprocess.Popen, **kwargs: Any) -> None:
        original_stop(process, **kwargs)
        if stage == "stop":
            raise RuntimeError("stop失敗")

    monkeypatch.setattr(launcher.subprocess, "Popen", ObservedProcess)
    monkeypatch.setattr(launcher.threading.Thread, "start", start)
    monkeypatch.setattr(launcher.signal, "signal", set_signal)
    monkeypatch.setattr(launcher, "_stop_server_process", stop)
    monkeypatch.setattr(launcher.tempfile, "tempdir", str(tmp_path))
    command = [sys.executable, "-c", late_descendant.held_source(release)]
    if stage == "stop":
        command = [sys.executable, "-c", "pass"]
    with pytest.raises(RuntimeError, match=stage):
        launcher._run_agents_server(command, dict(os.environ))
    assert len(processes) == 1 and processes[0].poll() is not None
    assert processes[0].stderr is not None and processes[0].stderr.closed
    assert all(not reader.is_alive() for reader in readers)
    assert not list(tmp_path.glob("agent-toolkit-agents-server-launch-*.json"))
    assert previous == {name: launcher.signal.getsignal(getattr(launcher.signal, name)) for name in previous}


@pytest.mark.skipif(os.name == "nt", reason="独立POSIX groupとSIGTERM無視を実プロセスで検証する")
@pytest.mark.parametrize("orphaned", [False, True])
def test_launcher_stops_stubborn_group_with_bounded_wait(
    orphaned: bool, launcher: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    marker = tmp_path / "ready"
    source = (
        "import os,pathlib,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); "
        + late_descendant.held_source(tmp_path / "stubborn.release")
    )
    if orphaned:
        source = f"import subprocess,sys; subprocess.Popen([sys.executable, '-c', {source!r}])"
    monkeypatch.setattr(launcher, "_STOP_TIMEOUT", 0.1)
    acquired: list[subprocess.Popen] = []
    children: list[psutil.Process] = []
    with contextlib.ExitStack() as rescue:
        with launcher._server_lifetime([sys.executable, "-c", source], dict(os.environ), [], None) as process:
            acquired.append(process)

            while not (marker.exists() and marker.read_text(encoding="utf-8")):
                time.sleep(0.01)
            child = psutil.Process(int(marker.read_text(encoding="utf-8")))
            children.append(child)
            rescue.callback(process_tree.reclaim_descendants, [child])
            if orphaned:
                assert process.wait() == 0
        assert len(acquired) == len(children) == 1
        assert acquired[0].poll() is not None
        assert acquired[0].stderr is not None and acquired[0].stderr.closed
        while True:
            try:
                if children[0].status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                    break
            except psutil.NoSuchProcess:
                break
            time.sleep(0.01)


@pytest.mark.skipif(os.name == "nt", reason="POSIXの停止無視と所有groupの強制回収を観測する")
@pytest.mark.parametrize("diagnostics", [True, False], ids=["diagnostics", "plain"])
def test_launcher_signal_reaches_bounded_reclaim(tmp_path: pathlib.Path, diagnostics: bool) -> None:
    script = tmp_path / "launcher_probe.py"
    ready = tmp_path / "ready.json"
    script.write_text(
        "import importlib.util, json, os, pathlib, signal, subprocess, sys, time\n"
        "if len(sys.argv) > 1:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"    pathlib.Path({str(ready)!r}).write_text(str(os.getpid()))\n"
        f"    exec({late_descendant.held_source(tmp_path / 'signal.release')!r})\n"
        "else:\n"
        f"    spec = importlib.util.spec_from_file_location('probe_launch', {str(_LAUNCH_RUNTIME)!r})\n"
        "    module = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(module)\n"
        "    module._SERVER_SHUTDOWN_TIMEOUT = .1\n"
        "    module._STOP_TIMEOUT = .1\n"
        "    sys.exit(module._run_agents_server([sys.executable, __file__, 'child'],\n"
        f"        dict(os.environ), record_diagnostics={diagnostics!r}))\n",
        encoding="utf-8",
    )
    targets: list[psutil.Process] = []
    with process_tree.process_scope([sys.executable, str(script)], start_new_session=True) as process:
        try:
            while not ready.exists():
                assert process.poll() is None
                time.sleep(0.01)
            targets = process_tree.collect_descendants(process.pid)
            assert len(targets) == 1
            process.send_signal(signal.SIGTERM)
            assert process.wait() == 128 + signal.SIGKILL
            assert all(
                not target.is_running() or target.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD) for target in targets
            )
        finally:
            process_tree.reclaim_processes(targets, timeout=0.5)


@pytest.mark.skipif(os.name == "nt", reason="POSIXの停止シグナルを終了診断の書込中に届ける")
def test_launcher_keeps_exit_diagnostics_when_stopped_while_writing(tmp_path: pathlib.Path) -> None:
    script = tmp_path / "launcher_probe.py"
    diagnostics = tmp_path / "instance.jsonl"
    script.write_text(
        "import importlib.util, json, os, pathlib, signal, sys\n"
        "if len(sys.argv) > 1:\n"
        "    pathlib.Path(os.environ[sys.argv[1]]).write_text(json.dumps({'diagnostics_path': sys.argv[2]}))\n"
        "    sys.exit(3)\n"
        f"spec = importlib.util.spec_from_file_location('probe_launch', {str(_LAUNCH_RUNTIME)!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "from agent_toolkit._agents_server import logging_config\n"
        "append = logging_config.append_instance_event\n"
        "def stopped_while_writing(*args, **kwargs):\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
        "    return append(*args, **kwargs)\n"
        "logging_config.append_instance_event = stopped_while_writing\n"
        "child = [sys.executable, __file__, logging_config.LAUNCH_RECORD_ENV, "
        f"{str(diagnostics)!r}]\n"
        "sys.exit(module._run_agents_server(child, dict(os.environ)))\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert result.returncode == 3, result.stderr
    [exited] = [json.loads(line) for line in diagnostics.read_text(encoding="utf-8").splitlines()]
    assert (exited["event"], exited["returncode"]) == ("process_exited", 3)
    assert [received["signal"] for received in exited["launcher_signals"]] == ["SIGTERM"]


@pytest.mark.parametrize("parent_alive", [True, False])
def test_windows_launcher_observes_parent_handle(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch, parent_alive: bool
) -> None:
    closed: list[int] = []

    def open_process(_access: int, _inherit: bool, pid: int) -> int:
        assert pid == launcher._PARENT_PID
        return 123

    def wait_handle(handle: int, timeout: int) -> int:
        assert handle == 123 and timeout == 0
        return 258 if parent_alive else 0

    def close_handle(handle: int) -> None:
        closed.append(handle)

    kernel = SimpleNamespace(OpenProcess=open_process, WaitForSingleObject=wait_handle, CloseHandle=close_handle)
    monkeypatch.setattr(launcher, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(launcher.ctypes, "WinDLL", lambda *_args, **_kwargs: kernel, raising=False)
    with launcher._parent_monitor() as alive:
        assert alive() is parent_alive
    assert closed == [123]


def test_public_launcher_preserves_argument_error_exit_status(tmp_path: pathlib.Path) -> None:
    env = dict(os.environ)
    env["AGENT_TOOLKIT_RUNTIME_DATA"] = str(tmp_path / "runtime")
    _prepared(env)
    result = subprocess_diagnostics.run_with_timeout_diagnostics(
        [sys.executable, str(_PROJECT_ROOT / "scripts" / "launch.py"), "agent_toolkit/atk.py", "__invalid_launch_test__"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 2
    assert b"__invalid_launch_test__" in result.stderr


@pytest.mark.cpu_limit(
    1.0,
    reason=("公開hook/CLIと実ファイル・プロセスを通す結合境界。修正前Linux4並列全件計測の所有CPU最大0.439秒。"),
)
@pytest.mark.parametrize("project_environment", [None, "", "別の仮想環境"])
def test_launcher_restores_callers_project_environment_for_children(
    tmp_path: pathlib.Path,
    project_environment: str | None,
) -> None:
    env = dict(os.environ)
    env["AGENT_TOOLKIT_RUNTIME_DATA"] = str(tmp_path / "runtime")
    other = tmp_path / "別の仮想環境"
    venv.EnvBuilder(with_pip=False).create(other)
    marker = other / "package.dist-info" / "RECORD"
    marker.parent.mkdir()
    marker.write_text("呼出元のメタデータ", encoding="utf-8")
    before = {path.relative_to(other): path.read_bytes() for path in other.rglob("*") if path.is_file()}
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    expected = str(other) if project_environment else project_environment
    if expected is not None:
        env["UV_PROJECT_ENVIRONMENT"] = expected
    _prepared(env)
    result = subprocess.run(
        [
            sys.executable,
            str(_PROJECT_ROOT / "scripts" / "launch.py"),
            "agent_toolkit/_testing/child_environment_probe.py",
            sys.executable,
            "-c",
            "import json, os, sys; print(json.dumps({'project': os.environ.get('UV_PROJECT_ENVIRONMENT'), "
            "'cwd': os.getcwd(), 'argv': sys.argv[1:]})); print('子の診断', file=sys.stderr); sys.exit(7)",
            "空 白",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=120,
    )
    assert result.returncode == 7, result.stderr
    observed = json.loads(result.stdout)
    assert observed == {"project": expected, "cwd": str(tmp_path), "argv": ["空 白"]}
    assert "子の診断" in result.stderr
    assert {path.relative_to(other): path.read_bytes() for path in other.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("option", ["--prepare", "--prepare-if-missing"])
@pytest.mark.parametrize("failure", ["exit", "exception"])
def test_prepare_failure_reports_recovery_once_without_publication(
    launcher: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    option: str,
    failure: str,
) -> None:
    root = _plugin_root(tmp_path / "plugin")
    target = root / "target.py"
    target.write_text("", encoding="utf-8")
    monkeypatch.setenv(plugin_environment.RUNTIME_DATA_ENV, str(tmp_path / "runtime"))
    monkeypatch.setattr(sys, "argv", ["launch.py", "--project", str(root), option, str(target)])
    monkeypatch.setattr(launcher.shutil, "which", lambda *_args, **_kwargs: "uv")

    class FailedProcess:
        def wait(self, timeout: float) -> int:
            assert timeout > 0
            if failure == "exception":
                raise OSError("同期の例外診断")
            print("同期コマンドの診断", file=sys.stderr)
            return 23

    @contextlib.contextmanager
    def lifetime(_arguments: list[str], **_kwargs: Any) -> Generator[FailedProcess]:
        yield FailedProcess()

    def unexpected_launch(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("失敗した準備の後に対象を起動した")

    monkeypatch.setattr(launcher, "_server_lifetime", lifetime)
    monkeypatch.setattr(launcher.os, "execve", unexpected_launch)
    assert launcher.main() == (23 if failure == "exit" else 1)
    output = capsys.readouterr()
    assert not output.out
    assert ("同期コマンドの診断" if failure == "exit" else "同期の例外診断") in output.err
    assert ("依存同期が失敗" if failure == "exit" else "共有依存環境を準備できません") in output.err
    assert output.err.count("次の操作:") == 1
    assert output.err.count("install-claude-cloud.sh") == 1
    assert "共有依存環境が未準備" not in output.err
    assert plugin_environment.prepared_python(root, dict(os.environ)) is None


def test_prepare_syncs_dependencies_only_and_publishes_after_success(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    root = _plugin_root(tmp_path / "plugin")
    environment = {plugin_environment.RUNTIME_DATA_ENV: str(tmp_path / "runtime")}
    observed: list[list[str]] = []

    class PreparedProcess:
        def wait(self, timeout: float) -> int:
            assert 0 < timeout <= launcher._PREPARE_TIMEOUT
            return 0

    @contextlib.contextmanager
    def lifetime(
        arguments: list[str], *, environment: dict[str, str], cwd: pathlib.Path, **_kwargs: Any
    ) -> Generator[PreparedProcess]:
        observed.append(arguments)
        assert cwd == root
        executable = plugin_environment.python_path(pathlib.Path(environment["VIRTUAL_ENV"]))
        executable.parent.mkdir(parents=True)
        executable.write_text("", encoding="utf-8")
        yield PreparedProcess()

    monkeypatch.setattr(launcher, "_server_lifetime", lifetime)
    assert launcher._prepare(root, "uv", environment) == 0
    assert observed == [
        [
            "uv",
            "sync",
            "--script",
            str(root / "scripts" / "launch.py"),
            "--active",
            "--python",
            str(plugin_environment.base_python()),
            "--locked",
        ]
    ]
    assert plugin_environment.prepared_python(root, environment) is not None


def _wait_until_ended(processes: list[psutil.Process]) -> None:
    # SIGKILLの送信と子孫の終了状態への遷移は非同期なので、状態を有限時間待つ。 pyfltr: allow-comment(外部制約)
    for child in processes:
        while True:
            try:
                if child.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                    break
            except psutil.NoSuchProcess:
                break
            time.sleep(0.01)


@pytest.mark.skipif(os.name == "nt", reason="POSIXの終了シグナルと所有プロセスグループの回収を実プロセスで検証する")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", signal.SIGTERM)])
@pytest.mark.parametrize("option", ["--prepare", "--prepare-if-missing"])
def test_prepare_stops_sync_and_exits_when_signaled(tmp_path: pathlib.Path, signum: signal.Signals, option: str) -> None:
    ignored = signal.SIGINT if signum == signal.SIGHUP else signal.SIGHUP
    root = _plugin_root(tmp_path / "plugin")
    target = root / "target.py"
    launched = tmp_path / "launched"
    target.write_text(f"import pathlib; pathlib.Path({str(launched)!r}).touch()", encoding="utf-8")
    ready = tmp_path / "ready"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, subprocess, sys\n"
        f"child = subprocess.Popen([sys.executable, '-c', {late_descendant.held_source(tmp_path / 'uv.release')!r}])\n"
        f"ready = pathlib.Path({str(ready)!r})\n"
        "ready.with_suffix('.tmp').write_text(str(child.pid))\n"
        "ready.with_suffix('.tmp').replace(ready)\n"
        "child.wait()\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    waiting = tmp_path / "waiting"
    script = (
        "import importlib.util, pathlib, signal, sys\n"
        f"signal.signal(signal.{ignored.name}, signal.SIG_IGN)\n"
        f"spec = importlib.util.spec_from_file_location('probe_launch', {str(_LAUNCH_RUNTIME)!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "wait = module._wait_until_signaled\n"
        "def wait_after_marking(*args, **kwargs):\n"
        f"    pathlib.Path({str(waiting)!r}).touch()\n"
        "    return wait(*args, **kwargs)\n"
        "module._wait_until_signaled = wait_after_marking\n"
        f"sys.argv = ['launch.py', '--project', {str(root)!r}, {option!r}, {str(target)!r}]\n"
        "sys.exit(module.main())\n"
    )
    environment = {
        **os.environ,
        plugin_environment.RUNTIME_DATA_ENV: str(tmp_path / "runtime"),
        "PATH": os.pathsep.join([str(uv.parent), os.environ["PATH"]]),
    }
    owned: list[psutil.Process] = []
    with process_tree.process_scope([sys.executable, "-c", script], env=environment, start_new_session=True) as process:
        try:
            while not (ready.exists() and waiting.exists()):
                assert process.poll() is None
                time.sleep(0.01)
            owned = process_tree.collect_descendants(process.pid)
            assert len(owned) == 2
            process.send_signal(ignored)
            process.send_signal(signum)
            assert process.wait(timeout=30) == 128 + signum
            _wait_until_ended(owned)
        finally:
            process_tree.reclaim_processes(owned, timeout=0.5)
    assert not launched.exists()
    assert plugin_environment.prepared_python(root, environment) is None


@pytest.mark.skipif(os.name == "nt", reason="POSIXの所有プロセスグループ回収を実プロセスで検証する")
def test_prepare_timeout_reclaims_its_descendants(
    launcher: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, request: pytest.FixtureRequest
) -> None:
    root = _plugin_root(tmp_path / "plugin")
    environment = {plugin_environment.RUNTIME_DATA_ENV: str(tmp_path / "runtime")}
    ready = tmp_path / "ready"
    probe = tmp_path / "sync_probe.py"
    probe.write_text(
        "import pathlib, subprocess, sys\n"
        f"child = subprocess.Popen([sys.executable, '-c', {late_descendant.held_source(tmp_path / 'prepare.release')!r}])\n"
        "ready = pathlib.Path(sys.argv[1])\n"
        "temporary = ready.with_suffix('.tmp')\n"
        "temporary.write_text(str(child.pid))\n"
        "temporary.replace(ready)\n"
        "child.wait()\n",
        encoding="utf-8",
    )
    original_lifetime = launcher._server_lifetime
    children: list[psutil.Process] = []

    @contextlib.contextmanager
    def lifetime(_arguments: list[str], *, environment: dict[str, str], **kwargs: Any) -> Generator[subprocess.Popen]:
        with original_lifetime([sys.executable, str(probe), str(ready)], {**os.environ, **environment}, **kwargs) as process:
            while not ready.exists():
                time.sleep(0.01)
            assert ready.exists(), "準備プロセスが子の起動を通知していない"
            children.append(psutil.Process(int(ready.read_text(encoding="utf-8"))))
            request.addfinalizer(lambda: process_tree.reclaim_processes(children))
            yield process

    monkeypatch.setattr(launcher, "_server_lifetime", lifetime)
    monkeypatch.setattr(launcher, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(launcher, "_PREPARE_TIMEOUT", 0.01)
    assert launcher._prepare(root, "fake-uv", environment) == 1
    assert plugin_environment.prepared_python(root, environment) is None
    assert children
    _wait_until_ended(children)


@pytest.mark.parametrize("failure", [None, "assign", "terminate"])
def test_launcher_windows_job_ownership(launcher: ModuleType, monkeypatch: pytest.MonkeyPatch, failure: str | None) -> None:
    events = []

    class Job:
        def __enter__(self):
            events.append("job")
            return self

        def __exit__(self, *_args):
            events.append("close-job")

        def close(self):
            events.append("failed-job-close")

        def assign_suspended(self, handle, pid):
            assert (handle, pid) == (123, 456)
            events.append("assign")
            if failure == "assign":
                raise OSError("assign")

        def terminate(self, **_kwargs):
            events.append("terminate")
            if failure == "terminate":
                raise OSError("terminate")

    class Process:
        _handle = 123
        pid = 456
        stdin = None
        stdout = None
        stderr = SimpleNamespace(close=lambda: events.append("close-pipe"))

        def poll(self):
            return None if failure == "assign" else 0

        def kill(self):
            events.append("kill")

        def wait(self, **_kwargs):
            events.append("wait")
            return 0

    def popen(*_args, **kwargs):
        assert events == ["job"]
        assert kwargs["creationflags"] == windows_job.CREATE_SUSPENDED
        events.append("spawn")
        return Process()

    monkeypatch.setattr(windows_job, "WindowsJob", Job)
    monkeypatch.setattr(launcher, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(launcher.subprocess, "Popen", popen)
    monkeypatch.setattr(launcher, "_tee_stderr", lambda *_args, **_kwargs: None)
    if failure:
        with pytest.raises(OSError, match=failure), launcher._server_lifetime([], {}, [], bytearray()):
            pass
    else:
        with launcher._server_lifetime([], {}, [], bytearray()):
            events.append("body")
    assert events[:3] == ["job", "spawn", "assign"]
    assert "terminate" in events
    assert events[-2:] == ["close-pipe", "close-job"]
    if failure == "assign":
        assert "kill" in events


def test_signal_handler_uses_clock_bound_before_delivery(launcher: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[dict[str, str]] = []
    process: Any = object()
    handler = launcher._forwarding_handler(process, received)
    monkeypatch.setattr(launcher, "datetime", None)
    handler(signal.SIGTERM, None)
    handler(signal.SIGTERM, None)
    assert [event["signal"] for event in received] == ["SIGTERM", "SIGTERM"]
    assert all(event["at"].endswith("+00:00") for event in received)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="実Windows Jobの継承とbreakawayが必要")
def test_launcher_job_reclaims_orphan_and_preserves_breakaway(launcher: ModuleType, tmp_path: pathlib.Path) -> None:
    marker = tmp_path / "children.json"
    child_source = "import time; time.sleep(60)"
    source = (
        "import json,pathlib,subprocess,sys; "
        f"child=subprocess.Popen([sys.executable,'-c',{child_source!r}]); "
        f"detached=subprocess.Popen([sys.executable,'-c',{child_source!r}],creationflags=0x01000000,"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(marker)!r}).write_text(json.dumps([child.pid,detached.pid]))"
    )
    detached = None
    with subprocess.Popen([sys.executable, "-c", child_source]) as unrelated:
        try:
            with launcher._server_lifetime([sys.executable, "-c", source], dict(os.environ), [], bytearray()) as process:
                assert process.wait(timeout=15) == 0
                child_pid, detached_pid = json.loads(marker.read_text())
                detached = psutil.Process(detached_pid)
                child = psutil.Process(child_pid)
                assert child.is_running()

            child.wait()
            assert detached.is_running()
            assert unrelated.poll() is None
        finally:
            unrelated.kill()
            unrelated.wait()
            if detached is not None:
                detached.kill()
                detached.wait()


def _launcher_stderr_tail(launcher: ModuleType, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, data: bytes) -> str:
    events = tmp_path / "events.jsonl"

    @contextlib.contextmanager
    def lifetime(_arguments, _environment, _received, buffer, **_kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stderr", io.TextIOWrapper(io.BytesIO(), encoding="utf-8"))
            launcher._tee_stderr(io.BytesIO(data), buffer)
        yield object()

    monkeypatch.setattr(launcher, "_server_lifetime", lifetime)
    monkeypatch.setattr(launcher, "_wait_server", lambda *_args: 1)
    monkeypatch.setattr(logging_config, "read_launch_record", lambda _path: events)

    assert launcher._run_agents_server([], {}) == 1
    return json.loads(events.read_text(encoding="utf-8"))["stderr_tail"]


def test_launcher_termination_diagnostic_redacts_stderr_tail(
    launcher: ModuleType, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "A" * 48
    tail = "z" * 16350
    data = f"https://{token}@example.org\n{tail}".encode()
    saved = _launcher_stderr_tail(launcher, tmp_path, monkeypatch, data=data)
    assert saved == f"https://[REDACTED]@example.org\n{tail}"


def test_launcher_termination_diagnostic_hides_key_started_before_window(
    launcher: ModuleType, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "synthetic-key-body-0123456789"
    key_type = "PRIVATE" + " KEY"
    data = f"-----BEGIN RSA {key_type}-----\n".encode() + f"{secret}\n".encode() * 3000
    saved = _launcher_stderr_tail(launcher, tmp_path, monkeypatch, data=data)
    assert secret not in saved
