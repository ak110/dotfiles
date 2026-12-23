from __future__ import annotations

import json
import os
import pathlib
import subprocess
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._agents_server import steward
from agent_toolkit._common import agents_db, process_tree, runtime_environment, storage_locations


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
        started: list[subprocess.Popen[bytes]] = []
        monkeypatch.setattr(steward, "spawn", lambda *arguments: started.append(spawn(*arguments)))
        steward.ensure()
        (process,) = started
        try:
            while (response := agents_db.message(connection, message_id)["response"]) is None:
                assert process.poll() is None, (agents_db.directory() / "steward.log").read_text(encoding="utf-8")
                time.sleep(0.05)
        finally:
            process_tree.stop_process_tree(process)
    assert json.loads(response) == {"status": "completed", "kill_requested": False}
