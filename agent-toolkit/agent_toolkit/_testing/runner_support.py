"""runnerで動く担当の試験が共有する、常駐とモデルのCLIの代役。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import contextlib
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
    state,
    steward,
)
from agent_toolkit._common import agents_db, runtime_environment
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import FakeBackend, _complete, install_backend
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _service

HAIKU = "claude:haiku/low"


class Engine(FakeBackend):
    """`release`を受けるとturnを終え、受け取った依頼の数を答える。  pyfltr: allow-comment"""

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
        # 別のrunnerが始めた会話にも、実物と同じく別のIDを付ける。  # pyfltr: allow-comment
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


class Place:
    """常駐の代わりに、仕事のある担当のrunnerをスレッドで始める。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.prompts: list[str] = []
        self.start_error: Exception | None = None
        self.missing: set[str] = set()
        """CLIが入っていないengine。  pyfltr: allow-comment"""
        self.waits_for_child = False
        self.takes = True
        self.skips_backoff = True
        """実際の常駐と違い、再試行の時刻を待たずに始める。  pyfltr: allow-comment"""
        self.crashes = False
        """会話を始めた後のrunnerを、例外で止める。  pyfltr: allow-comment"""
        self.threads: list[threading.Thread] = []

    def run(self, agent_id: str, withheld: dict[str, str] | None = None) -> None:
        self.threads.append(threading.Thread(target=runner.run, args=(agent_id, withheld)))
        self.threads[-1].start()

    def ensure(self) -> None:
        if not self.takes or not agents_db.exists():
            return
        with agents_db.connect() as connection:
            waiting = [row["id"] for row in agents_db.runnable(connection, float("inf") if self.skips_backoff else time.time())]
        for agent_id in waiting:
            if not agents_db.held(agents_db.lock_name(agent_id)):
                self.run(agent_id)


@pytest.fixture(name="place")
def _place(monkeypatch: pytest.MonkeyPatch) -> Generator[Place]:
    place = Place()

    def backend(self: runner_manager.RunnerManager, engine: str) -> Any:
        return self._backends.setdefault(engine, Engine(self.sessions, place, engine))  # ty: ignore[no-matching-overload]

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
    monkeypatch.setattr(steward, "ensure", place.ensure)
    monkeypatch.setattr(steward, "ensure_for_open_agents", place.ensure)
    monkeypatch.setattr(steward, "spawn", lambda _module, agent_id, *, withheld, **_options: place.run(agent_id, withheld))
    yield place
    place.release.set()
    for thread in place.threads:
        thread.join()


class Hold:
    """担当のプロセスを、会話を開く直前で止める。  pyfltr: allow-comment"""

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
        """止めている操作へ、担当のプロセスが中断か破棄を伝えたか。  pyfltr: allow-comment"""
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
) -> AsyncGenerator[tuple[Any, FakeBackend]]:
    """対話のセッションが、MCPのツールを呼べる状態を作る。`environment`は呼出元だけに足す変数。  pyfltr: allow-comment"""
    async with _service(tmp_path) as (manager, _writer, backend):
        install_backend(manager, "claude", backend)
        manager_conversation.use(monkeypatch, manager)
        kept = {name: os.environ[name] for name in ("PATH", "HOME", "CLAUDE_CODE_SESSION_ID") if name in os.environ}
        caller = runtime_environment.CallerContext(kept | environment, tmp_path)
        requests = service_start_requests.StartRequests(tmp_path / "start-requests", "runner-test")
        current = direct.Conversation("root-session", manager, requests)
        with runtime_environment.bind(caller), direct_context.CURRENT.set(current):
            yield manager, backend


async def until(condition: Any) -> None:
    while not condition():
        await asyncio.sleep(0.01)


async def ended(agent_id: str) -> None:
    await until(lambda: not agents_db.held(agents_db.lock_name(agent_id)))


async def start_explore(manager: Any, cwd: pathlib.Path, model_type: str = HAIKU) -> Any:
    return await runner_client.start(manager, "explore", _REQUEST, str(cwd), label=None, model_type=model_type)
