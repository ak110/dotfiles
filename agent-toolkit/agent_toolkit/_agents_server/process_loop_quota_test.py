"""オーケストレーターが利用上限・残高不足で失敗した時の、スーパーバイザーの判定・交代・待機。  pyfltr: allow-comment

照会（`atk agents show`）と起動（`start-submit`・`start-status`）は、同じプロセスで動かす実際のagents_server
（偽のbackend）へ`runner.AgentsOperations`から届け、状態ファイル・保持した結果・起動の記録の実際の形を通す。
失敗の`error`はagents_serverの生成コード（`quota_failure_samples`）で作る。
"""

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
from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import (
    agents_wait,
    backends,
    commands,
    mcp_tools,
    service_start_requests,
    state,
    wait_journal,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import claude_connection, config_resolution, usage_limit_policy, usage_refresh
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk.loop import children, orchestrator_status, runner, supervisor_payg, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._common import agents_db, quota_failure, state_paths, usage_settings
from agent_toolkit._testing import limit_policies, manager_conversation
from agent_toolkit._testing import quota_failure_samples as samples
from agent_toolkit._testing.agents_server_support import install_backend
from agent_toolkit._testing.status_file_checkpoints import StartedBackend

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.asyncio]

_T = TypeVar("_T")
_BOTH = "claude:test/medium,codex:gpt-6-sol/medium"


class _QuotaBackend(StartedBackend):
    """起動の前に利用上限で外れる候補。  pyfltr: allow-comment"""

    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        del args, kwargs
        raise backends.StartCandidateUnavailable("usageLimitExceeded")


class _BrokenBackend(StartedBackend):
    """利用枠と無関係な理由で起動できない候補。  pyfltr: allow-comment"""

    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        del args, kwargs
        raise backends.StartCandidateUnavailable("exploreSandboxNamespaceDenied")


class _LimitedOnStartBackend(StartedBackend):
    """起動はするが、最初のturnが利用上限で失敗する候補（会話ID付きの利用不能の応答になる）。  pyfltr: allow-comment"""

    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        session = await super().start(*args, **kwargs)
        session.status = "failed"
        session.record_turn_completed()
        session.error = {"codexErrorInfo": "usageLimitExceeded"}
        session.touch()
        return session


class _Server:
    """実際のagents_serverへ、スーパーバイザーの点検のスレッドから`atk`の子の代わりに届ける。  pyfltr: allow-comment"""

    def __init__(
        self, manager: server_manager.AgentsServerManager, loop: asyncio.AbstractEventLoop, tmp_path: pathlib.Path
    ) -> None:
        self.manager = manager
        self.loop = loop
        self.state_root = tmp_path / "state"
        self.requests = service_start_requests.StartRequests(tmp_path / "service", "process")
        self.conversations: dict[str, str] = {}
        self.on_show: list[str] = []
        """照会の直前（回収が照会より前の順序）に回収する会話。  pyfltr: allow-comment"""
        self.after_show: list[str] = []
        """照会の直後（回収が照会より後の順序）に回収する会話。  pyfltr: allow-comment"""

    def run(self, coroutine: Coroutine[Any, Any, _T]) -> _T:
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout=30)

    async def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        async def start(params: CallToolRequestParams) -> Any:
            return await mcp_tools.mcp._call_registered_tool(None, params)

        result = await self.requests.call("owner", CallToolRequestParams(name=name, arguments=arguments), start)
        await asyncio.gather(*self.requests.tasks)
        assert result.structured_content is not None
        return result.structured_content

    async def _flush(self) -> None:
        assert self.manager._status_writer is not None
        await self.manager._status_writer.flush_async()

    @property
    def root(self) -> str:
        assert self.manager._status_writer is not None
        return self.manager._status_writer.root_session_id

    def collect(self, session_id: str) -> None:
        """rootの待機（`atk agents wait`）が結果を回収する。待機記録へ行を追記してから結果を消す。  pyfltr: allow-comment"""
        assert self.manager._status_writer is not None
        assert self.manager._status_writer.result_exists(session_id), "回収する結果がある"
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = agents_wait.wait_for_result(
                environment={}, state_root=self.state_root, root_session_id=self.root, deadline=time.monotonic() + 10
            )
        assert code == agents_wait.WaitExit.COLLECTED, buffer.getvalue()
        assert not self.manager._status_writer.result_exists(session_id), "結果は回収された"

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
        """この試験の会話はrunnerを通らないため、起動の成功を担当のDBへ代わりに書く。  pyfltr: allow-comment"""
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
            self.run(self.manager.stop(json.loads(command[3])["session_id"]))
            value = {}
        elif command[:2] == ["agents", "start-submit"]:
            request = json.loads(pathlib.Path(command[3]).read_text(encoding="utf-8"))
            self.run(self._call("start_submit", request))
            # 受付の応答は結果より先に返るため、確定した結果を読み直す。  # pyfltr: allow-comment
            value = self.run(self._call("start_status", {"request_id": request["request_id"]}))
            if value["request_status"] == "started":
                self._save_agent(request["request_id"], value["session_id"])
        else:
            raise AssertionError(command)
        return subprocess.CompletedProcess(command, 0, json.dumps(value, ensure_ascii=False), "")


