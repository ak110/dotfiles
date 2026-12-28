import json
import pathlib
import time
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._atk import (
    antigravity_usage,
    config_resolution,
    config_usage,
    usage_refresh,
)
from agent_toolkit._common import (
    antigravity_cli,
    usage_forecast,
    usage_observation,
    usage_settings,
)
from agent_toolkit._testing.config_support import (
    _isolate_platformdirs,
    _isolate_serve_environment_fixture,
    _main,
)

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]


@pytest.fixture(autouse=True)
def isolated_usage(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_usage.time, "time", lambda: 100.0)
    monkeypatch.setattr(usage_refresh, "ensure_fresh", lambda **_kwargs: None)


@pytest.mark.parametrize(
    ("contract", "session_active", "expected_labels"),
    [
        ("team", True, ["Claude · 週 · 全体", "Claude · 5時間 · 全体", "Claude · 週 · Fable（全体の週の利用枠の内数）"]),
        ("team", False, ["Claude · 週 · 全体", "Claude · 5時間 · 全体", "Claude · 週 · Fable（全体の週の利用枠の内数）"]),
        ("max", None, ["Claude · 週 · 全体", "Claude · 週 · Fable（全体の週の利用枠の内数）"]),
    ],
    ids=["team_session_active", "team_weekly_active", "max"],
)
def test_claude_team_and_max_reports_in_config_usage(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    contract: str,
    session_active: bool | None,
    expected_labels: list[str],
) -> None:
    limits: list[dict[str, object]] = [
        {"kind": "weekly_all", "group": "weekly", "percent": 69, "resets_at": 604800, "is_active": not session_active},
        {
            "kind": "weekly_scoped",
            "group": "weekly",
            "percent": 32,
            "resets_at": 604800,
            "scope": {"model": {"display_name": "Fable"}, "surface": None},
            "is_active": False,
        },
    ]
    if session_active is not None:
        limits.insert(
            0, {"kind": "session", "group": "session", "percent": 58, "resets_at": 18000, "is_active": session_active}
        )
    usage_settings.record_metadata("claude", {"account": "local-claude", "contract": contract})
    usage_refresh.record_claude_report({"rate_limits": {"limits": limits}}, contract=contract)
    assert _main(tmp_path, "config", "usage") == 0
    report = capsys.readouterr().out
    labels = [line.split(": ")[0] for line in report.splitlines() if "観測残量=" in line]
    assert labels == expected_labels
    assert ("Claude · 5時間 · 全体" in labels) is (contract == "team")


def _observe_euryale_ghost_windows(*, fetched: bool = True) -> None:
    usage_settings.record_metadata("claude", {"account": "example-claude", "contract": "max", "account_key": "mail-org"})
    if fetched:
        usage_settings.record_claude_report_fetch("example-claude", 90, [["session", "all"], ["weekly_all", "all"]])
    window = usage_observation.QuotaWindow
    for windows in (
        [window("claude", "example-claude", "seven_day_overage_included", None, 30, 10, contract="max")],
        [window("claude", "example-claude", "seven_day", None, 50, 20, contract="max")],
        [
            window("claude", "example-claude", "session", 28, 160, 90, contract="max"),
            window("claude", "example-claude", "weekly_all", 4, 1000, 90, contract="max"),
        ],
        [window("claude", "example-claude", "seven_day_opus", 70, 900, 95, contract="max")],
    ):
        usage_observation.observe(windows)


@pytest.mark.parametrize("fetched", [True, False])
def test_windows_missing_from_the_latest_claude_report_are_not_displayed(tmp_path, capsys, fetched) -> None:
    _observe_euryale_ghost_windows(fetched=fetched)
    observed = usage_observation.snapshot(include_history=True)
    shown = config_usage.display_windows(config_usage.profile_windows(observed), observed["history"])
    expected = {"session", "weekly_all", "weekly_scoped"} | (set() if fetched else {"seven_day_overage_included"})
    assert {row["window_id"] for row in shown} == expected

    assert _main(tmp_path, "config", "usage") == 0
    report = capsys.readouterr().out
    assert ("追加利用分" in report) is not fetched


