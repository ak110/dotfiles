from __future__ import annotations

import dataclasses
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
    return {item.engine: item.percent for item in surplus.find("sup")}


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
    assert surplus.status_lines("sup") == ["余る見込みの枠: なし"]
    _observe("claude", "weekly_all", 43, contract="team")
    monkeypatch.setattr(surplus.agents_db, "working_environment", lambda *_args: ["claude:subscription", "claude:payg"])
    [_, line] = surplus.status_lines("sup")
    assert "約86%の見込み" in line and "担当は1人" in line

    def refuse(_supervisor: str) -> None:
        raise OSError("読めない")

    monkeypatch.setattr(surplus, "find", refuse)
    [line] = surplus.status_lines("sup")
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
    _codex(monkeypatch)
    for idle in (True, False):
        [found] = surplus.find("sup", idle=idle)
        assert (found.engine, found.running, found.needed, found.short) == ("codex", 0, surplus.TARGET, True)
    for line in (found.line, surplus.status_lines("sup")[-1]):
        assert "残り73%" in line and "リセット権の配布" in line and "82%" in line
        assert "枠が戻る確率の上限" in line and "要るのは4人" in line
    assert "4人以上になるまで" in found.line and "--subscription-only codex" in found.line


@pytest.mark.parametrize(
    "changes",
    [{"probability": 0.59}, {"probability": None}, {"generated_hours_ago": 25}, {"percent": 100}, {"percent": 96}],
    ids=["unlikely", "unavailable", "outdated", "used_up", "nearly_used_up"],
)
def test_codex_is_judged_only_by_its_own_reset_without_a_likely_global_reset(
    changes: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _codex(monkeypatch, **changes)
    assert not surplus.find("sup") and not surplus.find("sup", idle=False)


def test_an_ordinary_surplus_is_not_used_while_ordinary_work_remains(monkeypatch: pytest.MonkeyPatch) -> None:
    _codex(monkeypatch, probability=0.1, percent=1)
    assert [item.global_reset for item in surplus.find("sup")] == [None]
    assert not surplus.find("sup", idle=False)


@pytest.mark.parametrize(("used_per_hour", "needed"), [(1.0, 4), (0.5, 7), (0.1, 8)], ids=["fast", "slow", "over_the_limit"])
def test_needed_agents_follow_how_fast_one_agent_used_the_quota(
    used_per_hour: float, needed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plan_selection, "host_lane_cap", lambda: 8)
    now = time.time()
    worked = [(now - 12 * 3600, now - 2 * 3600)]
    monkeypatch.setattr(surplus.agents_db, "working_spans", lambda *_args: worked)
    window = usage_observation.QuotaWindow(
        "codex", "fixture", "codex:primary", 0, now + _WEEK * 0.9, now, duration_seconds=_WEEK, contract="pro"
    )
    usage_observation.observe(
        [
            dataclasses.replace(window, observed_at=now - hours * 3600, used_percent=percent)
            for hours, percent in ((13, 5), (11, 5 + used_per_hour * 5), (3, 5 + used_per_hour * 10), (1, 27))
        ]
    )
    _codex(monkeypatch)
    [found] = surplus.find("sup")
    assert found.needed == needed, "担当が働いていない間に増えた使用率は、速さに数えない"