class _ServedOps(FakeOps):
    """起動と照会だけを`runner.AgentsOperations`から実際のagents_serverへ通す偽物。  pyfltr: allow-comment"""

    def __init__(self, tmp_path: pathlib.Path, server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path)
        self.server = server
        self.real = runner.AgentsOperations(tmp_path / "supervisor")
        monkeypatch.setattr(children, "atk", server.atk)
        self.server_start = self._serve
        self.served: dict[str, str] = {}
        """起動の鍵から、実際のagents_serverが起動した会話ID。  pyfltr: allow-comment"""

    def start(
        self, key: str, arguments: supervisor_records.LaunchArguments, replaces: str | None = None
    ) -> supervisor_records.Launch:
        """この試験の会話はrunnerを通らないため、会話を替えられない前任として扱う。  pyfltr: allow-comment"""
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
    async with server_manager.AgentsServerManager() as manager:
        manager_conversation.activate(manager)
        manager_conversation.use(monkeypatch, manager)
        server = _Server(manager, asyncio.get_running_loop(), tmp_path)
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
    """実際のagents_serverで起動したオーケストレーター（Claude）を失敗させる。  pyfltr: allow-comment"""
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
    """rootの待機が結果を回収した時点によらず、利用上限・残高不足の失敗を数えず、拒否されたClaudeを外して後任を起動する。

    修正前は照会の`error`が回収の後に消え、`before-ingest`と`between-ingest-and-info`で失敗に数えていた。
    pyfltr: allow-comment
    """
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
        assert supervisor.state.usage_limit_until is None and supervisor.state.launch_wait_until is None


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
    """失敗した接続のアカウントが`five-hour`なら、ホストで直近に観測したアカウントが`always`でも次の候補で起動する。

    pyfltr: allow-comment
    """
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
    """失敗した接続のアカウントが`always`なら、同じ複合失敗でも候補を変えずに解除を待つ。

    pyfltr: allow-comment
    """
    resets = int(NOW + 3 * 3600)
    error = samples.waiting_error(monkeypatch, tmp_path, resets_at=resets)
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        _install_started(server)
        supervisor, orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        server.collect(orchestrator)
        assert await _step(supervisor, NOW + 10) == "continue"
        assert supervisor.state.usage_limit_until == resets and not supervisor.state.failures
        assert await _step(supervisor, resets - 1) == "continue"
        assert ops.launches == ["orchestrator:0"], "解除まで後任を起動しない"
        assert await _step(supervisor, resets) == "continue"
        assert "excluded_engines" not in ops.arguments[-1], "待った後も候補を変えない"


async def test_always_policy_makes_the_server_wait_on_the_same_connection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """失敗した接続のアカウントが`always`なら、生成側はturnを失敗させず同じ接続で解除を待ち、スーパーバイザーは交代しない。

    pyfltr: allow-comment
    """
    limit_policies.use(monkeypatch, "claude", wait="always")
    session = state.SessionState("orchestrator", str(tmp_path), engine="claude", claude_connection="subscription")
    session.availability_checked = True
    session.status = "running"
    session.usage_limit = samples.UsageLimitState("rejected", "seven_day", samples.WEEKLY_RESETS_AT)
    monkeypatch.setattr(samples.claude_connection, "candidates", lambda *_a, **_k: samples._connections("subscription"))
    weekly = {"message": samples.WEEKLY_LIMIT_MESSAGE, "apiErrorStatus": 429}
    assert samples.resume_waits.begin_usage_limit_wait(session, {"status": "failed", "error": weekly, "agent_message": ""})
    assert session.claude_connection == "subscription", "待つ上限では接続を変えない"
    assert session.api_error is not None and session.api_error["type"] == "usage_limit"


