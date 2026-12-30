from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import datetime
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
    backends,
    commands,
    launch_admission,
    service_start_requests,
    shared_layout,
    shared_roots,
    state,
    wait_journal,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.operation_results import OperationRequest
from agent_toolkit._atk import claude_connection, config_resolution, usage_limit_policy, usage_refresh
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk.loop import children, cli, orchestrator_status, runner, supervisor_payg, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._common import agents_db, display_time, quota_failure, state_paths, stop_reasons, usage_settings
from agent_toolkit._testing import fixed_responses, legacy_status_files, limit_policies, manager_conversation
from agent_toolkit._testing import quota_failure_samples as samples
from agent_toolkit._testing.agents_server_support import install_backend
from agent_toolkit._testing.status_file_checkpoints import StartedBackend

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.asyncio]

_T = TypeVar("_T")
_BOTH = "claude:test/medium,codex:gpt-6-sol/medium"


class _QuotaBackend(StartedBackend):
    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        del args, kwargs
        raise backends.StartCandidateUnavailable("usageLimitExceeded")


class _BrokenBackend(StartedBackend):
    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        del args, kwargs
        raise backends.StartCandidateUnavailable("exploreSandboxNamespaceDenied")


class _LimitedOnStartBackend(StartedBackend):
    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        session = await super().start(*args, **kwargs)
        session.status = "failed"
        session.record_turn_completed()
        session.error = {"codexErrorInfo": "usageLimitExceeded"}
        session.touch()
        return session


class _Server:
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


class _ServedOps(FakeOps):
    def __init__(self, tmp_path: pathlib.Path, server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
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
async def _served(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, models: str
) -> AsyncGenerator[tuple[_Server, _ServedOps]]:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL", models)
    monkeypatch.setattr(service_start_requests, "process_alive", lambda _process: True)
    identity = shared_roots.StatusFileIdentity("supervisor-root", "root.json", None)
    writer = legacy_status_files.StatusFile({}, identity, state_root=tmp_path / "state")
    async with legacy_status_files.serving(writer) as manager:
        manager_conversation.activate(manager)
        manager_conversation.use(monkeypatch, manager)
        server = _Server(manager, writer, asyncio.get_running_loop(), tmp_path)
        try:
            yield server, _ServedOps(tmp_path, server, monkeypatch)
        finally:
            await server.requests.close()


def _install_started(server: _Server) -> None:
    for engine in ("claude", "codex"):
        install_backend(server.manager, engine, StartedBackend(server.manager.sessions, engine))


async def _step(supervisor: sv.Supervisor, now: float) -> sv.Outcome:
    return await asyncio.to_thread(supervisor.step, now, "gen-1")


async def _orchestrator_failed(
    server: _Server, ops: _ServedOps, tmp_path: pathlib.Path, error: dict[str, Any]
) -> tuple[sv.Supervisor, str]:
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    await _step(supervisor, NOW)
    orchestrator = supervisor.state.orchestrator
    assert orchestrator is not None and server.manager.sessions[orchestrator].engine == "claude"
    await asyncio.to_thread(server.fail, orchestrator, error)
    return supervisor, orchestrator


@pytest.mark.parametrize("subscription_first", [True, False], ids=["429-in-connection-failures", "429-in-cause"])
@pytest.mark.parametrize("order", ["before-ingest", "between-ingest-and-info", "after-info"])
async def test_quota_failure_is_not_counted_whatever_the_collection_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: str, subscription_first: bool
) -> None:
    error = samples.compound_error(monkeypatch, tmp_path, subscription_first=subscription_first)
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        _install_started(server)
        supervisor, orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        real = orchestrator
        if order == "before-ingest":
            server.collect(real)
        elif order == "between-ingest-and-info":
            journal = ops.journal

            def collecting_journal() -> list[Mapping[str, Any]]:
                entries = list(journal())
                server.on_show.append(real)
                return entries

            monkeypatch.setattr(ops, "journal", collecting_journal)
        else:
            server.after_show.append(real)

        assert await _step(supervisor, NOW + 10) == "continue"

        assert not supervisor.state.failures, "利用上限・残高不足の失敗は停止の回数に数えない"
        assert ops.arguments[-1]["excluded_engines"] == ["claude"], "拒否されたClaudeを外して後任を起動する"
        successor = supervisor.state.orchestrator
        assert successor not in (None, orchestrator) and server.manager.sessions[successor].engine == "codex"
        assert ops.stopped == [orchestrator]
        assert not supervisor.waiting and ops.waits_until() is None


