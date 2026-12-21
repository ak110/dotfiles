from __future__ import annotations

from typing import assert_type

import pytest

from agent_toolkit._common import claude_quota_guard, claude_usage_limit, usage_forecast

WEEK = usage_forecast.WEEK_SECONDS


def test_forecast_sufficient_and_exhausted() -> None:
    reset = 1_700_000_000.0 + WEEK
    start = reset - WEEK
    half_elapsed = start + WEEK * 0.5
    sufficient = usage_forecast.forecast(
        {"used_percent": 30, "resets_at": reset, "duration_seconds": WEEK, "observed_at": half_elapsed},
        now=half_elapsed,
    )
    assert sufficient.kind == "sufficient"
    assert_type(sufficient.percent, int)
    assert sufficient.percent == 60

    exhausted = usage_forecast.forecast(
        {"used_percent": 75, "resets_at": reset, "duration_seconds": WEEK, "observed_at": half_elapsed},
        now=half_elapsed,
    )
    assert exhausted.kind == "exhausted"
    assert_type(exhausted.at, float)
    assert exhausted.at < reset


def test_forecast_reached_expired_zero_early_missing() -> None:
    now = 1_700_000_000.0
    assert usage_forecast.forecast({"rejected": True}, now=now).kind == "reached"
    assert (
        usage_forecast.forecast({"used_percent": 100, "resets_at": now + 100, "duration_seconds": WEEK}, now=now).kind
        == "reached"
    )
    assert (
        usage_forecast.forecast({"used_percent": 50, "resets_at": now - 10, "duration_seconds": WEEK}, now=now).kind
        == "expired"
    )
    assert (
        usage_forecast.forecast(
            {"used_percent": 100, "rejected": True, "resets_at": now - 10, "duration_seconds": WEEK}, now=now
        ).kind
        == "expired"
    )
    assert (
        usage_forecast.forecast({"used_percent": 0, "resets_at": now + 100, "duration_seconds": WEEK}, now=now).kind == "zero"
    )
    assert (
        usage_forecast.forecast({"used_percent": None, "resets_at": now + 100, "duration_seconds": WEEK}, now=now).kind
        == "missing"
    )

    reset = now + WEEK
    very_early = reset - WEEK + 60
    assert (
        usage_forecast.forecast(
            {"used_percent": 10, "resets_at": reset, "duration_seconds": WEEK, "observed_at": very_early},
            now=very_early,
        ).kind
        == "early"
    )


def test_is_high_utilization_respects_threshold_and_expiry() -> None:
    now = 1_700_000_000.0
    assert not usage_forecast.is_high_utilization(None, now=now)
    assert not usage_forecast.is_high_utilization({"used_percent": 89.9, "resets_at": now + 3600}, now=now)
    assert usage_forecast.is_high_utilization({"used_percent": 90.0, "resets_at": now + 3600}, now=now)
    assert usage_forecast.is_high_utilization({"used_percent": 10.0, "rejected": True, "resets_at": now + 3600}, now=now)
    assert not usage_forecast.is_high_utilization({"used_percent": 95.0, "resets_at": now - 1}, now=now)


# euryaleの観測（2026-12-08 22:25 JST）。最新の週次の窓が`seven_day`で使用率と期間を欠く。  pyfltr: allow-comment
# 使用率は`weekly_all`から補われる。  pyfltr: allow-comment
_EURYALE_RESET = 1797094800.0
_EURYALE_NOW = 1796736300.0


def _claude_window(window_id: str, used_percent: float | None, observed_at: float, **extra: object) -> dict[str, object]:
    return {
        "engine": "claude",
        "account": "acct",
        "window_id": window_id,
        "scope": "all",
        "used_percent": used_percent,
        "resets_at": _EURYALE_RESET,
        "duration_seconds": None,
        "observed_at": observed_at,
        **extra,
    }


_EURYALE_WINDOWS = [
    _claude_window("weekly_all", 51.0, 1796736043.8),
    _claude_window("weekly_scoped", 10.0, 1796736043.8, scope="model:sonnet"),
    _claude_window("seven_day", None, 1796736211.6),
    _claude_window("seven_day_overage_included", None, 1796736211.6),
]


def _guard_status(monkeypatch: pytest.MonkeyPatch, windows: list[dict[str, object]]) -> claude_quota_guard.GuardStatus:
    monkeypatch.setattr(claude_quota_guard.usage_settings, "read_metadata", lambda _engine: {"account": "acct"})
    monkeypatch.setattr(claude_quota_guard.usage_observation, "latest_windows", lambda _engine, _account: windows)
    # 止めるかは起動の判定が渡す。ここでは起動の判定が使う週次枠の評価をそのまま渡す。  pyfltr: allow-comment
    window, prediction = claude_quota_guard.observed(now=_EURYALE_NOW)
    decision = claude_quota_guard.evaluate(prediction, window=window)
    blocked = claude_quota_guard.blocks_new_work(decision, payg_available=False)
    return claude_quota_guard.status(enabled=True, blocked=blocked, now=_EURYALE_NOW)


