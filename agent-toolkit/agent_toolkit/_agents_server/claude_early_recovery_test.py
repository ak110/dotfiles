"""利用上限の解除を待つClaudeの会話が、予定より早い枠の回復（リセット権の使用など）で続きを始める。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import pathlib
import time
from types import SimpleNamespace

import pytest

from agent_toolkit._agents_server import claude, launch_admission, manager, resume_waits, turn_state
from agent_toolkit._agents_server.claude_retry_flow_test import _limit, _retry, _RetryCLI
from agent_toolkit._atk import launch_refresh, usage_refresh
from agent_toolkit._testing import isolation, limit_policies, manager_conversation
from agent_toolkit._testing.agents_server_support import AssistantMessage, ResultMessage, install_backend

pytestmark = [
    pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation"),
    pytest.mark.asyncio,
]


@pytest.mark.parametrize("stopped", ["result", "retry"])
async def test_waiting_turn_resumes_after_an_early_reset(
    stopped: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """終わったturnも、CLIの中で眠るturnも、枠の通知が届かないまま、取り直した観測だけで再開する。  pyfltr: allow-comment"""
    isolation.allow_usage_refresh(monkeypatch)
    limit_policies.use(monkeypatch, "claude", wait="always")
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    monkeypatch.setattr(resume_waits, "RECOVERY_CHECK_SECONDS", 0.05)
    monkeypatch.setattr(launch_admission, "RECOVERY_FRESH_SECONDS", 0.0)
    used = 50
    fetched: list[int] = []

    def fetch(_role: str) -> None:
        fetched.append(used)
        limits = [{"kind": "weekly_all", "percent": used}]
        usage_refresh.record_claude_report({"rate_limits": {"limits": limits}})

    monkeypatch.setattr(launch_admission, "_fetch_claude_quota", fetch)
    limited, resumed = _RetryCLI("early-reset"), _RetryCLI("early-reset")
    clients = iter((limited, resumed))
    async with (
        manager.AgentsServerManager(None) as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: next(clients)) as backend,
    ):
        install_backend(owner, "claude", backend)
        started = await owner.start("claude:opus/medium", "作業を続ける", str(tmp_path))
        session = owner.sessions[started["session_id"]]
        used = 100
        fetched.clear()
        limited.messages.put_nowait(AssistantMessage("着手済みの作業"))
        limited.messages.put_nowait(_limit("seven_day"))
        limited.messages.put_nowait(
            _retry() if stopped == "retry" else ResultMessage("API Error: 429", is_error=True, api_error_status=429)
        )
        manager_conversation.activate(owner)
        while len(fetched) < 2:
            await asyncio.sleep(0.01)
        assert not resumed.queries and isinstance(session.hold, turn_state.UsageLimitWait), "枠が戻るまでは待ち続ける"
        used = 0
        while not resumed.queries:
            await asyncio.sleep(0.01)
        assert limited.disconnected and "解除を待った" in resumed.queries[0]


async def test_slow_check_does_not_block_and_yields_to_a_newer_state(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """確かめている間は従量課金などへ移さず、その間に待機が変われば回復の結果を捨てる。  pyfltr: allow-comment"""
    limit_policies.use(monkeypatch, "claude", wait="always")
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    release = asyncio.Event()
    calls: list[str] = []

    async def slow(_operation: object, *_args: object) -> bool:
        calls.append("check")
        await release.wait()
        return True

    async def recheck(_session: object) -> None:
        calls.append("payg")

    limited = _RetryCLI("slow-check")
    async with (
        manager.AgentsServerManager(None) as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: limited) as backend,
    ):
        install_backend(owner, "claude", backend)
        started = await owner.start("claude:opus/medium", "作業を続ける", str(tmp_path))
        session = owner.sessions[started["session_id"]]
        limited.messages.put_nowait(AssistantMessage("着手済みの作業"))
        limited.messages.put_nowait(_limit("seven_day"))
        limited.messages.put_nowait(ResultMessage("API Error: 429", is_error=True, api_error_status=429))
        while not isinstance(session.hold, turn_state.UsageLimitWait):
            await asyncio.sleep(0.01)
        await owner._advance_child_session_wait(session)
        assert not calls, "待ち始めた直後は確かめない"
        monkeypatch.setattr("agent_toolkit._agents_server.manager_resume.run_file_operation", slow)
        monkeypatch.setattr(owner, "_recheck_claude_wait", recheck)
        late = turn_state.UsageLimitWait(session.hold.result, session.hold.resume_at, time.time() - 301)
        session.hold_result(late)
        session.claude_payg_check_at = 0.0
        for _ in range(3):
            await owner._advance_child_session_wait(session)
            await asyncio.sleep(0)
        assert calls == ["check"]
        newer = turn_state.UsageLimitWait(late.result, late.resume_at)
        session.hold_result(newer)
        release.set()
        _, check = owner._recovery_checks[session.session_id]
        await check
        assert session.hold is newer
        await owner._advance_child_session_wait(session)
        assert calls == ["check", "payg"], "確かめ終わったら、ほかの続け方も今までどおり確かめる"


@pytest.mark.parametrize(("age", "fetches"), [(100, 0), (200, 1)])
async def test_recovery_check_refetches_only_old_observations(
    age: float, fetches: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched: list[str] = []
    monkeypatch.setattr(launch_admission, "_refresh_claude_quota", lambda role: bool(fetched.append(role)) or True)
    monkeypatch.setattr(resume_waits, "usage_recovered", lambda *_args: False)
    monkeypatch.setattr(resume_waits, "usage_observed_at", lambda _limit: time.time() - age)
    assert not launch_admission.claude_usage_recovered("seven_day", 0.0, "execute")
    assert fetched == ["delegate"] * fetches
    assert launch_refresh.LAUNCH_RETRY_SECONDS < resume_waits.RECOVERY_CHECK_SECONDS, "取得に失敗した次の点検では取り直せる"