async def test_no_candidate_left_after_excluding_waits_and_resumes_the_handoff(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(a) 拒否された候補を外すと候補が残らない時は、起動を試し直さず、失敗に数えず、1800秒待ってから交代を再開する。

    pyfltr: allow-comment
    """
    error = samples.compound_error(monkeypatch, tmp_path)
    async with _served(tmp_path, monkeypatch, "claude:test/medium") as (server, ops):
        claude = StartedBackend(server.manager.sessions, "claude")
        install_backend(server.manager, "claude", claude)
        supervisor, orchestrator = await _orchestrator_failed(server, ops, tmp_path, error)
        server.collect(orchestrator)
        claude_starts = len(claude.start_calls)

        assert await _step(supervisor, NOW + 10) == "continue"
        until = NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS
        assert supervisor.state.launch_wait_until == until and not supervisor.state.failures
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
    """(b) 残ったCodexも利用上限で起動できない時は、Claudeを戻して試さず、失敗に数えず、1800秒待つ。

    pyfltr: allow-comment
    """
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
        assert supervisor.state.launch_wait_until == NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS
        assert set(supervisor.state.rejected_engines) == {"claude", "codex"}
        launches = list(ops.launches)
        assert await _step(supervisor, NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS - 1) == "continue"
        assert ops.launches == launches


async def test_started_but_limited_conversation_is_treated_as_a_quota_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(c) 会話ID付きで起動直後に利用上限で失敗した時は、失敗に数えず、そのengineを試さずに1800秒待つ。

    pyfltr: allow-comment
    """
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
        assert ops.arguments[-1]["excluded_engines"] == ["codex"]
        assert len(codex.start_calls) == 1, "拒否されたCodexを試さない"
        assert supervisor.state.launch_wait_until == NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS
        assert await _step(supervisor, NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS - 1) == "continue"
        assert len(codex.start_calls) == 1


def _record_codex_weekly(percent: float) -> None:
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
        observed_at=time.time(),
    )


@pytest.mark.usefixtures("subscription_only_backend")
async def test_observed_codex_limit_waits_without_starting_codex_and_logs_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """(e) 観測でCodexの上限到達が分かっていれば、取り置きが無効でもCodexを起動せず、利用枠の不成立として待つ。

    待機のjournalは外したengineの組が変わった時だけ書き、観測が回復したら起動する。  pyfltr: allow-comment
    """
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
        assert supervisor.state.launch_wait_until == NOW + sv.USAGE_LIMIT_WAIT_SECONDS
        first = capsys.readouterr().out
        assert first.count("使える候補が無い") == 1 and "Codexの利用枠が上限に達している" in first

        retry = NOW + sv.USAGE_LIMIT_WAIT_SECONDS
        assert await _step(supervisor, retry) == "continue"
        assert not codex.start_calls and supervisor.state.launch_wait_until == retry + sv.USAGE_LIMIT_WAIT_SECONDS
        assert "使える候補が無い" not in capsys.readouterr().out, "同じ組の待機は書き直さない"

        _record_codex_weekly(0.0)
        assert await _step(supervisor, retry + sv.USAGE_LIMIT_WAIT_SECONDS) == "continue"
        assert len(codex.start_calls) == 1 and supervisor.state.orchestrator is not None
        assert "待機を終え" in capsys.readouterr().out
        assert supervisor.state.launch_wait_engines is None


