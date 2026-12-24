import contextlib
import importlib.util
import io
import json
import os
import pathlib
import signal
import sys
import types
import typing

import psutil
import pytest
from agent_toolkit._agents_server import mcp_door, plugin_root
from agent_toolkit._common import plugin_root_leases, process_identity, state_paths

_LAUNCH_PATH = pathlib.Path(__file__).resolve().parents[1] / "agent_toolkit/_agents_server/launch_runtime.py"


def _load_launch() -> typing.Any:
    spec = importlib.util.spec_from_file_location("launch_under_test", _LAUNCH_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("has_door", [True, False], ids=["current-root", "legacy-root"])
def test_agents_server_uses_the_door_only_when_the_root_has_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, has_door: bool
) -> None:
    """中継を持たない古い配布rootは`--serve`を受け付けないため、直接起動する。  pyfltr: allow-comment"""
    launch_runtime = _load_launch()
    root = tmp_path / "root"
    target = root / "agent_toolkit" / "agents_server_mcp.py"
    target.parent.mkdir(parents=True)
    target.write_text("", encoding="utf-8")
    if has_door:
        door = root / "agent_toolkit" / "_agents_server" / "mcp_door.py"
        door.parent.mkdir(parents=True)
        door.write_text("", encoding="utf-8")
    calls: list[str] = []

    def fake_door(command: list[str], selected: pathlib.Path) -> int:
        assert command[-2:] == [str(target.resolve()), "--serve"] and selected == root.resolve()
        calls.append("door")
        return 0

    def fake_run(arguments: list[str], environment: dict[str, str], **kwargs: typing.Any) -> int:
        del environment, kwargs
        calls.append(f"direct:{arguments[-1]}")
        return 0

    def fake_lock(*args: typing.Any, **kwargs: typing.Any) -> contextlib.AbstractContextManager[None]:
        del args, kwargs
        return contextlib.nullcontext()

    def fake_environment(*args: typing.Any, **kwargs: typing.Any) -> dict[str, str]:
        del args, kwargs
        return {}

    def fake_prepared_python(*args: typing.Any, **kwargs: typing.Any) -> pathlib.Path:
        del args, kwargs
        return pathlib.Path(sys.executable)

    def fake_which(*args: typing.Any, **kwargs: typing.Any) -> str:
        del args, kwargs
        return "uv"

    monkeypatch.setattr(mcp_door, "run", fake_door)
    monkeypatch.setattr(launch_runtime, "_run_agents_server", fake_run)
    monkeypatch.setattr(launch_runtime.environment_usage, "lock", fake_lock)
    monkeypatch.setattr(launch_runtime.plugin_environment, "launch_environment", fake_environment)
    monkeypatch.setattr(launch_runtime.plugin_environment, "direct_environment", fake_environment)
    monkeypatch.setattr(launch_runtime.plugin_environment, "prepared_environment_python", fake_prepared_python)
    monkeypatch.setattr(launch_runtime.plugin_environment, "project_environment", fake_prepared_python)
    monkeypatch.setattr(launch_runtime.shutil, "which", fake_which)
    monkeypatch.setattr(sys, "argv", ["launch_runtime.py", "--project", str(root), "agent_toolkit/agents_server_mcp.py"])

    assert launch_runtime.main() == 0
    assert calls == (["door"] if has_door else [f"direct:{target.resolve()}"])