def test_switching_accounts_on_one_host_keeps_each_accounts_latest_complete_fetch() -> None:
    _observe_euryale_ghost_windows()
    usage_settings.record_metadata("claude", {"account": "other-claude", "contract": "max", "account_key": "other"})
    usage_settings.record_claude_report_fetch("other-claude", 100, [["weekly_all", "all"]])
    usage_settings.record_metadata("claude", {"account": "example-claude", "contract": "max", "account_key": "mail-org"})
    observed = usage_observation.snapshot(include_history=True)
    shown = config_usage.display_windows(config_usage.profile_windows(observed), observed["history"])
    assert {row["window_id"] for row in shown} == {"session", "weekly_all", "weekly_scoped"}
    display = config_usage.usage_display_snapshot(observed, {})
    assert display["report_fetch"] == {"at": 90, "windows": [["session", "all"], ["weekly_all", "all"]]}


def test_usage_display_snapshot_merges_accounts_without_exposing_identifiers() -> None:
    _observe_euryale_ghost_windows()
    usage_settings.record_metadata("codex", {"account": "chatgpt-account", "contract": "pro"})
    display = config_usage.usage_display_snapshot(usage_observation.snapshot(include_history=True), {})
    keys = display["accounts"]
    assert keys["claude"]["key"] and keys["codex"]["key"]
    assert "mail-org" not in json.dumps(display) and "chatgpt-account" not in json.dumps(display)
    assert "example-claude" not in json.dumps(display)
    assert {row["window_id"] for row in display["windows"] if row["engine"] == "claude"} == {
        "weekly_all",
        "session",
        "weekly_scoped",
    }


def _observe_report_then_value_less_event(
    monkeypatch: pytest.MonkeyPatch, *, percent: float, event_offset: float, rounded: bool
) -> tuple[float, float]:
    reset = 1_796_615_400.0
    report_at, event_at = reset - 3600, reset - 3420
    usage_settings.record_metadata("claude", {"account": "example-claude", "contract": "max"})
    with monkeypatch.context() as patch:
        if not rounded:
            patch.setattr(usage_observation, "claude_reset_at", lambda value: value, raising=False)
        patch.setattr(usage_refresh.time, "time", lambda: report_at)
        usage_refresh.record_claude_report(
            {"rate_limits": {"limits": [{"kind": "session", "percent": percent, "resets_at": reset + 0.228}]}}
        )
        patch.setattr(usage_refresh.time, "time", lambda: event_at)
        usage_refresh.record_claude_event({"rateLimitType": "five_hour", "utilization": None, "resetsAt": reset + event_offset})
    return report_at, event_at


@pytest.mark.parametrize("rounded", [True, False])
@pytest.mark.parametrize(("event_offset", "carried"), [(0.0, True), (18000.0, False)])
def test_value_less_five_hour_event_keeps_the_usage_reading_of_the_same_window(
    monkeypatch: pytest.MonkeyPatch, event_offset: float, carried: bool, rounded: bool
) -> None:
    report_at, event_at = _observe_report_then_value_less_event(
        monkeypatch, percent=46, event_offset=event_offset, rounded=rounded
    )
    expected = (46, report_at) if carried else (None, event_at)
    snapshot = usage_observation.snapshot(include_history=True)
    display = usage_observation.snapshot(include_history="claude_usage")
    assert [row["used_percent"] for row in display["history"]] == [46]
    shown = config_usage.display_windows(config_usage.profile_windows(display), display["history"])
    session = next(row for row in shown if row["window_id"] == "session")
    assert (session["used_percent"], session["usage_observed_at"]) == expected
    assert session["observed_at"] == event_at
    window = usage_forecast.claude_five_hour_window(snapshot, usage_settings.read_metadata("claude"))
    assert window is not None
    assert (window["window_id"], window["used_percent"], window.get("usage_observed_at", event_at)) == ("five_hour", *expected)