@pytest.mark.parametrize(
    ("message", "status"),
    [(samples.RATE_LIMIT_MESSAGE, 429), (samples.INVALID_REQUEST_MESSAGE, 400)],
    ids=["rate-limit-429", "invalid-request-400"],
)
async def test_unrelated_400_and_429_are_counted_as_failures(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, message: str, status: int
) -> None:
    error = samples.unrelated_error(monkeypatch, tmp_path, message, status)
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        _install_started(server)
        supervisor, orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        server.collect(orchestrator)
        assert await _step(supervisor, NOW + 10) == "continue"
        assert supervisor.state.failures == [NOW + 10], "利用上限・残高不足と無関係な失敗は従来どおり数える"
        assert "excluded_engines" not in ops.arguments[-1]


async def test_failed_connection_account_setting_decides_even_if_the_host_account_differs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = samples.compound_error(monkeypatch, tmp_path)
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        _install_started(server)
        supervisor, orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        server.collect(orchestrator)
        limit_policies.use(monkeypatch, "claude", wait="always")

        def host_account(*_args: object) -> bool:
            raise AssertionError("スーパーバイザーはホストの現在のアカウントの設定で判定し直さない")

        monkeypatch.setattr(usage_limit_policy, "should_wait", host_account)
        assert await _step(supervisor, NOW + 10) == "continue"
        assert ops.arguments[-1]["excluded_engines"] == ["claude"]
        assert server.manager.sessions[str(supervisor.state.orchestrator)].engine == "codex"