@pytest.mark.parametrize("case", ["pre", "agy", "timeout", "cancel", "changed"])
def test_hook_starts_prepared_python_under_monitor(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, case: str) -> None:
    """再入せずにhookを起動し、監視と回収が終わるまで共有ロックを保つ。"""
    if case == "cancel" and os.name == "nt":
        pytest.skip("Windowsの取消は所有Jobが担う")
    launch_runtime = _load_launch()
    target = tmp_path / "agent_toolkit" / "hook.py"
    target.parent.mkdir()
    target.touch()
    subcommand = ["antigravity", "PreInvocation"] if case == "agy" else ["pretooluse"]
    payload = {"workspacePaths": [str(tmp_path)]} if case == "agy" else {"cwd": str(tmp_path)}
    raw = ("  " + json.dumps({**payload, "marker": "入力"}, ensure_ascii=False) + "\n").encode()
    input_path = tmp_path / "input"
    input_path.write_bytes(raw)
    direct_env = {"PYTHONPATH": str(tmp_path)}
    prepared_python = pathlib.Path(sys.executable)
    events: list[str] = []
    usage_fds: tuple[int, ...] = ()

    @contextlib.contextmanager
    def fake_lock(environment: pathlib.Path) -> typing.Generator[typing.BinaryIO]:
        nonlocal usage_fds
        assert environment == tmp_path
        with (tmp_path / "usage-lock").open("wb") as handle:
            usage_fds = () if os.name == "nt" else (handle.fileno(),)
            events.append("lock")
            try:
                yield handle
            finally:
                events.append("unlock")

    class Process:
        def wait(self, *, timeout: float) -> int:
            assert 0 < timeout <= 0.1
            return 17

    process = Process()

    @contextlib.contextmanager
    def fake_lifetime(
        arguments: list[str],
        environment: dict[str, str],
        received: list[dict[str, str]],
        tail: bytearray,
        *,
        stdin: typing.BinaryIO,
        cwd: pathlib.Path,
        pass_fds: tuple[int, ...],
        fork_site_packages: pathlib.Path | None,
    ) -> typing.Generator[Process]:
        assert arguments == [str(prepared_python), str(target), *subcommand]
        assert fork_site_packages is None
        assert environment == direct_env
        assert cwd == tmp_path
        assert stdin.read() == raw
        assert pass_fds == usage_fds
        assert not tail
        events.append("spawn")
        if case == "cancel":
            received.append({"signal": "SIGTERM"})
        try:
            yield process
        finally:
            events.append("reclaim")

    def stop(child: Process, *, signum: int, graceful_timeout: float) -> None:
        assert child is process and signum == signal.SIGKILL and graceful_timeout == 0
        events.append("cancel")

    changed = tmp_path / "changed-by-update"
    keys = iter((tmp_path, changed if case == "changed" else tmp_path, changed))

    def python_for_key(selected: pathlib.Path) -> pathlib.Path:
        assert selected == tmp_path
        return prepared_python

    def environment_for_key(*_args, selected: pathlib.Path) -> dict[str, str]:
        assert selected == tmp_path
        return direct_env

    monkeypatch.setattr(launch_runtime.plugin_environment, "prepared_environment_python", python_for_key)
    monkeypatch.setattr(launch_runtime.plugin_environment, "project_environment", lambda *_: next(keys))
    monkeypatch.setattr(launch_runtime.plugin_environment, "direct_environment", environment_for_key)
    monkeypatch.setattr(launch_runtime.environment_usage, "lock", fake_lock)
    monkeypatch.setattr(launch_runtime.shutil, "which", lambda *_: "uv")
    monkeypatch.setattr(launch_runtime, "_server_lifetime", fake_lifetime)
    monkeypatch.setattr(launch_runtime, "_stop_server_process", stop)
    if case == "timeout":
        monkeypatch.setattr(launch_runtime, "_HOOK_TIMEOUT", 0)
    monkeypatch.setattr(sys, "argv", ["launch_runtime.py", "--project", str(tmp_path), str(target), *subcommand])
    with input_path.open("r", encoding="utf-8") as input_stream:
        monkeypatch.setattr(sys, "stdin", input_stream)
        assert (
            launch_runtime.main() == {"pre": 17, "agy": 17, "timeout": 124, "cancel": 128 + signal.SIGTERM, "changed": 1}[case]
        )
    assert next(keys) == changed
    if case == "changed":
        assert events == ["lock", "unlock"]
        return
    assert events == ["lock", "spawn", *(["cancel"] if case == "cancel" else []), "reclaim", "unlock"]


@pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse", "UserPromptSubmit"])
def test_unprepared_hook_returns_context(monkeypatch, tmp_path, capsys, event):
    launch_runtime = _load_launch()
    target = tmp_path / "agent_toolkit" / "hook.py"
    target.parent.mkdir()
    target.touch()
    raw = io.BytesIO(json.dumps({"hook_event_name": event}).encode())
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(raw))
    monkeypatch.setattr(sys, "argv", ["launch_runtime.py", "--project", str(tmp_path), str(target)])
    monkeypatch.setattr(launch_runtime.plugin_environment, "project_environment", lambda *_: tmp_path)
    monkeypatch.setattr(launch_runtime.plugin_environment, "prepared_environment_python", lambda *_: None)
    monkeypatch.setattr(launch_runtime.shutil, "which", lambda *_: "uv")

    assert launch_runtime.main() == 1
    captured = capsys.readouterr()
    response = json.loads(captured.out)["hookSpecificOutput"]
    assert response["hookEventName"] == event
    assert "未準備" in response["additionalContext"] and "準備状態" in response["additionalContext"]
    assert "未準備" in captured.err