def test_value_less_five_hour_event_keeps_a_reached_window_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    _report_at, event_at = _observe_report_then_value_less_event(monkeypatch, percent=100, event_offset=0.0, rounded=True)
    observed = usage_observation.snapshot(include_history=False)
    profile = usage_settings.read_metadata("claude")
    assert config_resolution.claude_cli_subscription_pressure(observed, profile, event_at) == "reached"


_AGY_USAGE = {
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.25,
                            "reset_time": "2026-12-13T06:51:11Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                    "buckets": [
                        {
                            "id": "3p-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0,
                            "reset_time": "2026-12-15T14:15:37Z",
                        },
                        {
                            "id": "3p-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "disabled": True,
                            "remaining_fraction": 1,
                        },
                    ],
                },
            ]
        },
    },
}


def observe_agy_usage(monkeypatch: pytest.MonkeyPatch, report: Mapping[str, Any] = _AGY_USAGE) -> None:
    with monkeypatch.context() as patch:
        patch.delenv(usage_refresh.DISABLE_USAGE_REFRESH_ENV, raising=False)
        patch.setattr(antigravity_usage.shutil, "which", lambda _name: "agy")
        patch.setattr(
            antigravity_usage.process_tree,
            "run_with_timeout",
            lambda _argv, **_kwargs: SimpleNamespace(returncode=0, stdout=json.dumps(report)),
        )
        antigravity_usage.refresh_antigravity()


def test_config_usage_shows_agy_groups_with_remaining_and_reset(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(time, "time", lambda: 1_796_700_000.0)
    observe_agy_usage(monkeypatch)

    assert _main(tmp_path, "config", "usage") == 0

    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("agy · ")]
    assert [line.split("、")[0] for line in lines] == [
        "agy · 週 · Claude and GPT models: 観測残量=0%",
        "agy · 週 · Gemini Models: 観測残量=25%",
        "agy · 5時間 · Claude and GPT models: 観測残量=不明",
    ]
    windows = usage_observation.latest_windows("agy", antigravity_cli.USAGE_ACCOUNT)
    assert {window["window_id"]: window["group"] for window in windows} == {
        "gemini-weekly": "gemini-4-neon,gemini-4-carbon",
        "3p-weekly": "claude-opus-5-5,claude-sonnet-5-5",
        "3p-5h": "claude-opus-5-5,claude-sonnet-5-5",
    }


def test_config_usage_shows_reached_agy_third_party_limit_until_reset(tmp_path, monkeypatch, capsys) -> None:
    now = 1_796_700_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    observe_agy_usage(monkeypatch)
    notice = (
        "5-hour third-party usage limit reached. Switch to Gemini models or wait for your limit to reset. Resets in 2h38m53s."
    )
    antigravity_cli.record_third_party_limit("claude-opus-5-5", notice, now + 9533)
    observe_agy_usage(monkeypatch)

    assert _main(tmp_path, "config", "usage") == 0

    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("agy · 5時間 · third-party上限")]
    assert len(lines) == 1, "`/usage`の取り直しでも上限の枠を消さない"
    assert lines[0].startswith("agy · 5時間 · third-party上限: 観測残量=0%、次回リセット=")
    assert "、見込み=上限に到達、" in lines[0]
    windows = {window["window_id"]: window for window in usage_observation.latest_windows("agy", antigravity_cli.USAGE_ACCOUNT)}
    limit = windows[antigravity_cli.THIRD_PARTY_LIMIT_WINDOW]
    assert limit["group"] == "claude-opus-5-5,claude-sonnet-5-5", "Gemini系を含めず、同じ系統のモデルを外す"
    assert limit["rejected"] and limit["resets_at"] == now + 9533


def test_serve_usage_snapshot_leaves_agy_to_its_direct_display(monkeypatch) -> None:
    observe_agy_usage(monkeypatch)
    snapshot = config_usage.usage_display_snapshot(usage_observation.snapshot(include_history=True), {})
    assert not [window for window in snapshot["windows"] if window["engine"] == "agy"]
