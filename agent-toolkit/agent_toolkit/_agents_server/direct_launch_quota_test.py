from __future__ import annotations

import time

import pytest

from agent_toolkit._agents_server import backends, codex_weekly_reserve, direct_launch_quota, manager_start
from agent_toolkit._atk import usage_refresh
from agent_toolkit._common import usage_settings

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.usefixtures("subscription_only_backend")
def test_claude_block_uses_the_agents_server_judgement(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 2_000_000_000
    monkeypatch.setattr(usage_refresh.time, "time", lambda: now)
    monkeypatch.setattr(time, "time", lambda: now)
    usage_settings.record_metadata("claude", {"account": "direct-test", "contract": "max"})
    usage_refresh.record_claude_report(
        {
            "rate_limits": {
                "limits": [
                    {"kind": "session", "percent": 10.0, "resets_at": now + 3600},
                    {"kind": "weekly_all", "percent": 100.0, "resets_at": now + 86400},
                ]
            }
        },
        contract="max",
    )
    with pytest.raises(backends.StartCandidateUnavailable):
        manager_start.check_claude_quota("delegate")

    reason = direct_launch_quota.blocked_reason("claude")

    assert reason is not None
    assert "Claude週次枠の保護により" in reason
    assert "次の操作:" in reason
    assert "claude_quota_override" not in reason


def test_claude_unobserved_quota_allows_launch() -> None:
    assert direct_launch_quota.blocked_reason("claude") is None


def test_codex_reserve_block_shows_reason_and_next_action(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str | None] = []

    async def reached(model_type: str | None) -> None:
        calls.append(model_type)
        raise backends.StartCandidateUnavailable(
            "Codexの週次枠の取り置き（合成）", next_action=codex_weekly_reserve.NEXT_ACTION, scope="launch_engine"
        )

    monkeypatch.setattr(codex_weekly_reserve, "check_start", reached)

    reason = direct_launch_quota.blocked_reason("codex")

    assert calls == ["delegate"]
    assert reason == f"Codexの週次枠の取り置き（合成）\n次の操作: {codex_weekly_reserve.NEXT_ACTION}"


def test_unknown_engine_is_rejected() -> None:
    with pytest.raises(ValueError, match="未対応のengine"):
        direct_launch_quota.blocked_reason("other")