@pytest.mark.parametrize(("value", "status"), [('"1行目\n100%OS%"', 5), ('"say "x" y"', 22222), ("R&D", 22222)])
def test_batch_launch_restores_or_refuses_cut_arguments(monkeypatch, tmp_path, capsys, value, status):
    launch_runtime = _load_launch()
    target = tmp_path / "agent_toolkit" / "atk.py"
    target.parent.mkdir()
    target.touch()
    line = f'C:\\WINDOWS\\system32\\cmd.exe /c ""C:\\bin\\atk.cmd" agents {value} --last"'
    monkeypatch.setenv("AGENT_TOOLKIT_BATCH_COMMAND_LINE", line)
    monkeypatch.setattr(sys, "argv", ["launch_runtime.py", "--project", str(tmp_path), str(target), "agents", "1行目"])
    monkeypatch.setattr(launch_runtime.plugin_environment, "project_environment", lambda *_: tmp_path)
    monkeypatch.setattr(launch_runtime.plugin_environment, "prepared_environment_python", lambda *_: None)
    monkeypatch.setattr(launch_runtime.shutil, "which", lambda *_: "uv")
    received = []
    monkeypatch.setattr(launch_runtime.dotfiles_mode, "dispatch_arguments", lambda values: received.append(values) or 5)

    assert launch_runtime.main() == status
    assert received == ([["agents", "1行目\n100%OS%", "--last"]] if status == 5 else [])
    assert ("次の操作: " in capsys.readouterr().err) is (status != 5)
    assert "AGENT_TOOLKIT_BATCH_COMMAND_LINE" not in os.environ


@pytest.mark.parametrize("changes_before_sync", [False, True])
def test_prepare_does_not_publish_changed_environment(monkeypatch, tmp_path, capsys, changes_before_sync):
    launch_runtime = _load_launch()
    target = tmp_path / "selected"
    changed = tmp_path / "changed-by-update"
    keys = iter((changed,) if changes_before_sync else (target, changed))
    syncs = []

    @contextlib.contextmanager
    def sync(*_args, **kwargs):
        syncs.append(kwargs["environment"]["VIRTUAL_ENV"])
        yield types.SimpleNamespace(wait=lambda **_kwargs: 0)

    monkeypatch.setattr(launch_runtime, "_server_lifetime", sync)
    monkeypatch.setattr(
        launch_runtime.plugin_environment, "launch_environment", lambda *_: {"UV_PROJECT_ENVIRONMENT": str(target)}
    )
    monkeypatch.setattr(launch_runtime.plugin_environment, "project_environment", lambda *_: next(keys))
    monkeypatch.setattr(launch_runtime.plugin_environment, "prepared_environment_python", lambda *_: None)
    monkeypatch.setattr(
        launch_runtime.plugin_environment,
        "publish_prepared_environment",
        lambda *_args, **_kwargs: pytest.fail("公開してはならない"),
    )

    assert launch_runtime._prepare(tmp_path, "uv", {}) == 1
    assert syncs == ([] if changes_before_sync else [str(target)])
    assert "依存の固定内容が変更された" in capsys.readouterr().err