def _subscription_weekly_error(resets_at: int) -> dict[str, Any]:
    """2026-12-10の失敗の形。サブスクリプションだけが拒否され、接続ごとの内訳を持たない。  pyfltr: allow-comment"""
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
    """起動ごとに、従量課金の巡かを記録する。  pyfltr: allow-comment"""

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
    """2026-12-10、従量課金の予算が残るのに、Claudeを丸ごと外して週次の解除まで止まり続けた。  pyfltr: allow-comment"""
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
    """予算が0の間は待ち、予算を設定したら週次の解除を待たずに起動する。修正前の版が残した除外の記録からも復帰する。

    pyfltr: allow-comment
    """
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
        assert ops.arguments[-1]["excluded_engines"] == ["claude"] and not supervisor.state.failures

        _allow_payg(monkeypatch, "50")
        assert await _step(supervisor, NOW + 20 + supervisor_payg.CHECK_SECONDS) == "continue"
        assert claude.modes == ["only"] and supervisor.state.orchestrator not in (None, orchestrator)


async def test_rejected_payg_is_not_retried_until_the_wait_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """従量課金も残高不足で拒否されたら、予算が残っていても続けて起動し直さない。  pyfltr: allow-comment"""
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
    """サブスクリプションの接続は週次上限で外れ、従量課金の巡だけで起動できる候補。  pyfltr: allow-comment"""

    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        if config_resolution.PAYG_MODE.get() != "only":
            self.modes.append(config_resolution.PAYG_MODE.get())
            raise backends.StartCandidateUnavailable("usageLimitExceeded")
        return await super().start(*args, **kwargs)


async def _payg_orchestrator(
    server: _Server, ops: _ServedOps, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[sv.Supervisor, _PaygOnlyBackend]:
    """Claudeの週次上限とCodexの上限が重なり、後任のオーケストレーターが従量課金で動く状態。  pyfltr: allow-comment"""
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
    assert "claude" in supervisor.state.rejected_engines and "claude" not in supervisor.state.rejected_payg
    claude.modes.clear()
    return supervisor, claude


class _ConnectedBackend(StartedBackend):
    """agents_serverが選んだ接続を会話に残す候補。  pyfltr: allow-comment"""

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
    """2026-12-14、週次上限の間に従量課金の会話が止まり続け、ユーザーの操作が要らないUWIが届いた。

    失敗はrootの待機が回収し、認証の失敗の判定は待機記録の行から届く。  pyfltr: allow-comment
    """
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
        while at < NOW + 3 * supervisor_records.FAILURE_NOTICE_SECONDS:
            at += 300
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
    """2026-12-11、従量課金で動くオーケストレーターの監査役だけが、毎回Claudeの週次上限で失敗した。

    監査の期日から、mode=taskの起動、従量課金の巡での起動、turnの終了、監査結果のオーケストレーターへの配送までを通す。
    pyfltr: allow-comment
    """
    async with _served(tmp_path, monkeypatch, _BOTH) as (server, ops):
        supervisor, claude = await _payg_orchestrator(server, ops, tmp_path, monkeypatch)
        orchestrator = supervisor.state.orchestrator
        due = NOW + 10 + supervisor_records.AUDIT_INTERVAL_SECONDS
        assert await _step(supervisor, due) == "continue"

        auditor = supervisor.state.audit_session
        arguments = ops.arguments[-1]
        assert arguments["mode"] == "task" and arguments["payg_only_engines"] == ["claude"]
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
        assert supervisor.state.audit_session is None and auditor in ops.stopped, "turnを終えた監査役は破棄する"
        assert any("監査の指摘" in item.get("audit", "") for item in supervisor.state.pending), "turn中は配送を待つ"

        # オーケストレーターのturnが終われば、監査結果を起こしの伝言で渡す。  # pyfltr: allow-comment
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
        assert arguments["mode"] == "task" and "payg_only_engines" not in arguments
        assert "only" not in claude.modes, "予算の尽きた従量課金で監査役を起動しない"
        assert supervisor.state.audit_session is None


async def test_ordinary_launch_failure_is_still_counted(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(d) 利用枠と無関係な起動の不成立は従来どおり失敗に数える。  pyfltr: allow-comment"""
    async with _served(tmp_path, monkeypatch, "claude:test/medium") as (server, ops):
        install_backend(server.manager, "claude", _BrokenBackend(server.manager.sessions, "claude"))
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        assert await _step(supervisor, NOW) == "continue"
        assert supervisor.state.failures == [NOW] and supervisor.state.launch_wait_until is None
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
        # この環境ではCodexだけが使えるため、判断に載らない既定の系列は補われない。  pyfltr: allow-comment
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
        assert json.loads(capsys.readouterr().out)["current"]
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
