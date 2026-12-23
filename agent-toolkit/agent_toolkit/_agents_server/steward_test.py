from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from agent_toolkit._agents_server import steward
from agent_toolkit._common import (
    agents_db,
    background_priority,
    process_tree,
    runtime_environment,
    storage_locations,
    windows_job,
)
from agent_toolkit._testing import late_descendant


@pytest.fixture(name="spawned")
def _spawned(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def spawn(module: str, *arguments: str, plugin_root: pathlib.Path | None = None) -> Any:
        del plugin_root
        calls.append((module, *arguments))
        return SimpleNamespace(poll=lambda: 0, pid=1)

    monkeypatch.setattr(steward, "spawn", spawn)
    return calls


def _create(agent_id: str, *, done: bool = False) -> None:
    with agents_db.connect() as connection:
        start = agents_db.create(
            connection,
            agent_id=agent_id,
            owner_root="root",
            owner_writer="root.json",
            launcher=None,
            parent_id=None,
            cwd="/work",
            caller={},
            plugin_root="/plugin",
            launch={},
            row={"turn_seq": 1},
        )
        if done:
            agents_db.answer(connection, start, {})
            agents_db.finish_turn(connection, agent_id, turn_seq=1, row={"turn_seq": 1}, result=None)


def test_steward_is_started_only_when_needed(spawned: list[tuple[str, ...]]) -> None:
    steward.ensure()
    steward.ensure_for_open_agents()
    assert spawned == [], "担当を使ったことのないホストで常駐を始めた"
    _create("a2-done", done=True)
    steward.ensure_for_open_agents()
    assert spawned == []
    _create("a2-open")
    with agents_db.hold(agents_db.lock_name("a2-open")):
        steward.ensure_for_open_agents()
        assert spawned == [], "動いている担当のために常駐を始めた"
    steward.ensure_for_open_agents()
    assert spawned == [("steward",)]
    with agents_db.hold(steward.LOCK):
        steward.ensure()
        assert steward.serve() == 0, "二重に始めた常駐が残った"
    assert spawned == [("steward",)]


def test_serve_starts_waiting_agents_and_ends_when_idle(
    spawned: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _create("a2-done", done=True)
    _create("a2-running")
    _create("a2-waiting")
    monkeypatch.setattr(steward, "IDLE_EXIT_SECONDS", 0.0)

    def finish(_seconds: float) -> None:
        with agents_db.connect() as connection:
            for agent_id in ("a2-running", "a2-waiting"):
                agents_db.update(connection, agent_id, state="closed")

    monkeypatch.setattr(steward.time, "sleep", finish)
    with agents_db.hold(agents_db.lock_name("a2-running")):
        assert steward.serve() == 0
    assert spawned == [("runner", "a2-waiting")]
    assert not agents_db.held(steward.LOCK)


def test_environment_points_to_the_storage_of_the_caller(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """管理サービスの環境で常駐を始めると、呼出元と別のDBを見て、起動が終わらない。  pyfltr: allow-comment"""
    monkeypatch.setenv(storage_locations.STORAGE_ROOT_ENV, "/service")
    monkeypatch.setenv(agents_db.AGENT_ENV, "a2-parent")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    caller = runtime_environment.CallerContext({storage_locations.STORAGE_ROOT_ENV: "/caller"}, tmp_path)
    monkeypatch.setenv(agents_db.WITHHELD_ENV, "{}")
    with runtime_environment.bind(caller):
        environment = steward._environment()
    assert environment[storage_locations.STORAGE_ROOT_ENV] == "/caller"
    assert not environment.keys() & {agents_db.AGENT_ENV, agents_db.WITHHELD_ENV, "ANTHROPIC_API_KEY"}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="優先度の引き下げはLinuxだけで行う")
def test_agents_and_their_children_yield_cpu_but_the_orchestrator_does_not(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """担当と、担当が起動した子だけが、起動した側より低い優先度になる。  pyfltr: allow-comment"""
    monkeypatch.setattr(steward, "_agent_scopes_work", lambda _environment: False)
    _create("a2-worker")
    _create("a2-orchestrator")
    with agents_db.connect() as connection:
        connection.execute("UPDATE agents SET row=? WHERE id='a2-orchestrator'", ('{"model_type": "orchestrate"}',))
    script = "import os; print(os.getpriority(0, 0))"
    child = f"import subprocess, sys, time; time.sleep(0.5); subprocess.run([sys.executable, '-c', {script!r}])"
    output = tmp_path / "priority"
    start: Any = steward.windows_job.start_independent_process

    def launch(_command: Any, **options: Any) -> windows_job.IndependentProcess:
        with output.open("wb") as stdout:
            return start([sys.executable, "-c", child], **{**options, "stdout": stdout})

    monkeypatch.setattr(steward.windows_job, "start_independent_process", launch)
    own = os.getpriority(os.PRIO_PROCESS, 0)
    observed = {}
    for name, arguments in (("steward", ()), ("runner", ("a2-worker",)), ("orchestrator", ("a2-orchestrator",))):
        process = steward.spawn("steward" if name == "steward" else "runner", *arguments)
        while process.poll() is None:
            time.sleep(0.02)
        observed[name] = int(output.read_bytes())
    lowered = max(own, background_priority.DELEGATE_NICENESS)
    assert observed == {"steward": own, "runner": lowered, "orchestrator": own}


@pytest.mark.parametrize("launcher", ["", steward.loop_cgroup.UNIT, steward.loop_cgroup.AGENT_SLICE])
@pytest.mark.parametrize(("platform", "works"), [("linux", True), ("linux", False), ("darwin", True)])
def test_each_agent_but_the_orchestrator_runs_in_its_own_light_scope(
    monkeypatch: pytest.MonkeyPatch, launcher: str, platform: str, works: bool
) -> None:
    """重みは、起動した側がprocess-loopのサービスか担当の中にいるかによらず、担当ごとに決まる。  pyfltr: allow-comment"""
    _create("a2-worker")
    _create("a2-orchestrator")
    with agents_db.connect() as connection:
        connection.execute("UPDATE agents SET row=? WHERE id='a2-orchestrator'", ('{"model_type": "orchestrate"}',))
    commands: list[list[str]] = []
    lowered: list[int] = []
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(steward.loop_cgroup, "_inside", lambda _pid, unit: unit == launcher)
    monkeypatch.setattr(steward, "_agent_scopes_work", lambda _environment: works)
    monkeypatch.setattr(steward.background_priority, "lower_delegate", lowered.append)
    monkeypatch.setattr(
        steward.windows_job,
        "start_independent_process",
        lambda command, **_options: commands.append(command) or SimpleNamespace(pid=len(commands)),
    )
    steward.spawn("steward")
    steward.spawn("runner", "a2-worker")
    steward.spawn("runner", "a2-orchestrator")
    light, leaves = platform == "linux", bool(launcher)
    assert ["--property=CPUWeight=20" in command for command in commands] == [False, light and works, False]
    assert ["--scope" in command for command in commands] == [leaves, leaves or (light and works), leaves]
    assert lowered == ([2] if light else [])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="scopeはLinuxだけで使う")
def test_process_inside_an_agent_is_told_from_the_service(monkeypatch: pytest.MonkeyPatch) -> None:
    group = "0::/user.slice/user-1.slice/user@1.service/app.slice/{}/run-u1.scope\n"
    for unit, expected in (("app-atkagents.slice", (False, True)), ("atk-process-loop.service", (True, False))):
        monkeypatch.setattr(pathlib.Path, "read_text", lambda _self, unit=unit, **_options: group.format(unit))
        assert (steward.loop_cgroup.in_service(1), steward.loop_cgroup.in_agent_scope(1)) == expected


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="scopeはLinuxだけで使う")
def test_scope_is_not_used_where_the_user_manager_is_missing(tmp_path: pathlib.Path) -> None:
    environment = {"PATH": os.environ["PATH"], "XDG_RUNTIME_DIR": str(tmp_path)}
    assert not steward._agent_scopes_work(environment)
    assert not steward._agent_scopes_work({"PATH": str(tmp_path)})


@pytest.mark.parametrize("denied_twice", [False, True])
def test_job_that_refuses_breakaway_keeps_the_process(monkeypatch: pytest.MonkeyPatch, denied_twice: bool) -> None:
    attempts: list[bool] = []

    def start(_command: list[str], *, breakaway: bool = True, **_options: Any) -> Any:
        attempts.append(breakaway)
        if breakaway or denied_twice:
            raise PermissionError("アクセスが拒否されました")
        return SimpleNamespace(pid=7)

    monkeypatch.setattr(steward, "os", SimpleNamespace(name="nt", getpid=os.getpid, environ=os.environ))
    monkeypatch.setattr(steward.windows_job, "start_independent_process", start)
    log = agents_db.directory() / "runner.log"
    if denied_twice:
        with pytest.raises(PermissionError):
            steward.spawn("runner", "a2-one")
        assert log.read_text(encoding="utf-8") == ""
    else:
        assert steward.spawn("runner", "a2-one").pid == 7
        assert "離脱を許可していない" in log.read_text(encoding="utf-8")
    assert attempts == [True, False]


def test_real_steward_and_runner_answer_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """常駐とrunnerを別プロセスで起動し、エンジンの要らない中断の依頼へ返答させる。  pyfltr: allow-comment"""
    _create("a2-done", done=True)
    with agents_db.connect() as connection:
        connection.execute("UPDATE agents SET row=?", ('{"turn_seq": 1, "status": "completed"}',))
        connection.execute("UPDATE agents SET caller=?", (json.dumps({"environment": {}, "cwd": str(pathlib.Path.cwd())}),))
        message_id = agents_db.post(connection, "a2-done", "interrupt", {})
        assert message_id is not None
        spawn = steward.spawn
        started: list[windows_job.IndependentProcess] = []
        monkeypatch.setattr(steward, "spawn", lambda *arguments: started.append(spawn(*arguments)))
        steward.ensure()
        (process,) = started
        try:
            while (response := agents_db.message(connection, message_id)["response"]) is None:
                assert process.poll() is None, (agents_db.directory() / "steward.log").read_text(encoding="utf-8")
                time.sleep(0.05)
        finally:
            process_tree.stop_tree_by_pid(process.pid)
    assert json.loads(response) == {"status": "completed", "kill_requested": False}


@pytest.mark.windows
@pytest.mark.parametrize("module", ["steward", "runner"])
def test_stopping_the_tree_of_a_launcher_keeps_what_it_spawned(module: str, tmp_path: pathlib.Path) -> None:
    """担当のCLIを子孫ごと止めても、その中から始まった常駐と、直接始めた別の担当は動き続ける。  pyfltr: allow-comment

    CLIが裏に残したコマンドは止まる。
    """
    release, command_release = tmp_path / "started.release", tmp_path / "command.release"
    root = tmp_path / "plugin"
    package = root / "agent_toolkit" / "_agents_server"
    package.mkdir(parents=True)
    for directory in (package.parent, package):
        (directory / "__init__.py").touch()
    (package / f"{module}.py").write_text(late_descendant.held_source(release), encoding="utf-8")
    cli = (
        "import pathlib, subprocess, sys\n"
        "from agent_toolkit._agents_server import steward\n"
        f"command = subprocess.Popen([sys.executable, '-c', {late_descendant.held_source(command_release)!r}])\n"
        f"started = steward.spawn({module!r}, 'a2-one', plugin_root=pathlib.Path({str(root)!r}))\n"
        "print(command.pid, started.pid, flush=True)\n"
        "command.wait()\n"
    )
    with subprocess.Popen([sys.executable, "-c", cli], stdout=subprocess.PIPE) as launcher:
        try:
            assert launcher.stdout is not None
            command, started = (psutil.Process(int(pid)) for pid in launcher.stdout.readline().split())
            while not release.with_suffix(".ready").exists():
                assert started.is_running()
                time.sleep(0.01)
            result = process_tree.stop_tree(psutil.Process(launcher.pid))
            assert command in result.targets and command not in result.residual, "裏に残したコマンドが止まらない"
            assert started not in result.targets and started.is_running()
        finally:
            release.touch()
            command_release.touch()
    assert not process_tree.wait_until_released([started], timeout=30)
    assert (agents_db.directory() / f"{module}.log").exists(), "試験の保存先の外で始めた"
