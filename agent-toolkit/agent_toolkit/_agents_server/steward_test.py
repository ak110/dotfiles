from __future__ import annotations

import contextlib
import datetime
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from agent_toolkit._agents_server import runner_wait, state, steward
from agent_toolkit._common import (
    agents_db,
    background_priority,
    plugin_environment,
    process_tree,
    runtime_environment,
    storage_locations,
    windows_job,
)
from agent_toolkit._testing import late_descendant


@pytest.fixture(name="spawned")
def _spawned(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def spawn(module: str, *arguments: str, plugin_root: pathlib.Path | None = None, **_options: Any) -> Any:
        del plugin_root
        calls.append((module, *arguments))
        return SimpleNamespace(poll=lambda: 0, pid=1)

    monkeypatch.setattr(steward, "spawn", spawn)
    return calls


def _create(agent_id: str, *, done: bool = False, root: pathlib.Path = pathlib.Path("/plugin")) -> None:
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
            plugin_root=str(root),
            launch={},
            row={"turn_seq": 1},
        )
        if done:
            agents_db.answer(connection, start, {})
            agents_db.finish_turn(connection, agent_id, turn_seq=1, row={"turn_seq": 1}, result=None)


def test_steward_is_started_only_when_needed(spawned: list[tuple[str, ...]]) -> None:
    steward.ensure()
    assert spawned == [], "担当を使ったことのないホストで常駐を始めた"
    _create("a2-done", done=True)
    with agents_db.connect() as connection:
        steward.ensure_for_open_agents(connection)
        assert spawned == []
        _create("a2-open")
        with agents_db.hold(agents_db.lock_name("a2-open")):
            steward.ensure_for_open_agents(connection)
            assert spawned == [], "動いている担当のために常駐を始めた"
        steward.ensure_for_open_agents(connection)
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


@pytest.mark.skipif(os.name == "nt", reason="開いたDBの削除はWindowsではできない")
@pytest.mark.parametrize("recreate", [False, True])
def test_serve_stops_when_its_database_disappears(
    spawned: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch, recreate: bool
) -> None:
    _create("a2-open")
    path = agents_db.database_path()

    def remove(_seconds: float) -> None:
        assert spawned == [("runner", "a2-open")]
        path.unlink()
        if recreate:
            path.touch()

    monkeypatch.setattr(steward, "RESCAN_SECONDS", 0.0)
    monkeypatch.setattr(steward.time, "sleep", remove)
    assert steward.serve() == 0
    assert spawned == [("runner", "a2-open")]
    assert path.exists() == recreate


@pytest.mark.parametrize("recreate", [False, True])
@pytest.mark.skipif(os.name == "nt", reason="開いたDBの削除はWindowsではできない")
def test_serve_stops_between_runner_launches(monkeypatch: pytest.MonkeyPatch, recreate: bool) -> None:
    for agent_id in ("a2-one", "a2-two", "a2-three"):
        _create(agent_id)
    started: list[str] = []

    def spawn(module: str, agent_id: str, **_options: Any) -> Any:
        assert module == "runner"
        started.append(agent_id)
        assert len(started) <= 4
        if len(started) == 4:
            path = agents_db.database_path()
            path.unlink()
            if recreate:
                path.touch()
        return SimpleNamespace(poll=lambda: 0, pid=1)

    monkeypatch.setattr(steward, "spawn", spawn)
    monkeypatch.setattr(steward, "RESCAN_SECONDS", 0.0)
    monkeypatch.setattr(steward.time, "sleep", lambda _: None)
    assert steward.serve() == 0
    assert sorted(started[:3]) == ["a2-one", "a2-three", "a2-two"]
    assert len(started) == 4


def test_serve_does_not_recreate_a_database_deleted_before_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    _create("a2-one")
    path = agents_db.database_path()
    connect = agents_db.connect

    def remove_then_connect(**options: Any) -> Any:
        path.unlink()
        return connect(**options)

    monkeypatch.setattr(agents_db, "connect", remove_then_connect)
    monkeypatch.setattr(steward, "IDLE_EXIT_SECONDS", 0.0)
    assert steward.serve() == 0
    assert not path.exists()


