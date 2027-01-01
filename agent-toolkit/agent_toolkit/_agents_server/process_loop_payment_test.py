from __future__ import annotations

import asyncio
import dataclasses
import datetime
import pathlib
import time
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    api_credits,
    backends,
    launch_admission,
    state,
)
from agent_toolkit._atk import claude_connection, config_resolution, config_stage_models, usage_refresh
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk.loop import cli, orchestrator_status, supervisor_payg, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._common import display_time, quota_failure, stop_reasons, usage_settings
from agent_toolkit._testing import limit_policies
from agent_toolkit._testing import quota_failure_samples as samples
from agent_toolkit._testing.agents_server_support import install_backend
from agent_toolkit._testing.codex_provider_support import ProviderClient, backend_with_client, complete
from agent_toolkit._testing.process_loop_server_support import (
    BOTH_ENGINES,
    ServedOps,
    Server,
    install_started,
    orchestrator_failed,
    record_codex_weekly,
    serve_supervisor,
    supervisor_step,
)
from agent_toolkit._testing.process_loop_server_support import (
    no_real_children as no_real_children,
)
from agent_toolkit._testing.status_file_checkpoints import StartedBackend

pytestmark = [pytest.mark.usefixtures("agents_server_isolation", "no_real_children"), pytest.mark.asyncio]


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
    async with serve_supervisor(tmp_path, monkeypatch, BOTH_ENGINES) as (server, ops):
        claude = _ModeBackend(server.manager.sessions, "claude")
        codex = StartedBackend(server.manager.sessions, "codex")
        install_backend(server.manager, "claude", claude)
        install_backend(server.manager, "codex", codex)
        _allow_payg(monkeypatch, "50")
        record_codex_weekly(100.0)
        error = _subscription_weekly_error(int(NOW + 4 * 86400))
        supervisor, orchestrator = await orchestrator_failed(server, ops, tmp_path, error)
        claude.modes.clear()
        capsys.readouterr()

        assert await supervisor_step(supervisor, NOW + 10) == "continue"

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
    async with serve_supervisor(tmp_path, monkeypatch, BOTH_ENGINES) as (server, ops):
        install_started(server)
        _allow_payg(monkeypatch, "50")
        record_codex_weekly(10.0)
        error = _subscription_weekly_error(int(NOW + 4 * 86400))
        supervisor, _orchestrator = await orchestrator_failed(server, ops, tmp_path, error)
        assert await supervisor_step(supervisor, NOW + 10) == "continue"
        assert server.manager.sessions[str(supervisor.state.orchestrator)].engine == "codex"