@pytest.mark.parametrize("registered", [False, True])
def test_exit_paths_release_own_lease_and_keep_services_copy(tmp_path, monkeypatch, registered):
    source = tmp_path / "1.0.0"
    (source / ".claude-plugin").mkdir(parents=True)
    (source / ".claude-plugin/plugin.json").write_text('{"version":"1.0.0"}', encoding="utf-8")
    path = source / "agent_toolkit/_agents_server/service.py"
    path.parent.mkdir(parents=True)
    path.touch()
    root = plugin_root.resolve_stable_plugin_root(source, independent=True)
    leases = state_paths.state_dir() / "plugin-root-leases"
    (own,) = leases.glob(f"*-{os.getpid()}.json")
    if registered:
        other = psutil.Process(os.getppid())
        record = json.loads(own.read_text(encoding="utf-8"))
        record.update(pid=other.pid, created_at=other.create_time(), start_id=process_identity.start_id(other))
        other_record = own.with_name(f"{own.stem.rsplit('-', 1)[0]}-{other.pid}.json")
        with plugin_root_leases.plugin_root_lock(root.parent):
            other_record.write_text(json.dumps(record), encoding="utf-8")
        monkeypatch.setattr(plugin_root_leases, "_current_processes", lambda: [])
    else:
        service = psutil.Process()
        monkeypatch.setattr(service, "cmdline", lambda: ["python", str(root / path.relative_to(source))])
        monkeypatch.setattr(plugin_root_leases, "_current_processes", lambda: [service])

    launch_runtime = _load_launch()
    monkeypatch.setattr(plugin_root, "SERVER_PLUGIN_ROOT", root)
    monkeypatch.setattr(launch_runtime.environment_usage, "lock", contextlib.nullcontext)
    monkeypatch.setattr(launch_runtime.shutil, "which", lambda _name: "uv")
    monkeypatch.setattr(launch_runtime.plugin_environment, "project_environment", lambda *_args: tmp_path)
    monkeypatch.setattr(
        launch_runtime.plugin_environment, "prepared_environment_python", lambda *_args: pathlib.Path(sys.executable)
    )
    monkeypatch.setattr(launch_runtime.plugin_environment, "direct_environment", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(launch_runtime, "_run_agents_server", lambda *_args, **_kwargs: 17)
    monkeypatch.setattr(
        sys, "argv", ["launch_runtime.py", "--project", str(source), "--agents-service", str(path), str(tmp_path), "G1"]
    )
    assert launch_runtime.main() == 17

    assert not own.exists()
    assert (root / path.relative_to(source)).is_file()


_PROBE = """
import json, os, signal, sys, time
if sys.argv[1] == "sleep":
    time.sleep(30)
import psutil  # 依存環境のsite-packagesから読めること
print(json.dumps({
    "argv": sys.argv[1:],
    "path": sys.path,
    "prefix": sys.prefix,
    "executable": sys.executable,
    "cwd": os.getcwd(),
    "stdin": sys.stdin.buffer.read().decode(),
    "marker": os.environ.get("PROBE_MARKER"),
    "session_leader": os.getsid(0) == os.getpid(),
    "agent_toolkit_loaded": any(name.startswith("agent_toolkit") for name in sys.modules),
    "psutil": psutil.__name__,
}))
print("probe-stderr", file=sys.stderr)
sys.exit(int(sys.argv[2]))
"""

_DRIVER = """
import importlib.util, json, pathlib, sys
spec = importlib.util.spec_from_file_location("launch_under_test", sys.argv[1])
launch_runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launch_runtime)
launch_runtime._HOOK_TIMEOUT = float(sys.argv[2])
selected = pathlib.Path(sys.prefix) if sys.argv[3] == "fork" else None
probe = sys.argv[4]
environment = {"PATH": "/usr/bin:/bin", "PYTHONPATH": sys.argv[5], "PROBE_MARKER": "環境"}
sys.exit(launch_runtime._run_hook([sys.executable, probe, *sys.argv[6:]], environment, pass_fds=(), selected=selected))
"""


def _run_launch_driver(tmp_path: pathlib.Path, mode: str, *arguments: str, timeout: str = "60") -> typing.Any:
    import subprocess

    probe = tmp_path / "hook_probe.py"
    probe.write_text(_PROBE, encoding="utf-8")
    driver = tmp_path / "driver.py"
    driver.write_text(_DRIVER, encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    payload = json.dumps({"cwd": str(work), "marker": "入力"}, ensure_ascii=False)
    root = str(_LAUNCH_PATH.parents[2])
    return subprocess.run(
        [sys.executable, str(driver), str(_LAUNCH_PATH), timeout, mode, str(probe), root, *arguments],
        input=payload.encode(),
        capture_output=True,
        check=False,
        timeout=60,
    )


@pytest.mark.skipif(os.name == "nt", reason="Windowsは分岐せず従来どおり子のPythonを起動する")
def test_forked_hook_runs_like_a_started_python(tmp_path: pathlib.Path) -> None:
    """分岐した子で本体を実行しても、子のPythonを起動した時と同じ環境・入出力・終了状態になる。  pyfltr: allow-comment

    2026-12-08、hookは呼び出しごとに起動部分と本体の2つのPythonを起動し、何もしない呼び出しでも約0.17 CPU秒かかっていた。
    """
    started = _run_launch_driver(tmp_path, "spawn", "run", "3")
    forked = _run_launch_driver(tmp_path, "fork", "run", "3")
    assert started.returncode == forked.returncode == 3, (started.stderr, forked.stderr)
    assert started.stderr == forked.stderr == b"probe-stderr\n"
    spawned_state, forked_state = json.loads(started.stdout), json.loads(forked.stdout)
    assert not forked_state.pop("agent_toolkit_loaded")
    spawned_state.pop("agent_toolkit_loaded")
    assert forked_state == spawned_state
    assert forked_state["session_leader"] and forked_state["marker"] == "環境"
    assert json.loads(forked_state["stdin"])["marker"] == "入力"


@pytest.mark.real_host
@pytest.mark.skipif(os.name == "nt", reason="Windowsは分岐せず従来どおり子のPythonを起動する")
def test_forked_hook_is_reclaimed_at_the_hook_timeout(tmp_path: pathlib.Path) -> None:
    """分岐した子も時間上限で回収され、従来と同じ124で終わる。  pyfltr: allow-comment"""
    result = _run_launch_driver(tmp_path, "fork", "sleep", "0", timeout="0.5")
    assert result.returncode == 124
    assert "所有する子孫を回収しました" in result.stderr.decode()
    assert not [
        process for process in psutil.process_iter(["cmdline"]) if str(tmp_path) in " ".join(process.info["cmdline"] or [])
    ]
