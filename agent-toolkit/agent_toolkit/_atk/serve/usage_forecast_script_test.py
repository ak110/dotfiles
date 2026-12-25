from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._atk import antigravity_usage, config_usage, usage_refresh
from agent_toolkit._atk.serve import assets
from agent_toolkit._common import usage_forecast, usage_observation, usage_settings
from agent_toolkit._testing.config_support import _isolate_platformdirs, _main
from agent_toolkit._testing.serve_support import _module_body, run_node
from agent_toolkit._testing.usage_restart_support import RESTARTED, restarted_windows

__all__ = ["_isolate_platformdirs"]

_NOW = 1_800_000_000.0
_WEEK = usage_forecast.WEEK_SECONDS


def _window(**changes: object) -> dict[str, Any]:
    base = {"used_percent": 50, "resets_at": _NOW + _WEEK / 2, "duration_seconds": _WEEK, "observed_at": _NOW}
    return {**base, **changes}


_WINDOWS: dict[str, dict[str, Any]] = {
    "expired-at-limit": _window(used_percent=100, resets_at=_NOW - 1),
    "expired-rejected": _window(rejected=True, resets_at=_NOW),
    "expired": _window(resets_at=_NOW - 1),
    "reached": _window(used_percent=100),
    "rejected": _window(used_percent=None, rejected=True),
    "reached-without-reset": _window(used_percent=100, resets_at=None),
    "exhausted": _window(used_percent=80),
    "exactly-at-reset": _window(),
    "sufficient": _window(used_percent=10),
    "sufficient-half": _window(used_percent=20.25),
    "zero": _window(used_percent=0),
    "early": _window(resets_at=_NOW + _WEEK * 0.995),
    "observed-before-start": _window(resets_at=_NOW + _WEEK * 1.1),
    "usage-observed-at": _window(used_percent=30, usage_observed_at=_NOW - 3600),
    "missing-sample": _window(observed_at=None),
    "missing-percent": _window(used_percent=None),
    "missing-reset": _window(resets_at=None),
    "missing-duration": _window(duration_seconds=None, window_id="weekly_all"),
    "restarted": _window(used_percent=20, started_at=_NOW - 86400),
    "restarted-just-now": _window(used_percent=1, started_at=_NOW - 600),
}


def _screen_forecasts(windows: Mapping[str, Mapping[str, Any]], now: float) -> dict[str, Any]:
    script = (
        _module_body(assets.SCRIPTS["usage_display.js"])
        + f"\nconst windows = {json.dumps(windows)};\n"
        + f"const entries = Object.entries(windows).map(([name, window]) => [name, forecast(window, {now})]);\n"
        + "process.stdout.write(JSON.stringify(Object.fromEntries(entries)));\n"
    )
    return run_node(script)


def test_screen_and_server_forecast_the_same_result() -> None:
    server = {name: dataclasses.asdict(usage_forecast.forecast(window, _NOW)) for name, window in _WINDOWS.items()}
    assert _screen_forecasts(_WINDOWS, _NOW) == server
    assert {name: result["kind"] for name, result in server.items() if name.startswith("expired")} == {
        "expired-at-limit": "expired",
        "expired-rejected": "expired",
        "expired": "expired",
    }
    assert {result["kind"] for result in server.values()} == {
        "reached",
        "exhausted",
        "sufficient",
        "early",
        "expired",
        "missing",
        "zero",
    }


@pytest.mark.parametrize("case", RESTARTED)
def test_screen_and_cli_forecast_a_restarted_window_alike(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    windows, now, expected = restarted_windows(case)
    latest = windows[-1]
    monkeypatch.setattr(usage_observation.time, "time", lambda: now)
    usage_observation.observe(windows)
    if latest.engine == "claude":
        usage_settings.record_metadata("claude", {"account": latest.account, "contract": latest.contract})
        (shown,) = config_usage.usage_display_snapshot(usage_observation.snapshot(include_history=True), {})["windows"]
    else:
        assert latest.used_percent is not None and latest.resets_at is not None
        bucket = {
            "id": latest.window_id,
            "name": "Weekly Limit Remaining",
            "window": "weekly",
            "remaining_fraction": 1 - latest.used_percent / 100,
            "reset_time": datetime.datetime.fromtimestamp(latest.resets_at, datetime.UTC).isoformat(),
        }
        groups = [{"name": "Gemini Models", "buckets": [bucket]}]
        report = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": groups}}}
        monkeypatch.delenv(usage_refresh.DISABLE_USAGE_REFRESH_ENV, raising=False)
        monkeypatch.setattr(antigravity_usage.shutil, "which", lambda _name: "agy")
        monkeypatch.setattr(
            antigravity_usage.process_tree,
            "run_with_timeout",
            lambda _argv, **_kwargs: SimpleNamespace(returncode=0, stdout=json.dumps(report)),
        )
        (row,) = antigravity_usage.read_antigravity_usage()
        used = 100 * (1 - row["remaining_fraction"])
        shown = {**row, "used_percent": used, "duration_seconds": _WEEK, "observed_at": now}

    assert _screen_forecasts({case: shown}, now) == {case: {"kind": "sufficient", "percent": expected}}
    assert _main(tmp_path, "config", "usage") == 0
    assert f"リセットまでもつ見込み（リセット時点で約{expected}%）" in capsys.readouterr().out


def test_screen_and_cli_warn_about_a_model_window_after_the_shared_week_restarts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shared, now, _expected = restarted_windows("circe-claude")
    monkeypatch.setattr(usage_observation.time, "time", lambda: now)
    scope = '{"model": {"display_name": "Fable"}, "surface": null}'
    model = [
        dataclasses.replace(window, window_id="weekly_scoped", scope=scope, used_percent=used)
        for window, used in zip(shared, (0.0, 0.0, 40.0), strict=True)
    ]
    usage_observation.observe([*shared, *model])
    usage_settings.record_metadata("claude", {"account": shared[0].account, "contract": shared[0].contract})
    shown = config_usage.usage_display_snapshot(usage_observation.snapshot(include_history=True), {})["windows"]
    assert {row["window_id"]: row["started_at"] for row in shown} == dict.fromkeys(
        ("weekly_all", "weekly_scoped"), shared[1].observed_at
    )
    screen = _screen_forecasts({row["window_id"]: row for row in shown}, now)
    assert {name: result["kind"] for name, result in screen.items()} == {
        "weekly_all": "sufficient",
        "weekly_scoped": "exhausted",
    }
    assert _main(tmp_path, "config", "usage") == 0
    (line,) = [line for line in capsys.readouterr().out.splitlines() if "Fable" in line]
    assert "見込み=上限に達する見込み" in line
