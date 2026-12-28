from __future__ import annotations

import datetime
import time
from typing import Any

import pytest

from agent_toolkit._atk import codex_global_resets, config, config_settings
from agent_toolkit._atk.loop import surplus
from agent_toolkit._common import antigravity_cli, usage_observation, usage_settings
from agent_toolkit._plan import selection as plan_selection

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_WEEK = 7 * 86400
_ACCOUNTS = {"claude": "fixture", "codex": "fixture", "agy": antigravity_cli.USAGE_ACCOUNT}


def _observe(engine: str, window_id: str, percent: float, *, elapsed: float = 0.5, **fields: Any) -> None:
    now = time.time()
    window = usage_observation.QuotaWindow(
        engine, _ACCOUNTS[engine], window_id, percent, now + _WEEK * (1 - elapsed), now, duration_seconds=_WEEK, **fields
    )
    usage_observation.observe([window])


def _found() -> dict[str, int]:
    return {item.engine: item.percent for item in surplus.find("sup", idle=True)}


@pytest.fixture(autouse=True)
def _candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    usage_settings.record_metadata("claude", {"account": "fixture", "contract": "team"})
    candidates = [("claude", "opus", "medium"), ("agy", "gemini-4-neon", "medium"), ("agy", "claude-opus-5-5", "medium")]
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_k: candidates)


@pytest.mark.parametrize(
    ("percent", "elapsed", "forecast"),
    [(43, 0.5, 86), (0, 0.5, 0), (48, 0.5, None), (60, 0.5, None), (0.1, 0.001, None)],
    ids=["left_over", "unused", "nearly_used_up", "running_out", "just_reset"],
)
def test_claude_is_surplus_only_when_quota_will_be_left_at_the_reset(
    percent: float, elapsed: float, forecast: int | None
) -> None:
    assert not _found()
    _observe("claude", "weekly_all", percent, elapsed=elapsed, contract="team")
    assert _found() == ({} if forecast is None else {"claude": forecast})


def test_an_exhausted_agy_group_does_not_hide_the_other_group() -> None:
    _observe("agy", "3p-weekly", 100, group="claude-opus-5-5,claude-sonnet-5-5")
    assert not _found()
    _observe("agy", "gemini-weekly", 10, group="gemini-neon,gemini-helium")
    assert _found() == {"agy": 20}
    config_settings.save_config({"gemini_credits_api_key": "fixture-key"})
    assert _found() == {"agy": 20}, "クレジットの鍵がある場所でも、枠の余りを知らせる"


def test_status_shows_the_running_improvement_work_or_why_it_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    assert surplus.status_lines("sup", idle=True) == ["余る見込みの枠: なし"]
    _observe("claude", "weekly_all", 43, contract="team")
    monkeypatch.setattr(surplus.agents_db, "working_environment", lambda *_args: ["claude:subscription", "claude:payg"])
    [_, line] = surplus.status_lines("sup", idle=True)
    assert "約86%の見込み" in line and "担当は1人" in line

    def refuse(_supervisor: str, *, idle: bool) -> None:
        raise OSError("読めない")

    monkeypatch.setattr(surplus, "find", refuse)
    [line] = surplus.status_lines("sup", idle=True)
    assert "確かめられない" in line


def _codex(
    monkeypatch: pytest.MonkeyPatch, *, probability: float | None = 0.82, generated_hours_ago: float = 0, percent: float = 27
) -> None:
    usage_settings.record_metadata("codex", {"account": "fixture", "contract": "pro"})
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_k: [("codex", "gpt-6.3-astra", "medium")])
    _observe("codex", "codex:primary", percent, elapsed=0.1, contract="pro")
    generated = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=generated_hours_ago)
    forecast = {"generated_at": generated.isoformat(), "next_24_hours": {"probability": probability}}
    monkeypatch.setattr(codex_global_resets, "read", lambda **_options: None if probability is None else forecast)


def test_codex_is_used_before_a_likely_global_reset_even_while_ordinary_work_remains(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plan_selection, "host_lane_cap", lambda: 6)
    _codex(monkeypatch)
    for idle in (True, False):
        [found] = surplus.find("sup", idle=idle)
        assert (found.engine, found.running, found.needed, found.short) == ("codex", 0, 6, True)
    for line in (found.line, surplus.status_lines("sup", idle=False)[-1]):
        assert "残り73%" in line and "リセット権の配布" in line and "82%" in line
        assert "枠が戻る確率の上限" in line and "要るのは6人" in line
    assert "6人になるまで" in found.line and "--subscription-only codex" in found.line


@pytest.mark.parametrize(
    "changes",
    [{"probability": 0.23}, {"probability": 0.59}, {"probability": None}, {"generated_hours_ago": 25}],
    ids=["daily_resets", "unlikely", "unavailable", "outdated"],
)
def test_idle_codex_uses_the_remaining_quota_even_when_projected_to_run_out(
    changes: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plan_selection, "host_lane_cap", lambda: 6)
    _codex(monkeypatch, percent=11, **changes)
    [found] = surplus.find("sup", idle=True)
    assert found.needed == 6 and "残り89%" in found.line and "--subscription-only codex" in found.line
    assert not surplus.find("sup", idle=False)


@pytest.mark.parametrize("percent", [95, 96, 100])
def test_codex_leaves_five_percent_even_before_a_likely_reset(percent: int, monkeypatch: pytest.MonkeyPatch) -> None:
    _codex(monkeypatch, percent=percent)
    assert not surplus.find("sup", idle=True) and not surplus.find("sup", idle=False)


def test_a_low_projection_does_not_override_ordinary_work(monkeypatch: pytest.MonkeyPatch) -> None:
    _codex(monkeypatch, probability=0.1, percent=1)
    assert [item.percent for item in surplus.find("sup", idle=True)] == [1]
    assert not surplus.find("sup", idle=False)
