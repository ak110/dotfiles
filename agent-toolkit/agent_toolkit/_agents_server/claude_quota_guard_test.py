from __future__ import annotations

import time

import pytest

from agent_toolkit._agents_server import backends, manager_start
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk import config_settings, usage_refresh
from agent_toolkit._common import usage_settings

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _record_claude_weekly(
    monkeypatch: pytest.MonkeyPatch,
    *,
    percent: float,
    remaining_seconds: int,
    five_hour_percent: float = 10.0,
) -> None:
    now = 2_000_000_000
    monkeypatch.setattr(usage_refresh.time, "time", lambda: now)
    monkeypatch.setattr(time, "time", lambda: now)
    usage_settings.record_metadata("claude", {"account": "guard-test", "contract": "max"})
    usage_refresh.record_claude_report(
        {
            "rate_limits": {
                "limits": [
                    {"kind": "five_hour", "percent": five_hour_percent, "resets_at": now + 3600},
                    {"kind": "weekly_all", "percent": percent, "resets_at": now + remaining_seconds},
                ]
            }
        },
        contract="max",
    )


@pytest.mark.parametrize(("percent", "remaining_seconds"), [(100.0, 86400), (80.0, 4 * 86400)])
def test_claude_weekly_quota_guard_blocks_exhausted_and_reached(
    monkeypatch: pytest.MonkeyPatch, percent: float, remaining_seconds: int
) -> None:
    _record_claude_weekly(monkeypatch, percent=percent, remaining_seconds=remaining_seconds)
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により") as raised:
        manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access
    next_action = raised.value.next_action or ""
    assert "claude_quota_override" in next_action
    assert "claude_worker_quota_guard" not in next_action


def test_claude_weekly_quota_guard_allows_override(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=85.0, remaining_seconds=4 * 86400)
    token = manager_start.CLAUDE_QUOTA_OVERRIDE.set("緊急の不具合修正")
    try:
        manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access
    finally:
        manager_start.CLAUDE_QUOTA_OVERRIDE.reset(token)


def test_claude_weekly_quota_guard_ignores_retired_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    _record_claude_weekly(monkeypatch, percent=85.0, remaining_seconds=4 * 86400)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", "false")
    config_settings.save_config({"claude_worker_quota_guard": "false"})
    with pytest.raises(backends.StartCandidateUnavailable, match="Claude週次枠の保護により"):
        manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access


def test_claude_weekly_quota_guard_allows_credits_and_safe_or_unobserved_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access

    _record_claude_weekly(monkeypatch, percent=20.0, remaining_seconds=2 * 86400, five_hour_percent=95.0)
    manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access

    _record_claude_weekly(monkeypatch, percent=95.0, remaining_seconds=4 * 86400)
    atk_config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=credits-test\n"})
    manager_start._check_claude_weekly_quota("execute")  # pylint: disable=protected-access