def test_serve_retries_only_failed_runner_after_delay(monkeypatch, caplog) -> None:
    _create("a2-broken")
    _create("a2-ready")
    now = 0.0
    attempts = []

    def spawn(module, agent_id, *, plugin_root):
        attempts.append((agent_id, now))
        if agent_id == "a2-broken" and len(attempts) == 1:
            raise FileNotFoundError("missing plugin")
        with agents_db.connect() as connection:
            agents_db.update(connection, agent_id, state="closed")
        return SimpleNamespace(poll=lambda: 0, pid=1)

    def advance(_seconds):
        nonlocal now
        now += steward.RESCAN_SECONDS
        assert now <= steward.RESPAWN_SECONDS + steward.IDLE_EXIT_SECONDS

    monkeypatch.setattr(steward, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance, time=time.time))
    monkeypatch.setattr(steward, "spawn", spawn)
    steward._LOG.addHandler(caplog.handler)
    try:
        assert steward.serve() == 0
    finally:
        steward._LOG.removeHandler(caplog.handler)
    assert attempts == [("a2-broken", 0), ("a2-ready", 0), ("a2-broken", steward.RESPAWN_SECONDS)]
    assert any("a2-broken" in message and "missing plugin" in message for message in caplog.messages)


def _release(root: pathlib.Path, version: str) -> pathlib.Path:
    (root / "agent_toolkit").mkdir(parents=True)
    (root / ".claude-plugin").mkdir()
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    return root