@pytest.mark.parametrize(
    ("used", "reset", "kind", "message", "projected"),
    [
        (100, 100, "reached", "上限に到達", None),
        (
            75,
            100,
            "exhausted",
            (
                "次回リセットより前に上限に達する見込み（"
                f"{usage_forecast.display_time.format_display_time(_EURYALE_NOW + 100 / 3, weekday=True)}）"
            ),
            None,
        ),
        (30, 100, "sufficient", "リセットまでもつ見込み（リセット時点で約60%）", 60),
        (0, 100, "zero", "使用率0%", None),
        (10, 199, "early", "経過が短いため見込み不明", None),
        (100, 0, "expired", "リセット済み", None),
        (None, 100, "missing", "見込み不明", None),
    ],
)
def test_forecast_status(
    monkeypatch: pytest.MonkeyPatch, used: int | None, reset: int, kind: str, message: str, projected: int | None
) -> None:
    window = _claude_window("weekly_all", used, _EURYALE_NOW, resets_at=_EURYALE_NOW + reset, duration_seconds=200)
    status = _guard_status(monkeypatch, [window])
    assert status["forecast_kind"] == kind
    assert status["forecast"] == message
    assert status["projected_percent"] == projected


def test_weekly_guard_forecasts_from_seven_day_window_without_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    """最新が期間`null`の`seven_day`でも、保護は週次枠の行と同じ見込みを得て委譲を止める。  pyfltr: allow-comment"""
    status = _guard_status(monkeypatch, _EURYALE_WINDOWS)

    assert status["forecast_kind"] == "exhausted"
    assert status["used_percent"] == 51.0
    assert status["blocked"] is True


def test_weekly_guard_keeps_the_forecast_when_weekly_all_is_latest(monkeypatch: pytest.MonkeyPatch) -> None:
    """最新が`weekly_all`の観測（circeの組み合わせ）では、修正の前後で見込みと判定が変わらない。  pyfltr: allow-comment"""
    windows = [{**window, "duration_seconds": None} for window in _EURYALE_WINDOWS if window["window_id"] == "weekly_all"]
    status = _guard_status(monkeypatch, windows)

    assert status["forecast_kind"] == "exhausted"
    assert status["blocked"] is True


def test_weekly_guard_does_not_block_without_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    status = _guard_status(monkeypatch, [])

    assert status["forecast_kind"] == "missing"
    assert status["blocked"] is False


def test_five_hour_window_without_duration_has_a_forecast() -> None:
    """最新が期間`null`の`session`でも、5時間枠の見込みが`missing`にならない。  pyfltr: allow-comment"""
    reset = _EURYALE_NOW + 3600
    windows = [
        {**_claude_window("five_hour", 40.0, _EURYALE_NOW - 60), "resets_at": reset},
        {**_claude_window("session", 40.0, _EURYALE_NOW), "resets_at": reset},
    ]

    window = usage_forecast.claude_five_hour_window({"windows": windows}, {"account": "acct"})

    assert window is not None
    assert window["window_id"] == "session"
    assert window["duration_seconds"] == claude_usage_limit.FIVE_HOUR_SECONDS
    assert usage_forecast.forecast(window, now=_EURYALE_NOW).kind not in {"missing", "early"}


@pytest.mark.parametrize(
    ("window_id", "expected"),
    [
        ("seven_day", WEEK),
        ("weekly_all", WEEK),
        ("seven_day_opus", WEEK),
        ("weekly_scoped", WEEK),
        ("five_hour", claude_usage_limit.FIVE_HOUR_SECONDS),
        ("session", claude_usage_limit.FIVE_HOUR_SECONDS),
        ("codex_weekly", WEEK),
        ("seven_day_overage_included", None),
        (None, None),
    ],
)
def test_window_duration_seconds_follows_the_window_kind(window_id: str | None, expected: int | None) -> None:
    assert usage_forecast.window_duration_seconds(window_id) == expected


@pytest.mark.parametrize(
    ("window_id", "expected"),
    [
        ("seven_day", WEEK),
        ("weekly_scoped", WEEK),
        ("session", claude_usage_limit.FIVE_HOUR_SECONDS),
        ("weekly_new_kind", None),
        ("five_hour_extra", None),
        (None, None),
    ],
)
def test_known_window_duration_seconds_leaves_unknown_kinds_unknown(window_id: str | None, expected: int | None) -> None:
    assert usage_forecast.known_window_duration_seconds(window_id) == expected


@pytest.mark.parametrize(
    ("used", "expected_reason", "projection_label"),
    [(50.0, "pace", "上限に達する見込み"), (99.0, "pace", "上限に達する見込み")],
)
def test_block_message_explains_the_projection_without_changing_the_decision(used, expected_reason, projection_label):
    now = 2_000_000_000.0
    window = {"used_percent": used, "observed_at": now, "resets_at": now + 3 * 86400}
    prediction = usage_forecast.LimitTime("exhausted", at=now + 3600)
    decision = claude_quota_guard.evaluate(prediction, window=window)
    assert decision.blocked and decision.reason == expected_reason

    reason = claude_quota_guard.format_block_reason(window, prediction, decision)
    assert reason.startswith(claude_quota_guard.REASON_PREFIX)
    assert projection_label in reason and "見込みに使った消費速度が続く場合" in reason
    assert decision == claude_quota_guard.evaluate(prediction, window=window)
