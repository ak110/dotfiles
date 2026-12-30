from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import threading
import time
from collections.abc import AsyncGenerator, Generator
from typing import Any, override
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import (
    cli_turn,
    direct,
    direct_context,
    opening_guard,
    runner,
    runner_client,
    runner_manager,
    service_start_requests,
    shared_roots,
    state,
    steward,
)
from agent_toolkit._agents_server.caller_conversation import CallerConversation
from agent_toolkit._atk import usage_control
from agent_toolkit._common import agents_db, runtime_environment
from agent_toolkit._testing.agents_server_support import FakeBackend, _complete
from agent_toolkit._testing.delegation_flow_support import _REQUEST

HAIKU = "claude:haiku/low"


class Engine(FakeBackend):
    def __init__(self, sessions: dict[str, state.SessionState], place: Place, engine: str = "claude") -> None:
        super().__init__(sessions, engine)
        self.place = place

    def _run(self, session: state.SessionState) -> None:
        async def work() -> None:
            while not self.place.release.is_set():
                await asyncio.sleep(0.01)
            if session.status == "running":
                session.observe_model_output()
                waiting = self.place.waits_for_child and len(self.place.prompts) == 1
                reply = "待機中: a2-child" if waiting else f"状態: completed\n結果: 依頼{len(self.place.prompts)}件"
                _complete(session, message=reply)
                cli_turn.hold_for_children(session)

        self.pending.append(asyncio.create_task(work()))

    @override
    async def start(self, prompt: str, *args: Any, **kwargs: Any) -> state.SessionState:
        if self.place.start_error is not None:
            raise self.place.start_error
        if self.engine in self.place.missing:
            raise cli_turn.CliTurnManager._not_created(f"{self.engine}がない")
        self.place.prompts.append(prompt)
        session = await super().start(prompt, *args, **kwargs)
        del self.sessions[session.session_id]
        session.session_id = f"{self.engine}-session-{len(self.place.prompts)}"
        self.sessions[session.session_id] = session
        self._run(session)
        return session

    @override
    async def resume(self, session_id: str, prompt: state.ResumePrompt, *args: Any, **kwargs: Any) -> state.SessionState:
        async def deliver(value: str) -> None:
            self.place.prompts.append(value)

        await prompt.deliver(deliver)
        session = await super().resume(session_id, Mock(deliver=AsyncMock()), *args, **kwargs)
        self._run(session)
        return session

    @override
    async def send_message(self, session: state.SessionState, prompt: str) -> dict[str, Any]:
        self.place.prompts.append(prompt)
        session.clear_hold()
        response = await super().send_message(session, prompt)
        self._run(session)
        return response

    @override
    async def interrupt(self, session: state.SessionState) -> None:
        await super().interrupt(session)
        session.status = "interrupted"
        session.record_turn_completed()
        session.touch()


def _running(agent_id: str) -> bool:
    return any(thread.name == agent_id for thread in threading.enumerate()) or agents_db.held(agents_db.lock_name(agent_id))


class Place:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.prompts: list[str] = []
        self.start_error: Exception | None = None
        self.missing: set[str] = set()
        self.waits_for_child = False
        self.takes = True
        self.skips_backoff = True
        self.crashes = False
        self.threads: list[threading.Thread] = []
        self._launch = threading.Lock()

    def run(self, agent_id: str, withheld: dict[str, str] | None = None) -> None:
        with self._launch:
            if withheld is None and _running(agent_id):
                return
            thread = threading.Thread(name=agent_id, target=runner.run, args=(agent_id, withheld))
            self.threads.append(thread)
            thread.start()

    def ensure(self) -> None:
        if not self.takes or not agents_db.exists():
            return
        with agents_db.connect() as connection:
            waiting = [row["id"] for row in agents_db.runnable(connection, float("inf") if self.skips_backoff else time.time())]
        for agent_id in waiting:
            self.run(agent_id)


