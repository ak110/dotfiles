from __future__ import annotations

import asyncio
import json
import pathlib
import time
from collections.abc import Mapping
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    backends,
    state,
)
from agent_toolkit._atk import config_resolution, usage_limit_policy
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_payg
from agent_toolkit._atk.loop.supervisor_test import NOW
from agent_toolkit._testing import fixed_responses, limit_policies
from agent_toolkit._testing import quota_failure_samples as samples
from agent_toolkit._testing.agents_server_support import install_backend
from agent_toolkit._testing.process_loop_server_support import (
    BOTH_ENGINES,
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


@pytest.mark.parametrize("subscription_first", [True, False], ids=["429-in-connection-failures", "429-in-cause"])
@pytest.mark.parametrize("order", ["before-ingest", "between-ingest-and-info", "after-info"])
async def test_quota_failure_is_not_counted_whatever_the_collection_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, order: str, subscription_first: bool
) -> None:
    error = samples.compound_error(monkeypatch, tmp_path, subscription_first=subscription_first)
    async with serve_supervisor(tmp_path, monkeypatch, BOTH_ENGINES) as (server, ops):
        install_started(server)
        supervisor, orchestrator = await orchestrator_failed(server, ops, tmp_path, error)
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

        assert await supervisor_step(supervisor, NOW + 10) == "continue"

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
    async with serve_supervisor(tmp_path, monkeypatch, BOTH_ENGINES) as (server, ops):
        install_started(server)
        supervisor, orchestrator = await orchestrator_failed(server, ops, tmp_path, error)
        server.collect(orchestrator)
        assert await supervisor_step(supervisor, NOW + 10) == "continue"
        assert supervisor.state.failures == [NOW + 10], "利用上限・残高不足と無関係な失敗は従来どおり数える"
        assert "excluded_engines" not in ops.arguments[-1]


async def test_failed_connection_account_setting_decides_even_if_the_host_account_differs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = samples.compound_error(monkeypatch, tmp_path)
    async with serve_supervisor(tmp_path, monkeypatch, BOTH_ENGINES) as (server, ops):
        install_started(server)
        supervisor, orchestrator = await orchestrator_failed(server, ops, tmp_path, error)
        server.collect(orchestrator)
        limit_policies.use(monkeypatch, "claude", wait="always")

        def host_account(*_args: object) -> bool:
            raise AssertionError("スーパーバイザーはホストの現在のアカウントの設定で判定し直さない")

        monkeypatch.setattr(usage_limit_policy, "should_wait", host_account)
        assert await supervisor_step(supervisor, NOW + 10) == "continue"
        assert ops.arguments[-1]["excluded_engines"] == ["claude"]
        assert server.manager.sessions[str(supervisor.state.orchestrator)].engine == "codex"


