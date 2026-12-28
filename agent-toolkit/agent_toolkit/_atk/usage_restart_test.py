from __future__ import annotations

import dataclasses
import datetime

import pytest

from agent_toolkit._atk import usage_materials
from agent_toolkit._common import antigravity_cli, claude_quota_guard, usage_forecast, usage_observation, usage_settings
from agent_toolkit._testing.usage_restart_support import JST, RESTARTED, WEEK, restarted_windows

_RESET = datetime.datetime(2026, 12, 30, 8, 17, tzinfo=JST).timestamp()


def _agy(stamp: float, used: float, reset: float = _RESET) -> usage_observation.QuotaWindow:
    return usage_observation.QuotaWindow(
        "agy", antigravity_cli.USAGE_ACCOUNT, "gemini-weekly", used, reset, stamp, duration_seconds=WEEK
    )


@pytest.mark.parametrize("case", RESTARTED)
def test_restarted_window_forecasts_from_the_observed_restart(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    windows, now, expected = restarted_windows(case)
    monkeypatch.setattr(usage_observation.time, "time", lambda: now)
    usage_observation.observe(windows)

    for (window,) in (
        usage_observation.snapshot()["windows"],
        usage_observation.latest_windows(windows[0].engine, windows[0].account),
    ):
        assert window["started_at"] == windows[1].observed_at
        window = {**window, "duration_seconds": WEEK}
        assert usage_forecast.forecast(window, now) == usage_forecast.Sufficient(expected)
        plain = {key: value for key, value in window.items() if key != "started_at"}
        assert usage_forecast.forecast(plain, now) != usage_forecast.Sufficient(expected)


def test_forecast_right_after_a_restart_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    windows, now, _expected = restarted_windows("circe-claude")
    monkeypatch.setattr(usage_observation.time, "time", lambda: now)
    soon = windows[1].observed_at + 600
    usage_observation.observe([*windows[:2], dataclasses.replace(windows[2], observed_at=soon)])
    window = {**usage_observation.snapshot()["windows"][0], "duration_seconds": WEEK}
    assert usage_forecast.forecast(window, soon).kind == "early"


@pytest.mark.parametrize(
    "readings",
    [
        ((1.88, 0.0), (0.0, 8.0 * 3600 + 960), (1.88, 0.0)),
        ((20.0, 0.0), (0.0, 8.0 * 3600 + 960), (20.0, 0.0)),
        ((1.0, 0.0), (0.46, 0.0), (1.0, 0.0)),
        ((99.0, -WEEK), (2.0, 0.0), (5.0, 0.0)),
    ],
    ids=["別のリセット予定が一時的に届く", "使用率が大きい時に別の予定が届く", "読み取りの揺れ", "通常のリセット"],
)
def test_other_drops_keep_the_scheduled_start(
    monkeypatch: pytest.MonkeyPatch, readings: tuple[tuple[float, float], ...]
) -> None:
    now = _RESET - WEEK / 2
    monkeypatch.setattr(usage_observation.time, "time", lambda: now)
    usage_observation.observe(
        [_agy(now - 600 + 300 * step, used, _RESET + moved) for step, (used, moved) in enumerate(readings)]
    )
    (window,) = usage_observation.snapshot()["windows"]
    assert "started_at" not in window
    assert usage_forecast.window_start(window) == _RESET - WEEK


def test_restart_seen_under_one_name_applies_to_the_other_name(monkeypatch: pytest.MonkeyPatch) -> None:
    windows, now, _expected = restarted_windows("circe-claude")
    monkeypatch.setattr(usage_observation.time, "time", lambda: now)
    event = dataclasses.replace(windows[2], window_id="seven_day", used_percent=None)
    usage_observation.observe([*windows[:2], event])
    window = usage_forecast.claude_weekly_window(usage_observation.snapshot(), {"account": windows[0].account})
    assert window is not None
    assert window["window_id"] == "seven_day"
    assert window.get("started_at") == windows[1].observed_at


def test_guard_release_and_allocation_pace_start_at_the_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    windows, now, _expected = restarted_windows("circe-claude")
    start, reset = windows[1].observed_at, windows[1].resets_at
    assert reset is not None
    monkeypatch.setattr(usage_observation.time, "time", lambda: now)
    usage_observation.observe([*windows[:2], dataclasses.replace(windows[2], used_percent=80.0)])
    usage_settings.record_metadata("claude", {"account": windows[0].account})

    window, _prediction = claude_quota_guard.observed(now=now)
    assert window is not None
    assert claude_quota_guard.released_at(window, now=now) == pytest.approx(start + 0.8 * (reset - start))
    (material,) = usage_materials._window_materials(now).values()  # noqa: SLF001
    assert material.pace == pytest.approx(80 - 100 * (now - start) / (reset - start))


def _weekly(stamp: float, used: float, reset: float, **changes: str) -> usage_observation.QuotaWindow:
    window = usage_observation.QuotaWindow("claude", "example", "weekly_all", used, reset, stamp, contract="max")
    return dataclasses.replace(window, **changes)


@pytest.mark.parametrize("repeated", [False, True])
def test_gap_in_observations_starts_at_the_last_reading_before_the_restart(
    monkeypatch: pytest.MonkeyPatch, repeated: bool
) -> None:
    now = _RESET // 1800 * 1800
    reset = now + 3 * 86400
    monkeypatch.setattr(usage_observation.time, "time", lambda: now)
    last_before = now - 49 * 3600
    before = [_weekly(last_before - 1200, 99, reset)] if repeated else []
    usage_observation.observe(
        [*before, _weekly(last_before, 99, reset), _weekly(now - 7200, 19, reset), _weekly(now, 20, reset)]
    )
    usage_settings.record_metadata("claude", {"account": "example"})

    window, prediction = claude_quota_guard.observed(now=now)
    assert window is not None
    assert window.get("started_at") == last_before
    assert prediction == usage_forecast.Sufficient(49)
    assert not claude_quota_guard.evaluate(prediction, window=window, now=now).blocked


def test_restart_of_the_shared_week_applies_only_to_its_model_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    now = _RESET
    start, reset = now - 86400, now + 2 * 86400
    monkeypatch.setattr(usage_observation.time, "time", lambda: now)
    readings = ((start - 600, 99, 0), (start, 0, 0), (now, 20, 40))
    others = {
        "fable": {"window_id": "weekly_scoped", "scope": '{"model": {"display_name": "Fable"}, "surface": null}'},
        "five-hour": {"window_id": "session"},
        "codex": {"engine": "codex", "window_id": "codex:primary"},
        "other-account": {"account": "other", "window_id": "weekly_scoped", "scope": "model:opus"},
    }
    for stamp, shared, used in readings:
        usage_observation.observe(
            [_weekly(stamp, shared, reset), *(_weekly(stamp, used, reset, **changes) for changes in others.values())]
        )
    windows = usage_observation.snapshot()["windows"]
    assert {(window["engine"], window["account"], window["window_id"]): window.get("started_at") for window in windows} == {
        ("claude", "example", "weekly_all"): start,
        ("claude", "example", "weekly_scoped"): start,
        ("claude", "example", "session"): None,
        ("codex", "example", "codex:primary"): None,
        ("claude", "other", "weekly_scoped"): None,
    }


def test_expired_window_has_no_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    windows, now, _expected = restarted_windows("circe-claude")
    monkeypatch.setattr(usage_observation.time, "time", lambda: now)
    usage_observation.observe(windows)
    assert windows[0].resets_at is not None
    after = windows[0].resets_at + 1
    monkeypatch.setattr(usage_observation.time, "time", lambda: after)
    assert "started_at" not in usage_observation.snapshot()["windows"][0]