@pytest.fixture(name="place")
def _place(monkeypatch: pytest.MonkeyPatch, agents_server_isolation: None) -> Generator[Place]:
    del agents_server_isolation
    place = Place()

    def backend(self: runner_manager.RunnerManager, engine: str) -> Any:
        return self._backends.setdefault(engine, Engine(self.sessions, place, engine))  # ty: ignore[no-matching-overload]

    retry_pending = runner._retry_pending
    monkeypatch.setattr(runner, "_retry_pending", lambda agent: not place.skips_backoff and retry_pending(agent))
    step = runner.Runner._step

    async def advance(self: runner.Runner) -> bool:
        if place.crashes and self.conv_id is not None:
            raise RuntimeError("プロセスの停止")
        return await step(self)

    monkeypatch.setattr(runner.Runner, "_step", advance)
    monkeypatch.setattr(runner_manager.RunnerManager, "_backend", backend)
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(runner_client, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(runner_client, "STEWARD_CHECK_SECONDS", 0.05)
    monkeypatch.setattr(usage_control, "review_due", lambda: False)
    monkeypatch.setattr(steward, "ensure", place.ensure)
    monkeypatch.setattr(steward, "ensure_for_open_agents", lambda _connection: place.ensure())
    monkeypatch.setattr(steward, "spawn", lambda _module, agent_id, *, withheld, **_options: place.run(agent_id, withheld))
    yield place
    place.release.set()
    for thread in place.threads:
        thread.join()


class Hold:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered = threading.Event()
        self.opened = threading.Event()
        self.opened.set()
        self.stop: asyncio.Event | None = None
        for name in ("start", "start_handoff", "send_message"):
            monkeypatch.setattr(runner_manager.RunnerManager, name, self._held(getattr(runner_manager.RunnerManager, name)))

    def close(self) -> None:
        self.entered.clear()
        self.opened.clear()

    def stopped(self) -> bool:
        return self.stop is not None and self.stop.is_set()

    def _held(self, operation: Any) -> Any:
        async def held(*args: Any, **options: Any) -> Any:
            self.stop = opening_guard.STOPPED.get()
            self.entered.set()
            while not self.opened.is_set():
                await asyncio.sleep(0.01)
            return await operation(*args, **options)

        return held


@pytest.fixture(name="hold")
def _hold(monkeypatch: pytest.MonkeyPatch, place: Place) -> Generator[Hold]:
    del place
    hold = Hold(monkeypatch)
    yield hold
    hold.opened.set()


@contextlib.asynccontextmanager
async def conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, **environment: str
) -> AsyncGenerator[CallerConversation]:
    asker = CallerConversation(shared_roots.StatusFileIdentity("root-session", "root.json", None), environment)
    monkeypatch.setattr(direct_context, "caller", lambda: asker)
    kept = {name: os.environ[name] for name in ("PATH", "HOME", "CLAUDE_CODE_SESSION_ID") if name in os.environ}
    caller = runtime_environment.CallerContext(kept | environment, tmp_path)
    requests = service_start_requests.StartRequests(tmp_path / "start-requests", "runner-test")
    current = direct.Conversation("root-session", asker, requests)
    with runtime_environment.bind(caller), direct_context.CURRENT.set(current):
        yield asker


async def until(condition: Any) -> None:
    while not condition():
        await asyncio.sleep(0.01)


async def ended(agent_id: str) -> None:
    await until(lambda: not _running(agent_id))


async def start_explore(asker: CallerConversation, cwd: pathlib.Path, model_type: str = HAIKU) -> Any:
    return await runner_client.start(asker, "explore", _REQUEST, str(cwd), label=None, model_type=model_type)


def add_failed_start(agent_id: str, parent_id: str | None, *, label: str, owner_root: str = "root-session") -> None:
    """応答を待たずに受け付けた起動が失敗し、通知が未読のまま閉じた担当。 pyfltr: allow-comment(判断の理由)"""
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id=agent_id,
            owner_root=owner_root,
            owner_writer="root.json",
            launcher=owner_root,
            parent_id=parent_id,
            cwd="/",
            caller={},
            plugin_root="/",
            launch={"reply_awaited": False},
            row={"turn_seq": 1, "status": "starting", "label": label, "prompt": "", "engine": "claude"},
            steward_delay=float("inf"),
        )
        assert agents_db.withdraw(connection, agent_id, {"message": "起動を拒否した"})


def add_child(
    agent_id: str,
    parent_id: str | None,
    *,
    status: str,
    label: str,
    received: bool = False,
    launcher: str = "root-session",
) -> None:
    row = {"turn_seq": 1, "status": status, "label": label, "finalized_at": "t", "prompt": "", "engine": "claude"}
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id=agent_id,
            owner_root="root-session",
            owner_writer="root.json",
            launcher=launcher,
            parent_id=parent_id,
            cwd="/",
            caller={},
            plugin_root="/",
            launch={},
            row=row,
            steward_delay=float("inf"),
        )
    if status == "running":
        return
    end_child(agent_id, "結果")
    if received:
        with agents_db.connect() as connection:
            reports = agents_db.pending_reports(connection, [agent_id])
            agents_db.consume(connection, [report["id"] for report in reports])


def end_child(agent_id: str, message: str | None, *, ended_at: str | None = None) -> None:
    """`message`が`None`なら、ほかの会話が中断した時と同じく、結果を残さずに終わる。 pyfltr: allow-comment(判断の理由)"""
    with agents_db.connect() as connection:
        agent = agents_db.agent(connection, agent_id)
        assert agent is not None
        row = json.loads(agent["row"])
        if row["status"] == "running":
            row["status"] = "completed" if message is not None else "interrupted"
        agents_db.answer(connection, agents_db.opening_request(connection, agent_id) or 0, {"session_id": agent_id})
        if message is None:
            stop = agents_db.post(connection, agent_id, "interrupt", {})
            assert stop is not None
            agents_db.answer(connection, stop, {"status": "interrupted"})
        result = None if message is None else {**row, "agent_message": message}
        agents_db.finish_turn(connection, agent_id, turn_seq=1, row=row, result=result)
        if ended_at is not None:
            connection.execute("UPDATE messages SET created_at=? WHERE agent_id=? AND kind='result'", (ended_at, agent_id))
