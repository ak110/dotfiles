from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import io
import json
import pathlib
import subprocess
import time
from collections.abc import AsyncGenerator, Coroutine, Iterable, Iterator, Mapping, Sequence
from typing import Any, TypeVar

import pytest

from agent_toolkit._agents_server import (
    agent_operations,
    agents_wait,
    commands,
    service_start_requests,
    shared_layout,
    shared_roots,
    wait_journal,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.operation_results import OperationRequest
from agent_toolkit._atk import usage_refresh
from agent_toolkit._atk.loop import children, runner, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._common import agents_db, state_paths, stop_reasons
from agent_toolkit._testing import legacy_status_files, manager_conversation
from agent_toolkit._testing.agents_server_support import install_backend
from agent_toolkit._testing.status_file_checkpoints import StartedBackend

_T = TypeVar("_T")
BOTH_ENGINES = "claude:test/medium,codex:gpt-6-sol/medium"


class Server:
    def __init__(
        self,
        manager: server_manager.AgentsServerManager,
        writer: legacy_status_files.StatusFile,
        loop: asyncio.AbstractEventLoop,
        tmp_path: pathlib.Path,
    ) -> None:
        self.manager = manager
        self.writer = writer
        self.loop = loop
        self.state_root = tmp_path / "state"
        self.requests = service_start_requests.StartRequests(tmp_path / "service", "process")
        self.conversations: dict[str, str] = {}
        self.on_show: list[str] = []
        self.after_show: list[str] = []

    def run(self, coroutine: Coroutine[Any, Any, _T]) -> _T:
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout=30)

    async def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        async def start(params: OperationRequest) -> Any:
            return await agent_operations.perform(params.name, params.arguments)

        result = await self.requests.call("owner", OperationRequest(name=name, arguments=arguments), start)
        await asyncio.gather(*self.requests.tasks)
        assert result.value is not None
        return result.value

    async def _flush(self) -> None:
        self.writer.flush()

    @property
    def root(self) -> str:
        return self.writer.identity.root_session_id

    def _result_path(self, session_id: str) -> pathlib.Path:
        return shared_layout.results_directory(self.root, self.state_root) / f"{session_id}.json"

    def collect(self, session_id: str) -> None:
        assert self._result_path(session_id).exists(), "回収する結果がある"
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = agents_wait.wait_for_result(
                environment={}, state_root=self.state_root, root_session_id=self.root, deadline=time.monotonic() + 10
            )
        assert code == agents_wait.WaitExit.COLLECTED, buffer.getvalue()
        assert not self._result_path(session_id).exists(), "結果は回収された"

    def journal(self) -> list[wait_journal.Entry]:
        return wait_journal.entries(wait_journal.journal_path(self.root, self.state_root))

    def fail(self, session_id: str, error: dict[str, Any]) -> None:
        async def apply() -> None:
            session = self.manager.sessions[session_id]
            session.status = "failed"
            session.error = error
            session.record_turn_completed()
            session.touch()
            await self._flush()

        self.run(apply())

    def show(self, session_id: str) -> dict[str, Any]:
        real = session_id
        for pending in list(self.on_show):
            self.on_show.remove(pending)
            self.collect(pending)
        self.run(self._flush())
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = commands.dispatch(argparse.Namespace(agents_subcommand="show", session_id=real), environment={})
        assert code == 0, buffer.getvalue()
        value = json.loads(buffer.getvalue())
        for pending in list(self.after_show):
            self.after_show.remove(pending)
            self.collect(pending)
        return value

    def _save_agent(self, request_id: str, session_id: str) -> None:
        agent_id = agents_db.submitted_agent_id(request_id)
        self.conversations[agent_id] = session_id
        with agents_db.connect() as connection:
            message_id = agents_db.create(
                connection,
                agent_id=agent_id,
                owner_root="owner",
                owner_writer="root.json",
                launcher="owner",
                parent_id=None,
                cwd="/",
                caller={},
                plugin_root="/",
                launch={},
                row={"turn_seq": 1},
            )
            agents_db.answer(connection, message_id, {"session_id": agent_id})

    def atk(
        self, args: Sequence[str], *, session_id: str | None, timeout: float, variables: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        del session_id, timeout, variables
        command = list(args)
        if command[:2] == ["agents", "show"]:
            value = self.show(command[2])
        elif command[1] in ("kill", "stop"):
            self.run(self.writer.release(json.loads(command[3])["session_id"]))
            value = {}
        elif command[:2] == ["agents", "start-submit"]:
            request = json.loads(pathlib.Path(command[3]).read_text(encoding="utf-8"))
            self.run(self._call("start_submit", request))
            value = self.run(self._call("start_status", {"request_id": request["request_id"]}))
            if value["request_status"] == "started":
                self._save_agent(request["request_id"], value["session_id"])
        else:
            raise AssertionError(command)
        return subprocess.CompletedProcess(command, 0, json.dumps(value, ensure_ascii=False), "")


class ServedOps(FakeOps):
    def __init__(self, tmp_path: pathlib.Path, server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path)
        self.server = server
        self.real = runner.AgentsOperations(tmp_path / "supervisor")
        monkeypatch.setattr(children, "atk", server.atk)
        self.server_start = self._serve
        self.served: dict[str, str] = {}

    def start(
        self, key: str, arguments: supervisor_records.LaunchArguments, replaces: str | None = None
    ) -> supervisor_records.Launch:
        self.writers |= {replaces} if replaces else set()
        return super().start(key, arguments, replaces)

    def _serve(self, key: str, arguments: supervisor_records.LaunchArguments) -> supervisor_records.Launch | None:
        self.real.supervisor_id = self._supervisor_id()
        launch = self.real.start(key, arguments)
        if launch.state == "started" and launch.session_id:
            self.served[key] = self.server.conversations[launch.session_id]
            return dataclasses.replace(launch, session_id=self.served[key])
        return launch

    def journal(self) -> Iterable[Mapping[str, Any]]:
        return self.server.journal()

    def admissions(self, now: float) -> list[Any]:
        return self.real.admissions(now)

    def connection_stops(self, now: float) -> list[stop_reasons.ConnectionStop]:
        self.stops = self.real.connection_stops(now)
        return self.stops

    def record_connection(self, stop: stop_reasons.ConnectionStop) -> None:
        self.real.record_connection(stop)

    def clear_connections(self, engine: str | None, connections: Iterable[str], now: float) -> None:
        self.real.clear_connections(engine, connections, now)

    def info(self, session_id: str) -> sv.SessionInfo:
        if session_id not in self.served.values():
            return super().info(session_id)
        self.real.supervisor_id = self._supervisor_id()
        return self.real.info(session_id)


@contextlib.asynccontextmanager
async def serve_supervisor(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, models: str
) -> AsyncGenerator[tuple[Server, ServedOps]]:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL", models)
    monkeypatch.setattr(service_start_requests, "process_alive", lambda _process: True)
    identity = shared_roots.StatusFileIdentity("supervisor-root", "root.json", None)
    writer = legacy_status_files.StatusFile({}, identity, state_root=tmp_path / "state")
    async with legacy_status_files.serving(writer) as manager:
        manager_conversation.activate(manager)
        manager_conversation.use(monkeypatch, manager)
        server = Server(manager, writer, asyncio.get_running_loop(), tmp_path)
        try:
            yield server, ServedOps(tmp_path, server, monkeypatch)
        finally:
            await server.requests.close()


def install_started(server: Server) -> None:
    for engine in ("claude", "codex"):
        install_backend(server.manager, engine, StartedBackend(server.manager.sessions, engine))


async def supervisor_step(supervisor: sv.Supervisor, now: float) -> sv.Outcome:
    return await asyncio.to_thread(supervisor.step, now, "gen-1")


async def orchestrator_failed(
    server: Server, ops: ServedOps, tmp_path: pathlib.Path, error: dict[str, Any]
) -> tuple[sv.Supervisor, str]:
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    await supervisor_step(supervisor, NOW)
    orchestrator = supervisor.state.orchestrator
    assert orchestrator is not None and server.manager.sessions[orchestrator].engine == "claude"
    await asyncio.to_thread(server.fail, orchestrator, error)
    return supervisor, orchestrator


def record_codex_weekly(percent: float, at: float | None = None) -> None:
    usage_refresh.record_codex(
        {
            "rateLimits": {
                "limitId": "codex",
                "planType": "promax",
                "secondary": {"usedPercent": percent, "windowDurationMins": 10080, "resetsAt": int(time.time()) + 86400},
            },
            "rateLimitResetCredits": {"availableCount": 0, "credits": []},
        },
        account="limit-test",
        contract="promax",
        observed_at=time.time() if at is None else at,
    )


@pytest.fixture
def no_real_children(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("試験から実際のatkの子を起動しない")

    monkeypatch.setattr(children, "atk", refuse)
    yield