@pytest.fixture(name="own_release")
def _own_release(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    root = _release(tmp_path / "3.0.0.10", "3.0.0.10")
    monkeypatch.setattr(steward, "_OWN_ROOT", root)
    monkeypatch.setattr(plugin_environment, "prepared_python", lambda *_args: pathlib.Path(sys.executable))
    return root


@pytest.mark.parametrize("replacement_starts", [True, False])
def test_new_release_replaces_the_steward_while_an_agent_keeps_running(
    own_release: pathlib.Path, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, replacement_starts: bool
) -> None:
    newer = _release(tmp_path / "3.0.0.11", "3.0.0.11")
    _create("a2-running", root=own_release)
    published = threading.Event()
    spawned: list[tuple[str, pathlib.Path]] = []
    replacements: list[threading.Thread] = []

    def sleep(_seconds: float) -> None:
        if not published.is_set():
            assert spawned == []
            _create("a2-next", root=newer)
            published.set()
        real_sleep(0.001)

    def spawn(module: str, *arguments: str, plugin_root: pathlib.Path | None = None, **_options: Any) -> Any:
        spawned.append((module, steward._OWN_ROOT))
        if module == "runner":
            with agents_db.connect() as connection:
                for agent_id in ("a2-running", *arguments):
                    agents_db.update(connection, agent_id, state="closed")
            return SimpleNamespace(poll=lambda: 0, pid=1)
        assert plugin_root == newer
        assert agents_db.held(steward.LOCK), "後任が待つ前にロックを放した"
        if replacement_starts:
            monkeypatch.setattr(steward, "_OWN_ROOT", newer)
            replacements.append(threading.Thread(target=steward.serve, kwargs={"successor": True}, daemon=True))
            replacements[0].start()
        return SimpleNamespace(poll=lambda: None if replacement_starts else 1, pid=2)

    real_sleep = time.sleep
    monkeypatch.setattr(steward.time, "sleep", sleep)
    monkeypatch.setattr(steward, "spawn", spawn)
    monkeypatch.setattr(steward, "IDLE_EXIT_SECONDS", 0.2)
    with agents_db.hold(agents_db.lock_name("a2-running")):
        assert steward.serve() == 0
        for thread in replacements:
            thread.join()
            assert not thread.is_alive()
    assert spawned == [("steward", own_release), ("runner", newer if replacement_starts else own_release)]


@pytest.mark.parametrize(
    ("directory", "version", "prepared", "replaces"),
    [
        ("3.0.0.11", "3.0.0.11", True, True),
        ("3.0.0.11", "3.0.0.11", False, False),
        ("agents-server-plugin-root-shared-x/agent-toolkit", "3.0.0.11", True, True),
        ("agent-toolkit", "3.0.1", True, False),
        ("3.0.0.9", "3.0.0.9", True, False),
        ("unknown", "unknown", True, False),
    ],
    ids=["newer", "not-prepared", "loop-release", "checkout", "older", "unreadable"],
)
def test_only_a_newer_ready_release_replaces_the_steward(
    own_release: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    directory: str,
    version: str,
    prepared: bool,
    replaces: bool,
) -> None:
    if not prepared:
        monkeypatch.setattr(plugin_environment, "prepared_python", lambda *_args: None)
    other = _release(tmp_path / "other" / directory, version)
    roots = [str(own_release), str(other), str(tmp_path / "removed" / "3.0.0.12")]
    assert steward._newer_release(roots) == (other if replaces else None)


def test_successor_releases_its_place_if_the_previous_steward_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0

    def advance(_seconds: float) -> None:
        nonlocal now
        assert agents_db.held(steward.SUCCESSOR_LOCK)
        now += 10
        assert now <= 120, "旧管理役の終了を待ち続けた"

    monkeypatch.setattr(steward, "time", SimpleNamespace(monotonic=lambda: now, sleep=advance))
    with agents_db.hold(steward.LOCK):
        assert steward.serve(successor=True) == 1
        assert now > 0 and not agents_db.held(steward.SUCCESSOR_LOCK)


def test_successor_retries_when_another_start_takes_the_lock(
    spawned: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _create("a2-open")
    monkeypatch.setattr(steward, "IDLE_EXIT_SECONDS", 0.0)
    hold = agents_db.hold
    raced = False

    @contextlib.contextmanager
    def compete(name: str):
        nonlocal raced
        if name == steward.LOCK and not raced:
            raced = True
            with hold(name) as other, hold(name) as handle:
                assert other is not None and handle is None
                yield handle
        else:
            with hold(name) as handle:
                yield handle

    def normal_start(_seconds: float) -> None:
        assert agents_db.held(steward.SUCCESSOR_LOCK)
        assert steward.serve() == 0 and not spawned

    monkeypatch.setattr(agents_db, "hold", compete)
    monkeypatch.setattr(steward, "time", SimpleNamespace(monotonic=time.monotonic, sleep=normal_start, time=time.time))
    assert steward.serve(successor=True) == 0
    assert raced and spawned == [("runner", "a2-open")]
    assert not agents_db.held(steward.SUCCESSOR_LOCK)


def test_successor_waits_and_only_one_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(steward, "IDLE_EXIT_SECONDS", 0.0)
    _create("a2-done", done=True)
    with agents_db.hold(steward.SUCCESSOR_LOCK):
        assert steward.serve(successor=True) == 0, "後任が2つ待った"
    with agents_db.hold(steward.LOCK):
        waiting = threading.Thread(target=steward.serve, kwargs={"successor": True}, daemon=True)
        waiting.start()
        while not agents_db.held(steward.SUCCESSOR_LOCK):
            time.sleep(0.01)
        assert waiting.is_alive()
    waiting.join()
    assert not waiting.is_alive()
    assert not agents_db.held(steward.SUCCESSOR_LOCK)


@pytest.mark.real_host
@pytest.mark.parametrize("through_pythonpath", [False, True], ids=["arguments", "pythonpath"])
@pytest.mark.parametrize("same_release", [False, True])
def test_update_replaces_a_steward_that_never_ends_by_itself(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, same_release: bool, through_pythonpath: bool
) -> None:
    newer = _release(tmp_path / "3.0.0.11", "3.0.0.11")
    assert not steward.replace_older(newer, environment={}), "常駐のいないホストで始めた"
    _create("a2-open")
    script = (
        "import subprocess, sys, time\n"
        "from agent_toolkit._common import agents_db\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"with agents_db.hold({steward.LOCK!r}): print(child.pid, flush=True); time.sleep(60)\n"
    )
    root = str(newer if same_release else _release(tmp_path / "3.0.0.10", "3.0.0.10"))
    environment = {**os.environ, **({"PYTHONPATH": root} if through_pythonpath else {})}
    path = f"import sys; sys.path.insert(0, {str(pathlib.Path(steward.__file__).parents[2])!r})\n"
    command = [sys.executable, "-c", path + script, *([] if through_pythonpath else [root]), steward.__name__]
    with subprocess.Popen(command, cwd=agents_db.directory(), env=environment, stdout=subprocess.PIPE) as old:
        try:
            assert old.stdout is not None
            child = int(old.stdout.readline())

            def start_successor(started: pathlib.Path, environment: dict[str, str]) -> bool:
                assert started == newer and environment["LANG"] == "C"
                assert old.poll() is None, "後任が待つ前に止めた"
                return True

            monkeypatch.setattr(steward, "_start_successor", start_successor)
            assert steward.replace_older(newer, environment={"LANG": "C"}) is not same_release
            if same_release:
                assert old.poll() is None
            else:
                old.wait()
            assert psutil.pid_exists(child)
        finally:
            with contextlib.suppress(psutil.NoSuchProcess):
                psutil.Process(child).kill()
            old.kill()


def test_each_release_runs_on_its_own_dependencies(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    other = _release(tmp_path / "other", "3.0.0.11")
    commands: list[list[str]] = []
    monkeypatch.setattr(
        steward.windows_job,
        "start_independent_process",
        lambda command, **_options: commands.append(command) or SimpleNamespace(pid=1),
    )
    monkeypatch.setattr(steward.loop_cgroup, "_inside", lambda _pid, _unit: False)
    monkeypatch.setattr(plugin_environment, "prepared_python", lambda *_args: tmp_path / "python")
    steward.spawn("steward")
    steward.spawn("steward", plugin_root=other)
    assert [command[0] for command in commands] == [sys.executable, str(tmp_path / "python")]


def test_environment_points_to_the_storage_of_the_caller(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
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
    monkeypatch.setattr(steward, "_agent_scopes_work", lambda _environment: False)
    _create("a2-worker")
    _create("a2-orchestrator")
    with agents_db.connect() as connection:
        connection.execute("UPDATE agents SET row=? WHERE id='a2-orchestrator'", ('{"model_type": "orchestrate"}',))
    script = "import os; print(os.getpriority(0, 0))"
    release = tmp_path / "priority.release"
    child = (
        late_descendant.held_source(release) + f"\nimport subprocess, sys; subprocess.run([sys.executable, '-c', {script!r}])"
    )
    output = tmp_path / "priority"
    start: Any = steward.windows_job.start_independent_process

    def launch(_command: Any, **options: Any) -> windows_job.IndependentProcess:
        with output.open("wb") as stdout:
            return start([sys.executable, "-c", child], **{**options, "stdout": stdout})

    monkeypatch.setattr(steward.windows_job, "start_independent_process", launch)
    own = os.getpriority(os.PRIO_PROCESS, 0)
    observed = {}
    for name, arguments in (("steward", ()), ("runner", ("a2-worker",)), ("orchestrator", ("a2-orchestrator",))):
        release.unlink(missing_ok=True)
        process = steward.spawn("steward" if name == "steward" else "runner", *arguments)
        release.touch()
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
    light = platform == "linux"
    leaves = launcher == steward.loop_cgroup.UNIT or launcher == steward.loop_cgroup.AGENT_SLICE and works
    assert ["--property=CPUWeight=20" in command for command in commands] == [False, light and works, False]
    assert ["--scope" in command for command in commands] == [leaves, leaves or (light and works), leaves]
    assert lowered == ([2] if light else [])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="スコープはLinuxだけで使う")
def test_process_inside_an_agent_is_told_from_the_service(monkeypatch: pytest.MonkeyPatch) -> None:
    group = "0::/user.slice/user-1.slice/user@1.service/app.slice/{}/run-u1.scope\n"
    for unit, expected in (("app-atkagents.slice", (False, True)), ("atk-process-loop.service", (True, False))):
        monkeypatch.setattr(pathlib.Path, "read_text", lambda _self, unit=unit, **_options: group.format(unit))
        assert (steward.loop_cgroup.in_service(1), steward.loop_cgroup.in_agent_scope(1)) == expected


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="スコープはLinuxだけで使う")
def test_scope_is_not_used_where_the_user_manager_is_missing(tmp_path: pathlib.Path) -> None:
    environment = {"PATH": os.environ["PATH"], "XDG_RUNTIME_DIR": str(tmp_path)}
    assert not steward._agent_scopes_work(environment)
    assert not steward._agent_scopes_work({"PATH": str(tmp_path)})


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="スコープはLinuxだけで使う")
def test_scope_is_probed_again_after_a_failure_but_not_after_a_success(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    results: list[BaseException | None] = [subprocess.TimeoutExpired("systemd-run", 10), None]

    def run(*_args: Any, **_options: Any) -> None:
        if (error := results.pop(0)) is not None:
            raise error

    monkeypatch.setattr(steward.process_tree, "run_with_timeout", run)
    environment = {"PATH": str(tmp_path)}
    assert [steward._agent_scopes_work(environment) for _ in range(3)] == [False, True, True]
    assert not results


def test_real_steward_and_runner_answer_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    _create("a2-done", done=True)
    with agents_db.connect() as connection:
        connection.execute("UPDATE agents SET row=?", ('{"turn_seq": 1, "status": "completed"}',))
        connection.execute("UPDATE agents SET caller=?", (json.dumps({"environment": {}, "cwd": str(pathlib.Path.cwd())}),))
        message_id = agents_db.post(connection, "a2-done", "interrupt", {})
        assert message_id is not None
        spawn = steward.spawn
        started: list[windows_job.IndependentProcess] = []
        monkeypatch.setattr(steward, "spawn", lambda *arguments, **options: started.append(spawn(*arguments, **options)))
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


def test_scope_probe_is_shared_across_spawns(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(steward, "_yields_cpu", lambda _: True)
    monkeypatch.setattr(steward.process_tree, "run_with_timeout", lambda *a, **kw: calls.append(kw["env"]))
    monkeypatch.setattr(steward.background_priority, "lower_delegate", lambda _: None)
    monkeypatch.setattr(steward.windows_job, "start_independent_process", lambda *a, **kw: SimpleNamespace(pid=1))
    for address in ("first", "first", "second"):
        steward.spawn(
            "runner", "a2-worker", environment={"XDG_RUNTIME_DIR": str(tmp_path), "DBUS_SESSION_BUS_ADDRESS": address}
        )
    assert [env["DBUS_SESSION_BUS_ADDRESS"] for env in calls] == ["first", "second"]


def test_scope_failure_prompts_a_new_probe(monkeypatch, tmp_path):
    commands = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(steward, "_yields_cpu", lambda _: True)
    monkeypatch.setattr(steward.loop_cgroup, "in_agent_scope", lambda _: False)
    monkeypatch.setattr(steward.loop_cgroup, "in_service", lambda _: False)
    monkeypatch.setattr(steward.background_priority, "lower_delegate", lambda _: None)
    monkeypatch.setattr(steward, "_environment", lambda: {"XDG_RUNTIME_DIR": str(tmp_path)})

    def probe(*args, **kwargs):
        if commands:
            raise OSError

    def launch(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(pid=1, poll=lambda: 1)

    monkeypatch.setattr(steward.process_tree, "run_with_timeout", probe)
    monkeypatch.setattr(steward.windows_job, "start_independent_process", launch)
    spawned = {}
    for _ in range(2):
        steward._start("a2-worker", tmp_path, spawned)
    assert ["--scope" in command for command in commands] == [True, False]


def test_wait_tells_a_long_api_retry_once_per_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(steward, "ensure_for_open_agents", lambda _connection: None)
    _create("a2-worker")

    def told(seconds: float) -> list[str]:
        first_at = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=seconds)).isoformat()
        error = {"type": "responseStreamDisconnected", "http_status": None, "first_at": first_at}
        with agents_db.connect() as connection:
            row = {"session_id": "a2-worker", "turn_seq": 1, "status": "running", "engine": "codex", "api_error": error}
            agents_db.update(connection, "a2-worker", state="active", row=row)
        rows: list[Any] = []
        for _ in range(2):
            runner_wait.collect(["a2-worker"], lambda *args: {}, rows.extend)
        return [row["next_action"] for _keys, row in rows]

    assert not told(state.API_RETRY_NOTICE_SECONDS - 60)
    for seconds in (60, 5):
        [action] = told(state.API_RETRY_NOTICE_SECONDS + seconds)
        assert "kill" in action and "--handoff-from" in action


@pytest.mark.parametrize("running", [True, False])
def test_collect_uses_one_snapshot(monkeypatch, spawned, running):
    ids = ["a2-first", "a2-second"]
    for agent_id in ids:
        _create(agent_id)
    connect = agents_db.connect
    opened = []
    pending = agents_db.pending_reports
    result = {"status": "completed", "turn_seq": 1, "finalized_at": agents_db.now()}

    def reports(connection, targets):
        assert connection.in_transaction
        if targets == ids[:1]:
            with connect() as writer:
                agents_db.finish_turn(writer, ids[1], turn_seq=1, row={"turn_seq": 1}, result=result)
        return pending(connection, targets)

    monkeypatch.setattr(agents_db, "connect", lambda *args: opened.append(args) or connect(*args))
    monkeypatch.setattr(agents_db, "pending_reports", reports)
    with agents_db.hold(steward.LOCK) if running else contextlib.nullcontext():
        assert runner_wait.collect(ids, lambda *args: {}, lambda _: None) == 0
    assert spawned == ([] if running else [("steward",)])
    assert len(opened) == 1
    with connect() as connection:
        assert pending(connection, ids[1:])
        agents_db.finish_turn(connection, ids[0], turn_seq=1, row={"turn_seq": 1}, result=result)
    opened.clear()
    monkeypatch.setattr(agents_db, "pending_reports", pending)
    with agents_db.hold(steward.LOCK) if running else contextlib.nullcontext():
        assert runner_wait.collect(ids, lambda agent_id, *_: {"id": agent_id}, lambda _: None) == 2
    assert len(opened) == 1
    with connect() as connection:
        assert not pending(connection, ids)


def test_normal_start_leaves_the_last_lock_attempt_to_the_successor() -> None:
    with agents_db.hold(steward.SUCCESSOR_LOCK), steward._claim(successor=False) as claimed:
        assert not claimed
        with agents_db.hold(steward.LOCK) as last_attempt:
            assert last_attempt is not None
