"""Claude週次枠の保護の判定（取り置かず、続ける手段がない時だけ新しい作業を後回しにする）。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import zoneinfo

import pytest

from agent_toolkit._agents_server import backends, configured_model, manager_start, manager_start_lifecycle
from agent_toolkit._agents_server.claude_quota_guard_test import _record_claude_weekly
from agent_toolkit._atk import claude_connection
from agent_toolkit._atk import config as atk_config
from agent_toolkit._common import claude_quota_guard, usage_forecast

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")

_JST = zoneinfo.ZoneInfo("Asia/Tokyo")


def _at(text: str) -> float:
    return datetime.datetime.fromisoformat(text).replace(tzinfo=_JST).timestamp()


def _observe(
    monkeypatch: pytest.MonkeyPatch, *, now: str, used: float, resets: str, exhausted: str | None, contract: str = "max"
) -> None:
    current = _at(now)
    window = {"used_percent": used, "resets_at": _at(resets), "observed_at": current, "contract": contract}
    prediction = (
        usage_forecast.LimitTime("exhausted", at=_at(exhausted))
        if exhausted is not None
        else usage_forecast.Sufficient(percent=95)
    )
    monkeypatch.setattr(claude_quota_guard, "observed", lambda **_kwargs: (window, prediction))
    monkeypatch.setattr(claude_quota_guard.time, "time", lambda: current)


def _means(monkeypatch: pytest.MonkeyPatch, *, payg: bool, other_engine: bool) -> None:
    connections = (claude_connection.Connection("subscription"),) + (
        (claude_connection.Connection("payg", "payg.env"),) if payg else ()
    )
    monkeypatch.setattr(claude_connection, "candidates", lambda *_a, **_kw: claude_connection.Candidates(connections))
    candidates = [("claude", "opus[1m]", "medium")] + ([("codex", "gpt-5.5", "medium")] if other_engine else [])
    monkeypatch.setattr(atk_config, "parse_unresolved_model_candidates", lambda *_a, **_kw: candidates)
    monkeypatch.setattr(configured_model, "_engine_pass1_available", lambda engine, _model_type: engine == "codex")


# 2026-12-16 15:09の観測（使用率65%、到達見込み12-18 19:53、次回リセット12-20 02:00）。  pyfltr: allow-comment
def _observe_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _observe(monkeypatch, now="2026-12-16T15:09:00", used=65.0, resets="2026-12-20T02:00:00", exhausted="2026-12-18T19:53:00")


@pytest.mark.parametrize(("payg", "other_engine"), [(True, False), (False, True)])
def test_exhausting_before_reset_does_not_block_while_another_means_remains(monkeypatch, payg, other_engine) -> None:
    _observe_reported(monkeypatch)
    _means(monkeypatch, payg=payg, other_engine=other_engine)
    assert configured_model.claude_quota_block(model_type="execute") is None


def test_without_means_new_work_waits_and_finishing_launches_continue(monkeypatch) -> None:
    _observe_reported(monkeypatch)
    _means(monkeypatch, payg=False, other_engine=False)
    block = configured_model.claude_quota_block(model_type="execute")
    assert block is not None and block[2].reason == "pace"
    # オーケストレーター・監査役・公開担当・実行レビューを役割名で区別せず、仕上げる起動の印だけで通す。  pyfltr: allow-comment
    assert configured_model.claude_quota_block(model_type="orchestrate", finishing=True) is None
    with manager_start_lifecycle.FINISHING_LAUNCH.set(True):
        assert configured_model.claude_quota_block(model_type="review_fast") is None
    with manager_start_lifecycle.CLAUDE_QUOTA_OVERRIDE.set("公開担当の子の実行レビュー"):
        assert configured_model.claude_quota_block(model_type="review") is None


@pytest.mark.parametrize(("payg", "other_engine"), [(True, True), (False, False)])
def test_exhausting_after_reset_never_blocks(monkeypatch, payg, other_engine) -> None:
    _observe(monkeypatch, now="2026-12-19T20:00:00", used=70.0, resets="2026-12-20T02:00:00", exhausted=None)
    _means(monkeypatch, payg=payg, other_engine=other_engine)
    assert configured_model.claude_quota_block(model_type="execute") is None
    _observe(monkeypatch, now="2026-12-19T20:00:00", used=70.0, resets="2026-12-20T02:00:00", exhausted="2026-12-20T03:00:00")
    assert configured_model.claude_quota_block(model_type="execute") is None


def test_five_hour_contract_does_not_reserve_the_weekly_window(monkeypatch) -> None:
    _observe(
        monkeypatch,
        now="2026-12-18T02:00:00",
        used=40.0,
        resets="2026-12-20T02:00:00",
        exhausted="2026-12-19T02:00:00",
        contract="team",
    )
    _means(monkeypatch, payg=True, other_engine=False)
    assert configured_model.claude_quota_block(model_type="execute") is None


def test_reached_blocks_even_finishing_launches(monkeypatch) -> None:
    _observe(monkeypatch, now="2026-12-18T02:00:00", used=100.0, resets="2026-12-20T02:00:00", exhausted=None)
    monkeypatch.setattr(
        claude_quota_guard,
        "observed",
        lambda **_kwargs: (
            {"used_percent": 100.0, "resets_at": _at("2026-12-20T02:00:00"), "observed_at": _at("2026-12-18T02:00:00")},
            usage_forecast.LimitTime("reached", at=_at("2026-12-18T02:00:00")),
        ),
    )
    _means(monkeypatch, payg=True, other_engine=True)
    block = configured_model.claude_quota_block(model_type="execute", finishing=True)
    assert block is not None and block[2].reason == "reached"


def test_start_refusal_tells_new_work_to_wait_and_finishing_work_to_pass_the_reason(monkeypatch) -> None:
    # 週の30%経過で使用率60%は、直近の速度でリセットより前に尽きる。  pyfltr: allow-comment
    _record_claude_weekly(monkeypatch, percent=60.0, remaining_seconds=round(0.70 * 7 * 86400))
    _means(monkeypatch, payg=False, other_engine=False)
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により") as caught:
        manager_start.check_claude_quota("execute")
    next_action = caught.value.next_action or ""
    assert "claude_quota_override" in next_action and "新しい作業" in next_action
    assert "claude_weekly_reserve" not in next_action
    with manager_start_lifecycle.CLAUDE_QUOTA_OVERRIDE.set("着手済みの差分の実行レビュー"):
        manager_start.check_claude_quota("execute")


@pytest.mark.asyncio
@pytest.mark.parametrize("launcher", ["parent-session", None])
async def test_launch_from_a_running_session_is_finishing_work(tmp_path, monkeypatch, launcher) -> None:
    from agent_toolkit._agents_server import session_errors
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    _record_claude_weekly(monkeypatch, percent=60.0, remaining_seconds=round(0.70 * 7 * 86400))
    _means(monkeypatch, payg=False, other_engine=False)
    async with _manager_with_fake("claude") as (manager, backend):
        monkeypatch.setattr(manager, "launcher_session_id", lambda: launcher)
        if launcher is None:
            with pytest.raises(session_errors.ActionableRuntimeError, match="Claude週次枠の保護"):
                await manager.start("execute", "作業", str(tmp_path))
            assert not backend.start_calls
        else:
            await manager.start("execute", "作業", str(tmp_path))
            assert backend.start_calls