async def test_waiting_limit_with_credit_shortage_waits_without_changing_candidates(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resets = int(NOW + 3 * 3600)
    error = samples.waiting_error(monkeypatch, tmp_path, resets_at=resets)
    async with serve_supervisor(tmp_path, monkeypatch, BOTH_ENGINES) as (server, ops):
        install_started(server)
        supervisor, orchestrator = await orchestrator_failed(server, ops, tmp_path, error)
        server.collect(orchestrator)
        assert await supervisor_step(supervisor, NOW + 10) == "continue"
        assert ops.waits_until() == resets and not supervisor.state.failures
        assert await supervisor_step(supervisor, resets - 1) == "continue"
        assert ops.launches == ["orchestrator:0"], "解除まで後任を起動しない"
        assert await supervisor_step(supervisor, resets) == "continue"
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
    async with serve_supervisor(tmp_path, monkeypatch, "claude:test/medium") as (server, ops):
        claude = StartedBackend(server.manager.sessions, "claude")
        install_backend(server.manager, "claude", claude)
        supervisor, orchestrator = await orchestrator_failed(server, ops, tmp_path, error)
        server.collect(orchestrator)
        claude_starts = len(claude.start_calls)

        assert await supervisor_step(supervisor, NOW + 10) == "continue"
        until = NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS
        assert supervisor.waiting and ops.release() == until and not supervisor.state.failures
        assert supervisor.state.pending_handoff is not None, "交代の途中で待つ"
        assert len(claude.start_calls) == claude_starts, "拒否されたClaudeを試さない"
        launches = list(ops.launches)
        for offset in (60, 600, sv.USAGE_LIMIT_WAIT_SECONDS - 1):
            assert await supervisor_step(supervisor, NOW + 10 + offset) == "continue"
        assert ops.launches == launches, "期限まで起動しない（交代の途中でも）"

        assert await supervisor_step(supervisor, until) == "continue"
        assert supervisor.state.pending_handoff is None and supervisor.state.orchestrator not in (None, orchestrator)
        assert "excluded_engines" not in ops.arguments[-1], "期限を過ぎた拒否は外さない"
        assert ops.stopped == [orchestrator]


async def test_remaining_candidate_also_quota_limited_waits_without_retrying_the_rejected(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = samples.compound_error(monkeypatch, tmp_path)
    async with serve_supervisor(tmp_path, monkeypatch, BOTH_ENGINES) as (server, ops):
        claude = StartedBackend(server.manager.sessions, "claude")
        install_backend(server.manager, "claude", claude)
        install_backend(server.manager, "codex", _QuotaBackend(server.manager.sessions, "codex"))
        supervisor, orchestrator = await orchestrator_failed(server, ops, tmp_path, error)
        server.collect(orchestrator)
        claude_starts = len(claude.start_calls)

        assert await supervisor_step(supervisor, NOW + 10) == "continue"
        assert len(claude.start_calls) == claude_starts, "拒否されたClaudeを同じ起動の中で戻して試さない"
        assert not supervisor.state.failures
        assert supervisor.waiting and ops.release() == NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS
        assert set(ops.rejected()) == {"claude", "codex"}
        launches = list(ops.launches)
        assert await supervisor_step(supervisor, NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS - 1) == "continue"
        assert ops.launches == launches


async def test_started_but_limited_conversation_is_treated_as_a_quota_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with serve_supervisor(tmp_path, monkeypatch, "codex:gpt-6-sol/medium") as (server, ops):
        codex = _LimitedOnStartBackend(server.manager.sessions, "codex")
        install_backend(server.manager, "codex", codex)
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        assert await supervisor_step(supervisor, NOW) == "continue"
        limited = supervisor.state.orchestrator
        assert limited is not None and server.manager.sessions[limited].status == "failed", (
            "会話IDのある利用不能の応答を採用する"
        )
        server.collect(limited)

        assert await supervisor_step(supervisor, NOW + 10) == "continue"
        assert not supervisor.state.failures
        assert len(codex.start_calls) == 1, "拒否されたCodexを試さない"
        assert supervisor.waiting and ops.release() == NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS
        assert await supervisor_step(supervisor, NOW + 10 + sv.USAGE_LIMIT_WAIT_SECONDS - 1) == "continue"
        assert len(codex.start_calls) == 1


@pytest.mark.usefixtures("subscription_only_backend")
async def test_observed_codex_limit_waits_without_starting_codex_and_logs_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    async with serve_supervisor(tmp_path, monkeypatch, "codex:gpt-6-sol/medium") as (server, ops):
        codex = StartedBackend(server.manager.sessions, "codex")
        install_backend(server.manager, "codex", codex)
        record_codex_weekly(100.0)
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        capsys.readouterr()

        assert await supervisor_step(supervisor, NOW) == "continue"
        assert not codex.start_calls, "上限到達の観測があるCodexを起動しない"
        assert not supervisor.state.failures and supervisor.state.orchestrator is None
        assert supervisor.waiting and not ops.stops, "観測から分かる停止は表へ書かない"
        first = capsys.readouterr().out
        assert first.count("使える候補が無い") == 1 and "Codexの利用枠が上限に達している" in first

        retry = NOW + sv.USAGE_LIMIT_WAIT_SECONDS
        assert await supervisor_step(supervisor, retry) == "continue"
        assert not codex.start_calls and supervisor.waiting
        assert "使える候補が無い" not in capsys.readouterr().out, "同じ組の待機は書き直さない"

        record_codex_weekly(0.0)
        assert await supervisor_step(supervisor, retry + 30) == "continue"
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
    async with serve_supervisor(tmp_path, monkeypatch, "codex:gpt-6-sol/medium") as (server, ops):
        codex = _RefusedThenStarted(server.manager.sessions, "codex")
        install_backend(server.manager, "codex", codex)
        begin = time.time()
        record_codex_weekly(50.0, begin)
        monkeypatch.setattr(ops, "refresh_codex", lambda: record_codex_weekly(50.0, codex.now))
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        codex.now, codex.refuses = begin, refused == "launch"
        assert await supervisor_step(supervisor, begin) == "continue"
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
                    assert await supervisor_step(supervisor, codex.now) == "continue"
        expected = rejected if refused == "launch" else [0, *rejected[1:]]
        assert [round(at - begin) for at in codex.starts] == expected
        assert supervisor.waiting and not supervisor.state.failures


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize("observed_first", [True, False], ids=["limit-seen-before", "limit-seen-after"])
async def test_an_observed_codex_limit_ends_at_the_next_check_after_an_early_reset(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, observed_first: bool
) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    async with serve_supervisor(tmp_path, monkeypatch, "codex:gpt-6-sol/medium") as (server, ops):
        codex = _RefusedThenStarted(server.manager.sessions, "codex")
        codex.refuses = False
        install_backend(server.manager, "codex", codex)
        begin = codex.now = time.time()
        record_codex_weekly(50.0, begin)
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        assert await supervisor_step(supervisor, begin) == "continue"
        orchestrator = supervisor.state.orchestrator
        assert orchestrator is not None
        await asyncio.to_thread(server.fail, orchestrator, {"codexErrorInfo": "usageLimitExceeded"})
        record_codex_weekly(100.0, begin + (20 if observed_first else 40))
        assert await supervisor_step(supervisor, begin + 30) == "continue"
        assert await supervisor_step(supervisor, begin + 60) == "continue"
        assert supervisor.waiting and len(codex.starts) == 1
        record_codex_weekly(0.0, begin + 80)
        assert await supervisor_step(supervisor, begin + 90) == "continue"
        assert len(codex.starts) == 2 and supervisor.state.orchestrator not in (None, orchestrator)


async def test_ordinary_launch_failure_is_still_counted(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with serve_supervisor(tmp_path, monkeypatch, "claude:test/medium") as (server, ops):
        install_backend(server.manager, "claude", _BrokenBackend(server.manager.sessions, "claude"))
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        assert await supervisor_step(supervisor, NOW) == "continue"
        assert supervisor.state.failures == [NOW] and not supervisor.waiting
        assert supervisor.state.orchestrator is None and supervisor.state.launch_attempt == 1


@pytest.mark.usefixtures("subscription_only_backend")
async def test_supervisor_uses_claimed_stage_then_follows_recovery(tmp_path, monkeypatch, capsys):
    from agent_toolkit._atk import usage_control
    from agent_toolkit._common import model_catalog, usage_allocation, usage_observation
    from agent_toolkit._testing.config_support import _main

    async with serve_supervisor(tmp_path, monkeypatch, BOTH_ENGINES) as (server, ops):
        monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL")
        monkeypatch.setattr(model_catalog, "cached", lambda engine: {"gpt-6-astra": ["high"]} if engine == "codex" else None)
        monkeypatch.setattr(config_resolution, "usable_user_candidates", lambda *_args, **_kwargs: "")
        codex = StartedBackend(server.manager.sessions, "codex")
        install_backend(server.manager, "codex", codex)
        record_codex_weekly(95)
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
        record_codex_weekly(100)
        supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
        assert await supervisor_step(supervisor, NOW) == "continue"
        blocked = supervisor.state.orchestrator
        assert not codex.start_calls and blocked is None
        record_codex_weekly(0)
        assert await supervisor_step(supervisor, NOW + sv.USAGE_LIMIT_WAIT_SECONDS) == "continue"
        assert len(codex.start_calls) == 1 and supervisor.state.orchestrator
        session = server.manager.sessions[supervisor.state.orchestrator]
        assert session.model == "gpt-6-astra" and session.effort == "high"
