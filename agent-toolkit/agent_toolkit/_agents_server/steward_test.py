from __future__ import annotations

import pathlib
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._agents_server import steward
from agent_toolkit._common import agents_db, runtime_environment, storage_locations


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
    with runtime_environment.bind(caller):
        environment = steward._environment()
    assert environment[storage_locations.STORAGE_ROOT_ENV] == "/caller"
    assert not environment.keys() & {agents_db.AGENT_ENV, "ANTHROPIC_API_KEY"}