async def test_waiting_limit_with_credit_shortage_waits_without_changing_candidates(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resets = int(NOW + 3 * 3600)
    error = samples.waiting_error(monkeypatch, tmp_path, resets_at=resets)
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        _install_started(server)
        supervisor, orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        server.collect(orchestrator)
        assert await _step(supervisor, NOW + 10) == "continue"
        assert ops.waits_until() == resets and not supervisor.state.failures
        assert await _step(supervisor, resets - 1) == "continue"
        assert ops.launches == ["orchestrator:0"], "解除まで後任を起動しない"
        assert await _step(supervisor, resets) == "continue"
        assert "excluded_engines" not in ops.arguments[-1], "待った後も候補を変えない"


async def test_always_policy_makes_the_server_wait_on_the_same_connection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit_policies.use(monkeypatch, "claude", wait="always")
    session = state.SessionState("orchestrator", str(tmp_path), engine="claude", claude_connection="subscription")
    session.availability_checked = True
    session.status = "running"
    session.usage_limit = samples.UsageLimitState("rejected", "seven_day", samples.WEEKLY_RESETS_AT)
    fixed_responses.connections(monkeypatch, samples._connections("subscription"))
    weekly = {"message": samples.WEEKLY_LIMIT_MESSAGE, "apiErrorStatus": 429}
    assert samples.resume_waits.begin_usage_limit_wait(session, {"status": "failed", "error": weekly, "agent_message": ""})
    assert session.claude_connection == "subscription", "待つ上限では接続を変えない"
    assert session.api_error is not None and session.api_error["type"] == "usage_limit"


async def test_no_candidate_left_after_excluding_waits_and_resumes_the_handoff(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = samples.compound_error(monkeypatch, tmp_path)
    async with _served(tmp_path, monkeypatch, "claude:test/medium") as (server, ops):
        claude = StartedBackend(server.manager.sessions, "claude")
        install_backend(server.manager, "claude", claude)
        supervisor, orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        server.collect(orchestrator)
        claude_starts = len(claude.start_calls)

        assert await _step(supervisor, NOW + 10) == "continue"
        until = NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS
        assert supervisor.waiting and ops.release() == until and not supervisor.state.failures
        assert supervisor.state.pending_handoff is not None, "交代の途中で待つ"
        assert len(claude.start_calls) == claude_starts, "拒否されたClaudeを試さない"
        launches = list(ops.launches)
        for offset in (60, 600, sv.USAGE_LIMIT_WAIT_SECONDS - 1):
            assert await _step(supervisor, NOW + 10 + offset) == "continue"
        assert ops.launches == launches, "期限まで起動しない（交代の途中でも）"

        assert await _step(supervisor, until) == "continue"
        assert supervisor.state.pending_handoff is None and supervisor.state.orchestrator not in (None, orchestrator)
        assert "excluded_engines" not in ops.arguments[-1], "期限を過ぎた拒否は外さない"
        assert ops.stopped == [orchestrator]


async def test_remaining_candidate_also_quota_limited_waits_without_retrying_the_rejected(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = samples.compound_error(monkeypatch, tmp_path)
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        claude = StartedBackend(server.manager.sessions, "claude")
        install_backend(server.manager, "claude", claude)
        install_backend(server.manager, "codex", _QuotaBackend(server.manager.sessions, "codex"))
        supervisor, orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        server.collect(orchestrator)
        claude_starts = len(claude.start_calls)

        assert await _step(supervisor, NOW + 10) == "continue"
        assert len(claude.start_calls) == claude_starts, "拒否されたClaudeを同じ起動の中で戻して試さない"
        assert not supervisor.state.failures
        assert supervisor.waiting and ops.release() == NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS
        assert set(ops.rejected()) == {"claude", "codex"}
        launches = list(ops.launches)
        assert await _step(supervisor, NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS - 1) == "continue"
        assert ops.launches == launches


async def test_started_but_limited_conversation_is_treated_as_a_quota_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _served(tmp_path, monkeypatch, "codex:gpt-6-sol/medium") as (server, ops):
        codex = _LimitedOnStartBackend(server.manager.sessions, "codex")
        install_backend(server.manager, "codex", codex)
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        assert await _step(supervisor, NOW) == "continue"
        limited = supervisor.state.orchestrator
        assert limited is not None and server.manager.sessions[limited].status == "failed", (
            "会話IDのある利用不能の応答を採用する"
        )
        server.collect(limited)

        assert await _step(supervisor, NOW + 10) == "continue"
        assert not supervisor.state.failures
        assert len(codex.start_calls) == 1, "拒否されたCodexを試さない"
        assert supervisor.waiting and ops.release() == NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS
        assert await _step(supervisor, NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS - 1) == "continue"
        assert len(codex.start_calls) == 1


def _record_codex_weekly(percent: float, at: float | None = None) -> None:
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


@pytest.mark.usefixtures("subscription_only_backend")
async def test_observed_codex_limit_waits_without_starting_codex_and_logs_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    async with _served(tmp_path, monkeypatch, "codex:gpt-6-sol/medium") as (server, ops):
        codex = StartedBackend(server.manager.sessions, "codex")
        install_backend(server.manager, "codex", codex)
        _record_codex_weekly(100.0)
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        capsys.readouterr()

        assert await _step(supervisor, NOW) == "continue"
        assert not codex.start_calls, "上限到達の観測があるCodexを起動しない"
        assert not supervisor.state.failures and supervisor.state.orchestrator is None
        assert supervisor.waiting and not ops.stops, "観測から分かる停止は表へ書かない"
        first = capsys.readouterr().out
        assert first.count("使える候補が無い") == 1 and "Codexの利用枠が上限に達している" in first

        retry = NOW + sv.USAGE_LIMIT_WAIT_SECONDS
        assert await _step(supervisor, retry) == "continue"
        assert not codex.start_calls and supervisor.waiting
        assert "使える候補が無い" not in capsys.readouterr().out, "同じ組の待機は書き直さない"

        _record_codex_weekly(0.0)
        assert await _step(supervisor, retry + 30) == "continue"
        assert len(codex.start_calls) == 1 and supervisor.state.orchestrator is not None
        assert "待機を終え" in capsys.readouterr().out
        assert supervisor.state.launch_wait_engines is None


class _RefusedThenStarted(StartedBackend):
    refuses = True

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.now = 0.0
        self.starts: list[float] = []

    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        self.starts.append(self.now)
        if self.refuses:
            raise backends.StartCandidateUnavailable("usageLimitExceeded")
        return await super().start(*args, **kwargs)


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize("refused", ["launch", "conversation"])
async def test_a_codex_refusal_the_observation_does_not_show_is_retried_every_30_minutes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    async with _served(tmp_path, monkeypatch, "codex:gpt-6-sol/medium") as (server, ops):
        codex = _RefusedThenStarted(server.manager.sessions, "codex")
        install_backend(server.manager, "codex", codex)
        begin = time.time()
        _record_codex_weekly(50.0, begin)
        monkeypatch.setattr(ops, "refresh_codex", lambda: _record_codex_weekly(50.0, codex.now))
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        codex.now, codex.refuses = begin, refused == "launch"
        assert await _step(supervisor, begin) == "continue"
        if refused == "conversation":
            orchestrator = supervisor.state.orchestrator
            assert orchestrator is not None
            await asyncio.to_thread(server.fail, orchestrator, {"codexErrorInfo": "usageLimitExceeded"})
            codex.refuses = True
        first = 0 if refused == "launch" else 30
        rejected = [first + sv.USAGE_LIMIT_WAIT_SECONDS * index for index in range(3)]
        checked = supervisor_payg.CHECK_SECONDS
        for start in rejected:
            for elapsed in (0, 30, checked, checked + 30, sv.USAGE_LIMIT_WAIT_SECONDS - 30):
                if start + elapsed:
                    codex.now = begin + start + elapsed
                    assert await _step(supervisor, codex.now) == "continue"
        expected = rejected if refused == "launch" else [0, *rejected[1:]]
        assert [round(at - begin) for at in codex.starts] == expected
        assert supervisor.waiting and not supervisor.state.failures


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize("observed_first", [True, False], ids=["limit-seen-before", "limit-seen-after"])
async def test_an_observed_codex_limit_ends_at_the_next_check_after_an_early_reset(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, observed_first: bool
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    async with _served(tmp_path, monkeypatch, "codex:gpt-6-sol/medium") as (server, ops):
        codex = _RefusedThenStarted(server.manager.sessions, "codex")
        codex.refuses = False
        install_backend(server.manager, "codex", codex)
        begin = codex.now = time.time()
        _record_codex_weekly(50.0, begin)
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        assert await _step(supervisor, begin) == "continue"
        orchestrator = supervisor.state.orchestrator
        assert orchestrator is not None
        await asyncio.to_thread(server.fail, orchestrator, {"codexErrorInfo": "usageLimitExceeded"})
        _record_codex_weekly(100.0, begin + (20 if observed_first else 40))
        assert await _step(supervisor, begin + 30) == "continue"
        assert await _step(supervisor, begin + 60) == "continue"
        assert supervisor.waiting and len(codex.starts) == 1
        _record_codex_weekly(0.0, begin + 80)
        assert await _step(supervisor, begin + 90) == "continue"
        assert len(codex.starts) == 2 and supervisor.state.orchestrator not in (None, orchestrator)


def _subscription_weekly_error(resets_at: int) -> dict[str, Any]:
    stamp = datetime.datetime.fromtimestamp(resets_at, datetime.UTC).isoformat()
    return {
        "message": "Claudeのサブスクリプションが利用上限に達した。",
        "apiErrorStatus": 429,
        "usageLimit": {"type": "seven_day", "resetsAt": stamp},
        "cause": {"message": samples.WEEKLY_LIMIT_MESSAGE, "apiErrorStatus": 429},
    }


def _allow_payg(monkeypatch: pytest.MonkeyPatch, budget: str) -> None:
    atk_config.save_mutable_settings(
        {
            "claude_payg_env": "ANTHROPIC_API_KEY=payg-test\n",
            "claude_payg_weekly_budget_usd": budget,
            "codex_payg_weekly_budget_usd": "0",
        }
    )
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)


class _ModeBackend(StartedBackend):
    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.modes: list[str] = []

    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        self.modes.append(config_resolution.PAYG_MODE.get())
        return await super().start(*args, **kwargs)


@pytest.mark.usefixtures("subscription_only_backend")
async def test_weekly_limit_with_codex_limited_restarts_on_payg(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        claude = _ModeBackend(server.manager.sessions, "claude")
        codex = StartedBackend(server.manager.sessions, "codex")
        install_backend(server.manager, "claude", claude)
        install_backend(server.manager, "codex", codex)
        _allow_payg(monkeypatch, "50")
        _record_codex_weekly(100.0)
        error = _subscription_weekly_error(int(NOW + 4 * 86400))
        supervisor, orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        claude.modes.clear()
        capsys.readouterr()

        assert await _step(supervisor, NOW + 10) == "continue"

        successor = supervisor.state.orchestrator
        assert successor not in (None, orchestrator) and server.manager.sessions[successor].engine == "claude"
        assert claude.modes == ["only"], "拒否されたサブスクリプションを試し直さず、従量課金だけで起動する"
        assert not codex.start_calls and not supervisor.state.failures
        assert "excluded_engines" not in ops.arguments[-1] and ops.arguments[-1]["payg_only_engines"] == ["claude"]
        assert "従量課金の接続だけを残して" in capsys.readouterr().out


@pytest.mark.usefixtures("subscription_only_backend")
async def test_payg_is_used_only_after_other_subscription_candidates(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        _install_started(server)
        _allow_payg(monkeypatch, "50")
        _record_codex_weekly(10.0)
        error = _subscription_weekly_error(int(NOW + 4 * 86400))
        supervisor, _orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        assert await _step(supervisor, NOW + 10) == "continue"
        assert server.manager.sessions[str(supervisor.state.orchestrator)].engine == "codex"


@pytest.mark.usefixtures("subscription_only_backend")
async def test_waiting_supervisor_resumes_when_payg_becomes_usable(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        claude = _ModeBackend(server.manager.sessions, "claude")
        install_backend(server.manager, "claude", claude)
        install_backend(server.manager, "codex", StartedBackend(server.manager.sessions, "codex"))
        _allow_payg(monkeypatch, "0")
        _record_codex_weekly(100.0)
        error = _subscription_weekly_error(int(NOW + 4 * 86400))
        supervisor, orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        claude.modes.clear()
        assert await _step(supervisor, NOW + 10) == "continue"
        assert await _step(supervisor, NOW + 20) == "continue"
        assert not claude.modes and supervisor.state.orchestrator in (None, orchestrator)
        assert supervisor.waiting and not supervisor.state.failures

        _allow_payg(monkeypatch, "50")
        assert await _step(supervisor, NOW + 20 + supervisor_payg.CHECK_SECONDS) == "continue"
        assert claude.modes == ["only"] and supervisor.state.orchestrator not in (None, orchestrator)


async def test_rejected_payg_is_not_retried_until_the_wait_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        claude = _ModeBackend(server.manager.sessions, "claude")
        install_backend(server.manager, "claude", claude)
        install_backend(server.manager, "codex", StartedBackend(server.manager.sessions, "codex"))
        _allow_payg(monkeypatch, "50")
        _record_codex_weekly(100.0)
        stamp = datetime.datetime.fromtimestamp(NOW + 4 * 86400, datetime.UTC).isoformat()
        error = {
            "message": "Claude接続候補が全て不成立。",
            "connectionFailures": {"subscription": "weekly", "payg": "credit"},
            quota_failure.CONNECTION_DETAILS_KEY: {
                "subscription": {"reason": "usage_limit", "waits": False, "limitType": "seven_day", "resetsAt": stamp},
                "payg": {"reason": "api_credits", "waits": False},
            },
        }
        supervisor, _orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        claude.modes.clear()
        for offset in (10, 20, 10 + supervisor_payg.CHECK_SECONDS * 2):
            assert await _step(supervisor, NOW + offset) == "continue"
        assert not claude.modes and not supervisor.state.failures


class _PaygOnlyBackend(_ModeBackend):
    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        if config_resolution.PAYG_MODE.get() != "only":
            self.modes.append(config_resolution.PAYG_MODE.get())
            raise backends.StartCandidateUnavailable("usageLimitExceeded")
        return await super().start(*args, **kwargs)


async def _payg_orchestrator(
    server: _Server, ops: _ServedOps, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[sv.Supervisor, _PaygOnlyBackend]:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", _BOTH)
    claude = _PaygOnlyBackend(server.manager.sessions, "claude")
    install_backend(server.manager, "claude", claude)
    install_backend(server.manager, "codex", StartedBackend(server.manager.sessions, "codex"))
    _allow_payg(monkeypatch, "50")
    _record_codex_weekly(100.0)
    supervisor, _orchestrator = await _orchestrator_failed(
        server, ops, tmp_path, _subscription_weekly_error(int(NOW + 4 * 86400))
    )
    assert await _step(supervisor, NOW + 10) == "continue"
    assert supervisor.state.orchestrator is not None and claude.modes[-1] == "only"
    assert "claude" in ops.rejected() and "claude" not in ops.rejected(stop_reasons.PAYG)
    claude.modes.clear()
    return supervisor, claude


class _ConnectedBackend(StartedBackend):
    connection = "payg"

    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        session = await super().start(*args, **kwargs)
        session.claude_connection = self.connection
        return session


def _record_claude_weekly(percent: float) -> None:
    usage_settings.record_metadata("claude", {"account": "limit-test", "contract": "max"})
    rows = [
        {"kind": "session", "percent": 10.0, "resets_at": int(NOW + 5 * 3600)},
        {"kind": "weekly_all", "percent": percent, "resets_at": int(NOW + 4 * 86400)},
    ]
    usage_refresh.record_claude_report({"rate_limits": {"limits": rows}}, contract="max")


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize(
    ("connection", "percent", "error", "notices"),
    [
        ("payg", 100.0, {"message": "process exited 1"}, 0),
        ("credits", 100.0, {"message": "process exited 1"}, 0),
        ("payg", 100.0, {"message": "invalid x-api-key", "apiErrorStatus": 401}, 1),
        ("subscription", 100.0, {"message": "process exited 1"}, 1),
        ("payg", 50.0, {"message": "process exited 1"}, 1),
    ],
    ids=["payg", "credits", "authentication", "subscription", "no-limit"],
)
async def test_orchestrator_that_keeps_stopping_during_the_limit_is_not_notified(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    connection: str,
    percent: float,
    error: dict[str, Any],
    notices: int,
) -> None:
    async with _served(tmp_path, monkeypatch, "claude:test/medium") as (server, ops):
        backend = _ConnectedBackend(server.manager.sessions, "claude")
        backend.connection = connection
        install_backend(server.manager, "claude", backend)
        _allow_payg(monkeypatch, "50")
        _record_claude_weekly(percent)
        monkeypatch.setattr(ops, "stop", lambda session_id: (FakeOps.stop(ops, session_id), ops.real.stop(session_id)))
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        assert await _step(supervisor, NOW) == "continue"
        at, pauses = NOW, []
        while at - NOW <= supervisor_records.FAILURE_NOTICE_SECONDS or supervisor.state.failure_pause_until is None:
            at = max(at + 300, supervisor.state.failure_pause_until or 0)
            current = supervisor.state.orchestrator
            if current in server.manager.sessions and server.manager.sessions[current].status == "running":
                await asyncio.to_thread(server.fail, current, error)
                await asyncio.to_thread(server.collect, current)
            assert await _step(supervisor, at) == "continue"
            if supervisor.state.failure_pause_until is not None:
                pauses.append("".join(orchestrator_status.launch_waits(dataclasses.asdict(supervisor.state))))
        assert pauses and len(ops.notified) == notices
        output = capsys.readouterr().out
        assert "失敗し続けている" in output
        release = sv.clock(int(NOW + 4 * 86400))
        for text in (*pauses, output):
            assert (f"claudeのサブスクリプションの利用上限（復旧の見込み {release}）" in text) is (notices == 0)


@pytest.mark.usefixtures("subscription_only_backend")
async def test_audit_runs_on_payg_while_claude_is_weekly_limited(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        supervisor, claude = await _payg_orchestrator(server, ops, tmp_path, monkeypatch)
        orchestrator = supervisor.state.orchestrator
        due = NOW + 10 + supervisor_records.AUDIT_INTERVAL_SECONDS
        assert await _step(supervisor, due) == "continue"

        auditor = supervisor.state.audit_session
        arguments = ops.arguments[-1]
        assert arguments["role"] == "process-loop-audit" and arguments["payg_only_engines"] == ["claude"]
        assert auditor is not None and server.manager.sessions[auditor].engine == "claude"
        assert claude.modes == ["only"], "拒否されたサブスクリプションを試し直さず、従量課金だけで起動する"

        assert orchestrator is not None
        sent = len(ops.sent)

        async def finish(session_id: str, message: str) -> None:
            session = server.manager.sessions[session_id]
            session.status = "completed"
            session.agent_message = message
            session.record_turn_completed()
            session.touch()
            await server._flush()  # noqa: SLF001

        await finish(auditor, "状態: completed\nオーケストレーターへの伝言:\n- 【重要】監査の指摘\n")
        await asyncio.to_thread(server.collect, auditor)
        assert await _step(supervisor, due + 30) == "continue"
        assert supervisor.state.audit_session is None and auditor in ops.stopped, "ターンを終えた監査役は破棄する"
        assert any("監査の指摘" in item.get("audit", "") for item in supervisor.state.pending), "ターン中は配送を待つ"

        await finish(orchestrator, "報告")
        await asyncio.to_thread(server.collect, orchestrator)
        assert await _step(supervisor, due + 60) == "continue"
        assert supervisor.state.orchestrator == orchestrator and not supervisor.state.failures
        assert any(session == orchestrator and "監査の指摘" in text for session, text in ops.sent[sent:]), "監査結果を渡す"


@pytest.mark.usefixtures("subscription_only_backend")
async def test_audit_does_not_use_payg_once_the_weekly_budget_is_spent(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        supervisor, claude = await _payg_orchestrator(server, ops, tmp_path, monkeypatch)
        _allow_payg(monkeypatch, "0")
        assert await _step(supervisor, NOW + 10 + supervisor_records.AUDIT_INTERVAL_SECONDS) == "continue"

        arguments = ops.arguments[-1]
        assert arguments["role"] == "process-loop-audit" and "payg_only_engines" not in arguments
        assert "only" not in claude.modes, "予算の尽きた従量課金で監査役を起動しない"
        assert supervisor.state.audit_session is None


@pytest.mark.usefixtures("subscription_only_backend")
async def test_pace_guard_neither_stops_the_orchestrator_nor_shows_a_wait(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _served(tmp_path, monkeypatch, "claude:test/medium") as (server, ops):
        _install_started(server)
        _allow_payg(monkeypatch, "0")
        usage_settings.record_metadata("claude", {"account": "limit-test", "contract": "max"})
        rows = [{"kind": "weekly_all", "percent": 90.0, "resets_at": int(time.time() + 6 * 86400)}]
        usage_refresh.record_claude_report({"rate_limits": {"limits": rows}}, contract="max")
        block = launch_admission.claude_new_work_block()
        assert block is not None and block.cause == "pace", "ペース保護が新しい作業を止めている"
        waiting = {"supervisor_id": "s", "orchestrator": None}
        assert not orchestrator_status.waits(waiting)
        assert orchestrator_status.orchestrator_display(waiting, True) == "待機中"
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        assert await _step(supervisor, NOW) == "continue"
        assert supervisor.state.orchestrator is not None and not supervisor.waiting


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize("reason", ["codex-limit", "claude-rejected", "waits"])
async def test_the_launch_and_both_displays_share_the_reason_and_the_deadline(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    engine = "codex" if reason == "codex-limit" else "claude"
    async with _served(tmp_path, monkeypatch, f"{engine}:gpt-6-sol/medium") as (server, ops):
        _install_started(server)
        _allow_payg(monkeypatch, "0")
        if engine == "codex":
            _record_codex_weekly(100.0)
            supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        else:
            error = _subscription_weekly_error(int(NOW + 4 * 86400))
            if reason == "waits":
                error = samples.waiting_error(monkeypatch, tmp_path, resets_at=int(NOW + 3 * 3600))
            supervisor, _orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        capsys.readouterr()
        assert await _step(supervisor, NOW + 10) == "continue"
        assert supervisor.waiting
        (refused,) = launch_admission.evaluate("orchestrate")
        assert refused.reason is not None and refused.retry_at is not None
        shown = display_time.format_display_time(refused.retry_at.timestamp())
        state = dataclasses.asdict(supervisor.state)
        line = cli.orchestrator_line(state, None)
        for text in (line, capsys.readouterr().out):
            assert ("seven_day" if engine == "claude" else refused.reason.partition("\n")[0]) in text and shown in text, text
        assert orchestrator_status.orchestrator_display(state, True) == f"起動待ち {shown}"


async def test_ordinary_launch_failure_is_still_counted(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _served(tmp_path, monkeypatch, "claude:test/medium") as (server, ops):
        install_backend(server.manager, "claude", _BrokenBackend(server.manager.sessions, "claude"))
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        assert await _step(supervisor, NOW) == "continue"
        assert supervisor.state.failures == [NOW] and not supervisor.waiting
        assert supervisor.state.orchestrator is None and supervisor.state.launch_attempt == 1


@pytest.fixture(autouse=True)
def _no_real_children(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("試験から実際のatkの子を起動しない")

    monkeypatch.setattr(children, "atk", refuse)
    yield


@pytest.mark.usefixtures("subscription_only_backend")
async def test_supervisor_uses_claimed_stage_then_follows_recovery(tmp_path, monkeypatch, capsys):
    from agent_toolkit._atk import usage_control
    from agent_toolkit._common import model_catalog, usage_allocation, usage_observation
    from agent_toolkit._testing.config_support import _main

    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL")
        monkeypatch.setattr(model_catalog, "cached", lambda engine: {"gpt-6-astra": ["high"]} if engine == "codex" else None)
        monkeypatch.setattr(config_resolution, "usable_user_candidates", lambda *_: "")
        codex = StartedBackend(server.manager.sessions, "codex")
        install_backend(server.manager, "codex", codex)
        _record_codex_weekly(95)
        now = time.time()
        store = usage_control.local_store()
        row = usage_allocation.Observation(
            engine="codex",
            account="limit-test",
            observed_at=now,
            windows=(usage_observation.QuotaWindow("codex", "limit-test", "codex:secondary", 95, now + 86400, now),),
        )
        limit_policies.seed(store, permissions=(), observations=(row,))
        capsys.readouterr()
        command = ("config", "allocation")
        assert _main(tmp_path, *command, "claim") == 0
        read = json.loads(capsys.readouterr().out)["read"]
        source = tmp_path / "review.json"
        source.write_text(
            json.dumps(
                {
                    "read": read,
                    "decision": {
                        **limit_policies.review_fields(),
                        "reason": "残り5%も取り置かず、Claudeを手動に残す。拒否されたら回復を待つ",
                        "candidates": [
                            {
                                "engine": "codex",
                                "payment": "subscription",
                                "stage": "orchestrate",
                                "model": "gpt-6-astra",
                                "effort": "high",
                            }
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )
        assert _main(tmp_path, *command, "commit", "--decision-file", str(source)) == 0
        saved = json.loads(capsys.readouterr().out)
        assert not saved["dropped"]
        projection = usage_control.projection()
        assert projection["current"] and projection["plan_revision"] == saved["plan_revision"]
        _record_codex_weekly(100)
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        assert await _step(supervisor, NOW) == "continue"
        blocked = supervisor.state.orchestrator
        assert not codex.start_calls and blocked is None
        _record_codex_weekly(0)
        assert await _step(supervisor, NOW + sv.USAGE_LIMIT_WAIT_SECONDS) == "continue"
        assert len(codex.start_calls) == 1 and supervisor.state.orchestrator
        session = server.manager.sessions[supervisor.state.orchestrator]
        assert session.model == "gpt-6-astra" and session.effort == "high"
