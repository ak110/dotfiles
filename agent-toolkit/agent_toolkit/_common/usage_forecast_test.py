from __future__ import annotations

from agent_toolkit._common import usage_forecast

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
    assert sufficient.percent == 60

    exhausted = usage_forecast.forecast(
        {"used_percent": 75, "resets_at": reset, "duration_seconds": WEEK, "observed_at": half_elapsed},
        now=half_elapsed,
    )
    assert exhausted.kind == "exhausted"
    assert exhausted.at is not None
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