@pytest.mark.usefixtures("subscription_only_backend")
async def test_waiting_supervisor_resumes_when_payg_becomes_usable(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    async with serve_supervisor(tmp_path, monkeypatch, BOTH_ENGINES) as (server, ops):
        claude = _ModeBackend(server.manager.sessions, "claude")
        install_backend(server.manager, "claude", claude)
        install_backend(server.manager, "codex", StartedBackend(server.manager.sessions, "codex"))
        _allow_payg(monkeypatch, "0")
        record_codex_weekly(100.0)
        error = _subscription_weekly_error(int(NOW + 4 * 86400))
        supervisor, orchestrator = await orchestrator_failed(server, ops, tmp_path, error)
        claude.modes.clear()
        assert await supervisor_step(supervisor, NOW + 10) == "continue"
        assert await supervisor_step(supervisor, NOW + 20) == "continue"
        assert not claude.modes and supervisor.state.orchestrator in (None, orchestrator)
        assert supervisor.waiting and not supervisor.state.failures

        _allow_payg(monkeypatch, "50")
        assert await supervisor_step(supervisor, NOW + 20 + supervisor_payg.CHECK_SECONDS) == "continue"
        assert claude.modes == ["only"] and supervisor.state.orchestrator not in (None, orchestrator)


async def test_rejected_payg_is_not_retried_until_the_wait_ends(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    async with serve_supervisor(tmp_path, monkeypatch, BOTH_ENGINES) as (server, ops):
        claude = _ModeBackend(server.manager.sessions, "claude")
        install_backend(server.manager, "claude", claude)
        install_backend(server.manager, "codex", StartedBackend(server.manager.sessions, "codex"))
        _allow_payg(monkeypatch, "50")
        record_codex_weekly(100.0)
        stamp = datetime.datetime.fromtimestamp(NOW + 4 * 86400, datetime.UTC).isoformat()
        error = {
            "message": "Claude接続候補が全て不成立。",
            "connectionFailures": {"subscription": "weekly", "payg": "credit"},
            quota_failure.CONNECTION_DETAILS_KEY: {
                "subscription": {"reason": "usage_limit", "waits": False, "limitType": "seven_day", "resetsAt": stamp},
                "payg": {"reason": "api_credits", "waits": False},
            },
        }
        supervisor, _orchestrator = await orchestrator_failed(server, ops, tmp_path, error)
        claude.modes.clear()
        for offset in (10, 20, 10 + supervisor_payg.CHECK_SECONDS * 2):
            assert await supervisor_step(supervisor, NOW + offset) == "continue"
        assert not claude.modes and not supervisor.state.failures


class _PaygOnlyBackend(_ModeBackend):
    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        if config_resolution.PAYG_MODE.get() != "only":
            self.modes.append(config_resolution.PAYG_MODE.get())
            raise backends.StartCandidateUnavailable("usageLimitExceeded")
        return await super().start(*args, **kwargs)


async def _payg_orchestrator(
    server: Server, ops: ServedOps, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[sv.Supervisor, _PaygOnlyBackend]:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", BOTH_ENGINES)
    claude = _PaygOnlyBackend(server.manager.sessions, "claude")
    install_backend(server.manager, "claude", claude)
    install_backend(server.manager, "codex", StartedBackend(server.manager.sessions, "codex"))
    _allow_payg(monkeypatch, "50")
    record_codex_weekly(100.0)
    supervisor, _orchestrator = await orchestrator_failed(
        server, ops, tmp_path, _subscription_weekly_error(int(NOW + 4 * 86400))
    )
    assert await supervisor_step(supervisor, NOW + 10) == "continue"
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
    async with serve_supervisor(tmp_path, monkeypatch, "claude:test/medium") as (server, ops):
        backend = _ConnectedBackend(server.manager.sessions, "claude")
        backend.connection = connection
        install_backend(server.manager, "claude", backend)
        _allow_payg(monkeypatch, "50")
        _record_claude_weekly(percent)
        monkeypatch.setattr(ops, "stop", lambda session_id: (FakeOps.stop(ops, session_id), ops.real.stop(session_id)))
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        assert await supervisor_step(supervisor, NOW) == "continue"
        at, pauses = NOW, []
        while at - NOW <= supervisor_records.FAILURE_NOTICE_SECONDS or supervisor.state.failure_pause_until is None:
            at = max(at + 300, supervisor.state.failure_pause_until or 0)
            current = supervisor.state.orchestrator
            if current in server.manager.sessions and server.manager.sessions[current].status == "running":
                await asyncio.to_thread(server.fail, current, error)
                await asyncio.to_thread(server.collect, current)
            assert await supervisor_step(supervisor, at) == "continue"
            if supervisor.state.failure_pause_until is not None:
                pauses.append("".join(orchestrator_status.launch_waits(dataclasses.asdict(supervisor.state))))
        assert pauses and len(ops.notified) == notices
        output = capsys.readouterr().out
        assert "失敗し続けている" in output
        release = sv.clock(int(NOW + 4 * 86400))
        for text in (*pauses, output):
            assert (f"claudeのサブスクリプションの利用上限（復旧の見込み {release}）" in text) is (notices == 0)


class _DistinctThreadsClient(ProviderClient):
    async def request(self, method: str, params: Any = None, **kwargs: Any) -> dict[str, Any]:
        result = await super().request(method, params, **kwargs)
        if method == "thread/start":
            result["thread"] = {**result["thread"], "id": f"thread-{params['modelProvider']}"}
        return result


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize("error", [{"codexErrorInfo": "usageLimitExceeded"}, {"message": "insufficient credits"}])
async def test_codex_orchestrator_continues_on_the_subscription_after_spending_credits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, error: dict[str, Any]
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_CREDITS_PROVIDER", "paid-a")
    monkeypatch.setenv("TEST_PROVIDER_KEY", "test")
    monkeypatch.setattr(config_stage_models, "connection_catalog", lambda *_args, **_kwargs: None)
    client = _DistinctThreadsClient()
    async with (
        serve_supervisor(tmp_path, monkeypatch, "codex:gpt-test/high") as (server, ops),
        backend_with_client(monkeypatch, client, server.manager) as backend,
    ):
        install_backend(server.manager, "codex", backend)
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        try:
            assert await supervisor_step(supervisor, NOW) == "continue"
            orchestrator = supervisor.state.orchestrator
            assert orchestrator is not None
            session = server.manager.sessions[orchestrator]
            assert session.codex_model_provider == "paid-a"
            await complete(backend, session, error)
            assert await supervisor_step(supervisor, NOW + 10) == "continue"
            assert [params["modelProvider"] for method, params in client.requests if method == "thread/start"] == [
                "paid-a",
                "openai",
            ]
            assert supervisor.state.generation == 2 and not ops.rejected()
        finally:
            api_credits.clear()


@pytest.mark.usefixtures("subscription_only_backend")
async def test_audit_runs_on_payg_while_claude_is_weekly_limited(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with serve_supervisor(tmp_path, monkeypatch, BOTH_ENGINES) as (server, ops):
        supervisor, claude = await _payg_orchestrator(server, ops, tmp_path, monkeypatch)
        orchestrator = supervisor.state.orchestrator
        due = NOW + 10 + supervisor_records.AUDIT_INTERVAL_SECONDS
        assert await supervisor_step(supervisor, due) == "continue"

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
        assert await supervisor_step(supervisor, due + 30) == "continue"
        assert supervisor.state.audit_session is None and auditor in ops.stopped, "ターンを終えた監査役は破棄する"
        assert any("監査の指摘" in item.get("audit", "") for item in supervisor.state.pending), "ターン中は配送を待つ"

        await finish(orchestrator, "報告")
        await asyncio.to_thread(server.collect, orchestrator)
        assert await supervisor_step(supervisor, due + 60) == "continue"
        assert supervisor.state.orchestrator == orchestrator and not supervisor.state.failures
        assert any(session == orchestrator and "監査の指摘" in text for session, text in ops.sent[sent:]), "監査結果を渡す"


@pytest.mark.usefixtures("subscription_only_backend")
async def test_audit_does_not_use_payg_once_the_weekly_budget_is_spent(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with serve_supervisor(tmp_path, monkeypatch, BOTH_ENGINES) as (server, ops):
        supervisor, claude = await _payg_orchestrator(server, ops, tmp_path, monkeypatch)
        _allow_payg(monkeypatch, "0")
        assert await supervisor_step(supervisor, NOW + 10 + supervisor_records.AUDIT_INTERVAL_SECONDS) == "continue"

        arguments = ops.arguments[-1]
        assert arguments["role"] == "process-loop-audit" and "payg_only_engines" not in arguments
        assert "only" not in claude.modes, "予算の尽きた従量課金で監査役を起動しない"
        assert supervisor.state.audit_session is None


@pytest.mark.usefixtures("subscription_only_backend")
async def test_pace_guard_neither_stops_the_orchestrator_nor_shows_a_wait(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with serve_supervisor(tmp_path, monkeypatch, "claude:test/medium") as (server, ops):
        install_started(server)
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
        assert await supervisor_step(supervisor, NOW) == "continue"
        assert supervisor.state.orchestrator is not None and not supervisor.waiting


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize("reason", ["codex-limit", "claude-rejected", "waits"])
async def test_the_launch_and_both_displays_share_the_reason_and_the_deadline(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    engine = "codex" if reason == "codex-limit" else "claude"
    async with serve_supervisor(tmp_path, monkeypatch, f"{engine}:gpt-6-sol/medium") as (server, ops):
        install_started(server)
        _allow_payg(monkeypatch, "0")
        if engine == "codex":
            record_codex_weekly(100.0)
            supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        else:
            error = _subscription_weekly_error(int(time.time() + 4 * 86400))
            if reason == "waits":
                error = samples.waiting_error(monkeypatch, tmp_path, resets_at=int(time.time() + 3 * 3600))
            supervisor, _orchestrator = await orchestrator_failed(server, ops, tmp_path, error)
        capsys.readouterr()
        assert await supervisor_step(supervisor, NOW + 10) == "continue"
        assert supervisor.waiting
        (refused,) = launch_admission.evaluate("orchestrate")
        assert refused.reason is not None and refused.retry_at is not None
        shown = display_time.format_display_time(refused.retry_at.timestamp())
        state = dataclasses.asdict(supervisor.state)
        line = cli.orchestrator_line(state, None)
        for text in (line, capsys.readouterr().out):
            assert ("seven_day" if engine == "claude" else refused.reason.partition("\n")[0]) in text and shown in text, text
        assert orchestrator_status.orchestrator_display(state, True) == f"起動待ち {shown}"
