"""公開設定操作と実際の候補解決の一致、期限後の最新設定を検証する。"""

import datetime
import json
import pathlib
import time
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._atk import (
    antigravity_usage,
    claude_connection,
    codex_connection,
    config,
    config_resolution,
    config_usage,
    launch_admission_port,
    payg_launch,
    usage_refresh,
)
from agent_toolkit._atk.loop import cli as loop_cli
from agent_toolkit._atk.serve import process_loop_status
from agent_toolkit._common import (
    antigravity_cli,
    claude_quota_guard,
    codex_reserve,
    display_time,
    model_pricing,
    payg_budget,
    usage_allocation,
    usage_forecast,
    usage_observation,
    usage_settings,
)
from agent_toolkit._testing import limit_policies
from agent_toolkit._testing.config_support import (
    _isolate_platformdirs,
    _isolate_serve_environment_fixture,
    _main,
    _write_config,
)

__all__ = ["_isolate_platformdirs", "_isolate_serve_environment_fixture"]


@pytest.fixture(autouse=True)
def isolated_usage(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_usage.time, "time", lambda: 100.0)
    monkeypatch.setattr(usage_refresh, "ensure_fresh", lambda **_kwargs: None)


def test_temporary_terminal_summary_preserves_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_usage, "is_human_terminal", lambda _stream: True)
    assert _main(tmp_path, "config", "temporary", "set", "claude_code_mode", "false") == 0
    shown = capsys.readouterr().out
    assert "明示解除まで" in shown and "claude_code_mode: false（適用期間内）" in shown
    assert _main(tmp_path, "config", "temporary", "show", "--json") == 0
    assert json.loads(capsys.readouterr().out)["effective"] == {"claude_code_mode": "false"}
    assert _main(tmp_path, "config", "temporary", "clear") == 0
    assert "一時指定はない" in capsys.readouterr().out


def test_temporary_reports_changed_deadline_for_other_active_keys(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_usage, "is_human_terminal", lambda _stream: True)
    command = ("config", "temporary", "set")
    old, new = "2098-05-01T12:00:00+09:00", "2099-06-01T12:00:00+09:00"
    assert _main(tmp_path, *command, "claude_payg_weekly_budget_usd", "unlimited", "--until", old) == 0
    assert "期限を変更" not in capsys.readouterr().out
    assert _main(tmp_path, *command, "claude_code_mode", "false", "--until", new) == 0
    shown = capsys.readouterr().out
    assert f"{old} → {new}" in shown and "対象: claude_payg_weekly_budget_usd" in shown
    assert _main(tmp_path, *command, "claude_code_mode", "true", "--until", new) == 0
    assert "期限を変更" not in capsys.readouterr().out
    assert _main(tmp_path, *command, "claude_code_mode", "false") == 0
    shown = capsys.readouterr().out
    assert f"{new} → 明示解除まで" in shown and "対象: claude_payg_weekly_budget_usd" in shown


@pytest.mark.parametrize(
    ("argv", "guidance"),
    [
        (("set", "claude_code_mode", "review"), "temporary set claude_code_mode <VALUE>"),
        (("set", "claude_code_mode", "false", "--until", "2099-01-01T12:00"), "--until 2030-01-01T12:00:00+09:00"),
        (("set", "serve_port", "3000"), "temporary set --help"),
        (("clear", "serve_port"), "temporary set --help"),
    ],
)
def test_temporary_invalid_input_guides_temporary_operation(tmp_path, capsys, argv, guidance):
    assert _main(tmp_path, "config", "temporary", *argv) == 2
    shown = capsys.readouterr()
    assert guidance in shown.err
    assert "atk config set" not in shown.err


def test_temporary_expiry_uses_current_normal_setting(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "claude_payg_weekly_budget_usd"
    first, temporary, latest = "10", "20", "30"
    assert _main(tmp_path, "config", "set", key, first) == 0
    assert _main(tmp_path, "config", "temporary", "set", key, temporary, "--until", "1970-01-01T00:03:20+00:00") == 0
    assert config.resolve_mutable_setting(key) == temporary
    assert _main(tmp_path, "config", "set", key, latest) != 0
    assert config.resolve_mutable_setting(key) == temporary
    state = usage_settings.read_settings()
    assert config_usage._temporary_view(state, active_only=True)["values"] == {key: temporary}
    for now in (200.0, 201.0):
        monkeypatch.setattr(config_usage.time, "time", lambda now=now: now)
        assert config.resolve_mutable_setting(key) == latest
        shown = config_usage._temporary_view(state, active_only=True)
        assert shown["values"] is None and shown["until"] is None
        assert config_usage._temporary_view(state)["values"] == {key: temporary}


def test_environment_wins_and_clear_does_not_restore_snapshot(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "claude_payg_weekly_budget_usd"
    assert _main(tmp_path, "config", "set", key, "10") == 0
    assert _main(tmp_path, "config", "temporary", "set", key, "20") == 0
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "40")
    assert config.resolve_mutable_setting(key) == "40"
    assert _main(tmp_path, "config", "temporary", "clear") == 0
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD")
    assert config.resolve_mutable_setting(key) == "10"


@pytest.mark.parametrize("stage", ["execute", "review_fast"])
@pytest.mark.parametrize("override", ["initial", "environment"])
def test_quota_observations_do_not_change_candidate_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stage: str, override: str
) -> None:
    key = f"{stage}_model"
    chosen = "claude:opus/high,codex:sol/low,claude:sonnet/medium"
    other = "codex:sol/medium,claude:opus/low"
    # 移行前の保存値は初回候補になり、環境変数はその起動の明示した候補として優先する。  pyfltr: allow-comment
    _write_config(tmp_path, {key: chosen if override == "initial" else other})
    if override == "environment":
        monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}", chosen)
    usage_settings.record_metadata("claude", {"account": "account", "contract": "plan"})
    usage_observation.observe(
        [
            usage_observation.QuotaWindow("claude", "account", "weekly", 100, 1000, 100, contract="plan"),
            usage_observation.QuotaWindow(
                "claude", "account", "seven_day_opus", None, 1000, 100, contract="plan", rejected=True
            ),
        ],
    )
    candidates = config.parse_unresolved_model_candidates(stage)
    assert candidates[:3] == [
        ("claude", "opus", "high"),
        ("codex", "sol", "low"),
        ("claude", "sonnet", "medium"),
    ]
    # 初回候補だけは、欠けた既定の系列のうちこの環境で使えるagyの候補を指定の後ろに補う。  pyfltr: allow-comment
    added = candidates[3:]
    assert (not added) if override == "environment" else (added and all(engine == "agy" for engine, *_ in added))


def test_usage_refresh_displays_observed_quota_and_reset_inventory(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refresh(*, force: bool = False) -> None:
        assert force
        usage_refresh.record_codex(
            {
                "accountId": "account",
                "rateLimits": {"primary": {"usedPercent": 20, "resetsAt": 1000}},
                "rateLimitResetCredits": {"availableCount": 2},
            },
            contract="plan",
        )

    monkeypatch.setattr(usage_refresh, "ensure_fresh", refresh)
    assert _main(tmp_path, "config", "usage", "--refresh") == 0
    lines = capsys.readouterr().out
    assert "観測残量=80%" in lines and "次回リセット=" in lines and "枠の観測=" in lines
    assert "見込み=" in lines and "ペース=" not in lines
    assert "Codex リセット権 在庫: 2回" in lines
    assert _main(tmp_path, "config", "usage", "--json") == 0
    details = json.loads(capsys.readouterr().out)
    assert "selection" not in details
    assert details["usage"]["windows"][0]["resets_at"] == 1000
    assert details["metadata"]["codex"]["reset_available_count"] == 2


@pytest.mark.parametrize("tz", ["UTC", "Asia/Tokyo"])
def test_human_usage_report_matches_normalized_display_without_changing_json(tmp_path, monkeypatch, capsys, tz):
    usage_settings.record_metadata("claude", {"account": "example-claude", "contract": "plan"})
    usage_settings.record_metadata("codex", {"account": "example-codex", "contract": "plan"})
    window = usage_observation.QuotaWindow
    usage_observation.observe(
        [
            window("codex", "example-codex", "codex:secondary", 80.5, 3000, 100, contract="plan", duration_seconds=604800),
            window("claude", "example-claude", "weekly_all", 32, 1980, 50, contract="plan"),
            window("codex", "example-codex", "codex:primary", 10, 1000, 100, contract="plan", duration_seconds=18000),
        ],
    )
    usage_observation.observe(
        [window("claude", "example-claude", "weekly_all", None, 1980, 100, contract="plan")],
    )
    settings = {"refresh_context": usage_settings.context_id(), "refresh_failures": ["Claude: 接続できない"]}
    monkeypatch.setattr(config_usage, "read_settings", lambda: settings)
    try:
        with monkeypatch.context() as environment:
            environment.setenv("TZ", tz)
            if hasattr(time, "tzset"):
                time.tzset()
            assert _main(tmp_path, "config", "usage") == 0
            shown_at = {seconds: display_time.format_display_time(seconds, weekday=True) for seconds in (1000, 1980, 3000, 0)}
    finally:
        if hasattr(time, "tzset"):
            time.tzset()
    report = capsys.readouterr().out
    observations = [line for line in report.splitlines() if "観測残量=" in line]
    assert [line.split(": ")[0] for line in observations] == [
        "Claude · 週 · 全体",
        "Codex · 週 · 第2枠",
        "Codex · 5時間 · 第1枠",
    ]
    if hasattr(time, "tzset"):
        assert shown_at[1980] == {"UTC": "1970-01-01(木) 00:33", "Asia/Tokyo": "1970-01-01(木) 09:33"}[tz]
    assert f"観測残量=68%、次回リセット={shown_at[1980]}、" in observations[0]
    assert f"前回の使用率の観測={shown_at[0]}" in observations[0]
    assert f"観測残量=90%、次回リセット={shown_at[1000]}、" in observations[2]
    assert f"観測残量=19.5%、次回リセット={shown_at[3000]}、" in observations[1]
    assert not any(marker in report for marker in ("JST", "UTC", "+00:00", "+09:00"))
    assert "取得失敗: Claude: 接続できない" in report

    assert _main(tmp_path, "config", "usage", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["refresh_failures"] == ["Claude: 接続できない"]
    stored = payload["usage"]["windows"]
    assert {(item["window_id"], item["used_percent"], item["resets_at"]) for item in stored} == {
        ("weekly_all", None, 1980),
        ("codex:primary", 10, 1000),
        ("codex:secondary", 80.5, 3000),
    }


@pytest.mark.parametrize(
    "key,value,extra",
    [
        ("execute_model", "codex:model/low", ["--until", "2030-01-01T09:00:00"]),
        ("claude_payg_env_file", "/not/allowed", []),
    ],
)
def test_invalid_temporary_input_does_not_save(tmp_path: pathlib.Path, key: str, value: str, extra: list[str]) -> None:
    assert _main(tmp_path, "config", "temporary", "set", key, value, *extra) == 2
    assert not config_usage.temporary_settings()


def test_set_with_temporary_value_requires_no_resave_after_clearing_one_key(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(tmp_path, "config", "temporary", "set", "claude_payg_weekly_budget_usd", "20") == 0
    assert _main(tmp_path, "config", "temporary", "set", "codex_payg_weekly_budget_usd", "30") == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "set", "claude_payg_weekly_budget_usd", "10") != 0
    output = capsys.readouterr()
    assert "成功:" not in output.out
    assert "保存済み" in output.err and "temporary clear claude_payg_weekly_budget_usd" in output.err
    assert _main(tmp_path, "config", "temporary", "clear", "claude_payg_weekly_budget_usd") == 0
    assert config.resolve_mutable_setting("claude_payg_weekly_budget_usd") == "10"
    assert config.resolve_mutable_setting("codex_payg_weekly_budget_usd") == "30"


def test_usage_and_snapshot_keep_existing_window_keys_but_editor_gets_extra_fields(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    usage_refresh.record_codex(
        {
            "accountId": "fixture-workspace",
            "rateLimits": {
                "limitId": "codex",
                "limitName": "fixture-plan",
                "primary": {"usedPercent": 20, "resetsAt": 96000, "windowDurationMins": 10080},
            },
            "ordinaryUsageAllowed": True,
            "rateLimitResetCredits": {"availableCount": 0, "credits": [{"id": "fixture-credit", "status": "active"}]},
        },
        contract="plan",
        permission_account="fixture-permission-account",
    )
    legacy_fields = {
        "engine",
        "account",
        "window_id",
        "used_percent",
        "resets_at",
        "observed_at",
        "scope",
        "contract",
        "duration_seconds",
        "rejected",
    }
    assert _main(tmp_path, "config", "usage", "--json") == 0
    usage = json.loads(capsys.readouterr().out)
    for key in ("windows", "current_windows"):
        assert set(usage["usage"][key][0]) == legacy_fields
    assert usage["metadata"]["codex"] == {
        "account": "fixture-workspace",
        "billing_account": None,
        "billing_observed_at": 100.0,
        "balance_confirmed": None,
        "balance_confirmed_at": None,
        "individual_limit": None,
        "contract": "plan",
        "reset_available_count": 0,
        "permission_account": "fixture-permission-account",
        "observed_at": 100.0,
    }
    assert _main(tmp_path, "config", "snapshot") == 0
    snapshot = json.loads(capsys.readouterr().out)
    assert set(snapshot["usage"][0]) == legacy_fields
    assert snapshot["reset_editor"]["accounts"]["codex"]["account"] == "fixture-permission-account"
    assert snapshot["reset_editor"]["windows"][0]["limit_name"] == "fixture-plan"


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [
        (None, "残高不足の観測なし"),
        (3599, "残高不足を期限内に観測。同じクレジット設定の会話では使用順の後ろへ回します"),
        (3600, "観測の期限切れのため次の委譲で再び試します"),
    ],
)
def test_credit_shortage_is_shown_only_in_text_for_configured_credits(tmp_path, monkeypatch, capsys, elapsed, expected):
    assert _main(tmp_path, "config", "usage", "--json") == 0
    before = json.loads(capsys.readouterr().out)
    stamp = 1_800_000_000.0
    if elapsed is not None:
        usage_observation.record_credit_shortage("claude", stamp)
        usage_observation.record_credit_shortage("claude", stamp - 60)
        monkeypatch.setattr(config_usage.time, "time", lambda: stamp + elapsed)
        assert usage_observation.read_credit_shortage("claude") == stamp
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV", "ANTHROPIC_API_KEY=fixture")
    assert _main(tmp_path, "config", "usage") == 0
    lines = capsys.readouterr().out.splitlines()
    line = next(line for line in lines if line.startswith("Claude APIクレジット:"))
    assert expected in line
    if elapsed is not None:
        assert display_time.format_display_time(stamp, weekday=True) in line
    assert any(line.startswith("Claude 従量課金 週次予算:") for line in lines)
    assert _main(tmp_path, "config", "usage", "--json") == 0
    assert json.loads(capsys.readouterr().out).keys() == before.keys()


def test_usage_output_includes_payg_weekly_budget_in_text_and_json(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "25")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "0")
    monkeypatch.setattr(
        payg_budget, "weekly_payg_spend_usd", lambda engine, **_kwargs: {"claude": 7.5, "codex": 3.0, "gemini": 0.0}[engine]
    )
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setattr(payg_budget, "monotonic", lambda: 100.0)
    assert _main(tmp_path, "config", "usage") == 0
    lines = capsys.readouterr().out.splitlines()
    claude_line = next(line for line in lines if line.startswith("Claude 従量課金 週次予算"))
    assert "$7.50" in claude_line and "$25.00" in claude_line and "$17.50" in claude_line
    assert "仮計上=$0.00" in claude_line and "新しい起動に使える額=$17.50" in claude_line
    assert "精算前の参考額" not in claude_line
    assert next(line for line in lines if line.startswith("Codex 従量課金 週次予算")).endswith("禁止（0）")

    assert _main(tmp_path, "config", "usage", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    gemini = payload["payg_budget"]["gemini"]
    assert not gemini["allowed"]
    assert gemini["reason"] == "agyの記録から単価のあるモデルの使用量を確認できません。"
    claude = payload["payg_budget"]["claude"]
    start = datetime.datetime.fromisoformat(claude["week_start"])
    assert start.weekday() == 6 and start.time() == datetime.time.min and start.tzinfo == payg_budget.JST
    assert (claude["budget_usd"], claude["used_usd"], claude["remaining_usd"], claude["allowed"]) == (25.0, 7.5, 17.5, True)
    codex = payload["payg_budget"]["codex"]
    assert (codex["budget_usd"], codex["used_usd"], codex["allowed"]) == (0.0, 3.0, False)


def test_usage_blocks_gemini_without_model_prices(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in list(model_pricing.MODEL_PRICES):
        if name.startswith("gemini-"):
            monkeypatch.delitem(model_pricing.MODEL_PRICES, name)
    assert _main(tmp_path, "config", "usage", "--json") == 0
    gemini = json.loads(capsys.readouterr().out)["payg_budget"]["gemini"]
    assert not gemini["allowed"]
    assert gemini["reason"] == "Geminiのモデル単価がないため従量課金を使えません。"


def _assert_claude_does_not_reserve(line: str) -> None:
    assert "従量課金の週予算" in line and "process-loopのオーケストレーターが始める新しい作業" in line


def test_cli_forecasts_share_the_release_time_without_changing_machine_output(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = 2_000_000_000.0
    released = now + 7200.0
    window = {"used_percent": 50.0, "observed_at": now, "resets_at": now + 3 * 86400.0}
    prediction = usage_forecast.LimitTime("exhausted", at=now + 3600.0)
    calls = []

    def release(current, *, now):
        calls.append((current, now))
        return released

    monkeypatch.setattr(config_usage.time, "time", lambda: now)
    monkeypatch.setattr(payg_launch, "available", lambda *_args, **_kwargs: False)
    # 表示は起動の判定を使うため、接続の設定がなくサブスクリプションで起動する状態にする。  pyfltr: allow-comment
    monkeypatch.setattr(claude_connection, "managed", lambda: False)
    monkeypatch.setattr(claude_quota_guard, "observed", lambda **kwargs: (window, prediction))
    monkeypatch.setattr(claude_quota_guard, "released_at", release)

    monkeypatch.setattr(loop_cli.runner, "root", lambda: tmp_path / "synthetic-supervisor")
    monkeypatch.setattr(loop_cli.state_file, "is_running", lambda _path: True)
    monkeypatch.setattr(loop_cli.state_file, "read_heartbeat", lambda _path: {"pid": 123})
    monkeypatch.setattr(loop_cli.state_file, "read", lambda _path: {})
    monkeypatch.setattr(loop_cli.service, "status_line", lambda: None)
    monkeypatch.setattr(loop_cli, "print_throughput", lambda *_args, **_kwargs: None)
    assert _main(tmp_path, "wi", "process-loop", "status") == 0
    status_line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("Claudeのペース保護"))
    assert _main(tmp_path, "config", "usage") == 0
    budget_line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("Claude 週次のペース保護"))
    expected = display_time.format_display_time(released, weekday=True)
    for line in (status_line, budget_line):
        assert f"解除見込み {expected}" in line and "使用率がこれ以上増えない場合" in line
    assert "上限に達する見込み" in budget_line and "見込みに使った消費速度が続く場合" in budget_line
    shown = len([call for call in calls if call[1] == now])
    assert shown and all(call == (window, now) for call in calls if call[1] == now)

    assert _main(tmp_path, "config", "usage", "--json") == 0
    guard = json.loads(capsys.readouterr().out)["claude_weekly_quota_guard"]
    assert guard == claude_quota_guard.status(enabled=True, blocked=True, now=now)
    assert "解除見込み" not in guard["forecast"] and "見込みに使った消費速度が続く場合" not in guard["forecast"]
    assert len([call for call in calls if call[1] == now]) == shown
    status_usage = process_loop_status.claude_guard_state(now)
    assert isinstance(status_usage, str)
    assert f"解除見込み {expected}" in status_usage and "使用率がこれ以上増えない場合" not in status_usage

    window["observed_at"] = now - claude_quota_guard.STALE_SECONDS - 1
    assert "不明" in loop_cli.claude_guard_line(now)
    assert _main(tmp_path, "config", "usage") == 0
    stale_line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("Claude 週次のペース保護"))
    assert "解除見込み" not in stale_line
    assert len([call for call in calls if call[1] == now]) == shown


def test_usage_output_includes_claude_quota_guard(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = 2_000_000_000
    monkeypatch.setattr(config_usage.time, "time", lambda: now)
    monkeypatch.setattr(claude_connection, "managed", lambda: False)
    usage_settings.record_metadata("claude", {"account": "account", "contract": "max"})
    usage_observation.observe(
        [
            usage_observation.QuotaWindow("claude", "account", "session", 50, now + 3600, now, contract="max"),
            usage_observation.QuotaWindow("claude", "account", "weekly_all", 42.5, now + int(3.5 * 86400), now, contract="max"),
        ],
    )
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", "false")
    assert _main(tmp_path, "config", "usage") == 0
    lines = capsys.readouterr().out.splitlines()
    assert (
        "Claude 上限の方針: 上限での待機=週次・5時間は別接続がなければ待つ、"
        "手動利用の取り置き=取り置かない、尽きる見込みの保護=有効（初回方針）" in lines
    )
    assert "Codex 上限の方針: 上限での待機=5時間枠の上限だけ待つ、手動利用の取り置き=取り置かない（初回方針）" in lines
    assert not any(line.startswith("Claude 5時間枠のペース保護") for line in lines)
    guard_line = next(line for line in lines if line.startswith("Claude 週次のペース保護"))
    assert "有効" in guard_line and "現在停止中" not in guard_line
    _assert_claude_does_not_reserve(guard_line)

    assert _main(tmp_path, "config", "usage", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert "claude_five_hour_quota_guard" not in payload
    assert payload["claude_weekly_quota_guard"]["enabled"] is True
    assert payload["claude_weekly_quota_guard"]["blocked"] is False

    limit_policies.use(monkeypatch, "claude", reserve_percent=50)
    assert _main(tmp_path, "config", "usage") == 0
    guard_line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("Claude 週次のペース保護"))
    assert "現在停止していない" in guard_line

    usage_observation.observe(
        [
            usage_observation.QuotaWindow("claude", "account", "session", 50, now + 3600, now + 1, contract="max"),
            usage_observation.QuotaWindow(
                "claude", "account", "weekly_all", 80.0, now + int(3.5 * 86400), now + 1, contract="max"
            ),
        ],
    )
    assert _main(tmp_path, "config", "usage") == 0
    guard_line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("Claude 週次のペース保護"))
    assert "現在停止中" in guard_line

    # 期間配分の判断の`reserve_percent`がnullでも、保護は無効にならない。  pyfltr: allow-comment
    limit_policies.use(monkeypatch, "claude", reserve_percent=None)
    assert _main(tmp_path, "config", "usage") == 0
    lines = capsys.readouterr().out.splitlines()
    guard_line = next(line for line in lines if line.startswith("Claude 週次のペース保護"))
    assert "設定=有効" in guard_line and "現在停止中" in guard_line
    assert (
        "Claude 上限の方針: 上限での待機=週次・5時間は別接続へ移らずに待つ、"
        "手動利用の取り置き=取り置かない、尽きる見込みの保護=有効（期間配分の判断。エージェントが決定。ユーザーの指示は一時指定で優先）"
        in lines
    )


def test_usage_output_follows_codex_reserve_settings(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 表示は起動の判定を使うため、接続の設定がなくサブスクリプションで起動する状態にする。  pyfltr: allow-comment
    monkeypatch.setattr(codex_connection, "managed", lambda: False)
    now = time.time()
    usage_refresh.record_codex(
        {
            "rateLimits": {
                "limitId": "codex",
                "planType": "pro",
                "secondary": {"usedPercent": 85.0, "windowDurationMins": 10080, "resetsAt": int(now) + 7 * 86400 + 3600},
            }
        },
        account="codex-a",
        contract="pro",
        observed_at=now,
    )

    def reserve_line() -> str:
        assert _main(tmp_path, "config", "usage") == 0
        return next(line for line in capsys.readouterr().out.splitlines() if line.startswith("Codex 週次の取り置き"))

    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_WORKER_QUOTA_GUARD", "true")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_WORKER_QUOTA_MARGIN_PERCENT", "20")
    line = reserve_line()
    # 止めるかは設定値から組み立てず、起動の判定（`launch_admission`）の結果を工程ごとの行に出す。  pyfltr: allow-comment
    launch_admission: Any = launch_admission_port.admissions()
    assert "設定=無効" in line and "止め" not in line
    assert codex_reserve.REASON_PREFIX not in (launch_admission.judge(("codex", "", ""), "execute", new_work=True).reason or "")
    limit_policies.commit(usage_allocation.LimitPolicy(engine="codex", wait="five-hour", reserve_percent=20))
    line = reserve_line()
    assert "設定=有効" in line and "閾値=80%" in line and "止め" not in line
    assert codex_reserve.REASON_PREFIX in (launch_admission.judge(("codex", "", ""), "execute", new_work=True).reason or "")
    assert _main(tmp_path, "config", "usage", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    reserve = payload["codex_weekly_reserve"]
    assert (reserve["enabled"], reserve["threshold"]) == (True, 80)
    assert "reached" not in reserve
    assert payload["allocation"]["limits"][1] == {
        "engine": "codex",
        "wait": "five-hour",
        "reserve_percent": 20,
        "origin": "decision",
        "auto_reset_disables_reserve": False,
    }
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_AUTO_RESET", "true")
    line = reserve_line()
    assert "設定=無効" in line and "止め" not in line
    assert "codex_auto_resetがONのため無効として扱い" in line
    assert _main(tmp_path, "config", "usage", "--json") == 0
    reserve = json.loads(capsys.readouterr().out)["codex_weekly_reserve"]
    assert (reserve["enabled"], reserve["auto_reset"]) == (False, True)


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
    # pyfltr: allow-comment /usageのリセット時刻は小数秒、通知は整数秒で届く。
    # pyfltr: allow-comment roundedがFalseなら、分の境界へそろえる前に保存した履歴を作る。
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
    shown = config_usage.display_windows(config_usage.profile_windows(snapshot), snapshot["history"])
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
    """`/usage`が残量を示しても、起動で受けたthird-party上限をリセットまで到達済みとして示す。  pyfltr: allow-comment

    2026-12-16、`/usage`が残81.96%を示す間にagyのClaude系の起動4件が上限で失敗した。
    """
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
    """`atk serve`の画面はagyを直接取得して出すため、観測の窓を重ねない。  pyfltr: allow-comment"""
    observe_agy_usage(monkeypatch)
    snapshot = config_usage.usage_display_snapshot(usage_observation.snapshot(include_history=True), {})
    assert not [window for window in snapshot["windows"] if window["engine"] == "agy"]


def test_old_host_temporary_values_never_reactivate(tmp_path, capsys):
    allowed = {
        "claude_code_mode": "false",
        "claude_payg_weekly_budget_usd": "0",
        "codex_payg_weekly_budget_usd": "1",
        "gemini_payg_weekly_budget_usd": "2",
    }
    retired = {
        **dict.fromkeys(
            (
                "orchestrate_model",
                "execute_model",
                "review_model",
                "review_fast_model",
                "chores_model",
                "chores_fast_model",
                "write_model",
            ),
            "claude:opus/high",
        ),
        "codex_fast_mode": "true",
        "claude_usage_limit_wait": "never",
        "codex_usage_limit_wait": "never",
    }
    path = usage_settings.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        path.write_text(json.dumps({"values": allowed | retired}), encoding="utf-8")
        assert _main(tmp_path, "config", "temporary", "show", "--json") == 0
        shown = json.loads(capsys.readouterr().out)
        assert shown["effective"] == shown["temporary"]["values"] == allowed
        assert _main(tmp_path, "config", "temporary", "set", "claude_code_mode", "true") == 0
        assert json.loads(capsys.readouterr().out)["effective"] == allowed | {"claude_code_mode": "true"}


def test_claude_reserve_temporary_setting_is_limited_to_the_observed_account(tmp_path, monkeypatch, capsys):
    key = "claude_weekly_reserve"
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    args = ("config", "temporary", "set", key, "off")
    assert _main(tmp_path, *args) == 2
    until = "1970-01-01T00:03:20+00:00"
    assert _main(tmp_path, *args, "--until", until) == 0
    assert config_resolution.claude_weekly_guard_enabled() is False
    assert _main(tmp_path, "config", "usage") == 0
    assert f"尽きる見込みの保護=無効（一時指定、{until}まで）" in capsys.readouterr().out
    monkeypatch.setattr(config_usage, "is_human_terminal", lambda _stream: True)
    assert _main(tmp_path, "config", "temporary", "show", "--json") == 0
    assert json.loads(capsys.readouterr().out)["effective"][key] == "off"
    assert _main(tmp_path, "config", "usage", "--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["metadata"]["claude"]["account"] == "one"
    assert report["allocation"]["limits"]
    assert report["claude_weekly_quota_guard"]["enabled"] is False
    usage_settings.record_metadata("claude", {"account": "two", "contract": "max"})
    assert config_resolution.claude_weekly_guard_enabled() is True
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    monkeypatch.setattr(time, "time", lambda: 200.0)
    assert config_resolution.claude_weekly_guard_enabled() is True


_RESERVE = "claude_weekly_reserve"
_RESERVE_UNTIL = "2098-06-01T12:00:00+09:00"
_BUDGET = "codex_payg_weekly_budget_usd"


def _shown_temporary(tmp_path, capsys) -> dict[str, Any]:
    capsys.readouterr()
    assert _main(tmp_path, "config", "temporary", "show", "--json") == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    "other",
    [None, (_RESERVE_UNTIL,), ("2099-06-01T12:00:00+09:00",), ("2097-06-01T12:00:00+09:00",), (None,)],
    ids=["no-other", "same", "later", "earlier", "unlimited"],
)
def test_claude_reserve_release_keeps_other_temporary_settings(tmp_path, capsys, other):
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    if other is not None:
        config_usage.update_temporary(_BUDGET, "5", other[0])
    values = {} if other is None else {_BUDGET: "5"}
    until = None if other is None else other[0]
    release = ("config", "temporary", "set", _RESERVE, "off", "--until", _RESERVE_UNTIL)

    assert _main(tmp_path, *release) == 0

    released = {"values": values | {_RESERVE: "off"}, "until": until, "claude_weekly_reserve_until": _RESERVE_UNTIL}
    assert _shown_temporary(tmp_path, capsys) == {"temporary": released, "effective": released["values"]}
    assert config_resolution.claude_weekly_guard_enabled() is False
    assert f"尽きる見込みの保護=無効（一時指定、{_RESERVE_UNTIL}まで）" in config_usage.limit_policy_line("claude")

    changed = "2096-01-01T00:00:00+09:00"
    assert _main(tmp_path, "config", "temporary", "set", "claude_code_mode", "false", "--until", changed) == 0
    later = {
        "values": released["values"] | {"claude_code_mode": "false"},
        "until": changed,
        "claude_weekly_reserve_until": _RESERVE_UNTIL,
    }
    assert _shown_temporary(tmp_path, capsys)["temporary"] == later
    # pyfltr: allow-comment 期限を共有していた版は`values`だけを読む。解除が他の期限まで続くと読まれないよう外へ置く。
    assert _RESERVE not in usage_settings.read_settings()["values"]
    config_usage.update_temporary("claude_code_mode", None, None)
    if other is not None:
        config_usage.update_temporary(_BUDGET, "5", until)

    assert _main(tmp_path, "config", "temporary", "clear", _RESERVE) == 0

    restored = {"values": values or None, "until": until, "claude_weekly_reserve_until": None}
    assert _shown_temporary(tmp_path, capsys) == {"temporary": restored, "effective": values}
    assert usage_settings.claude_reserve_release(usage_settings.read_settings()) is None
    assert config_resolution.claude_weekly_guard_enabled() is True


def test_past_deadline_is_rejected_and_keeps_other_temporary_settings(tmp_path, capsys):
    config_usage.update_temporary(_BUDGET, "5", None)
    past = "1970-01-01T00:00:50+00:00"
    assert _main(tmp_path, "config", "temporary", "set", "claude_code_mode", "false", "--until", past) == 2
    assert "期限が過ぎている" in capsys.readouterr().err
    assert _shown_temporary(tmp_path, capsys)["effective"] == {_BUDGET: "5"}


def test_claude_reserve_and_other_deadlines_expire_separately(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_usage, "is_human_terminal", lambda _stream: True)
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    first, second = "1970-01-01T00:03:20+00:00", "1970-01-01T00:05:00+00:00"
    config_usage.update_temporary(_BUDGET, "5", first)
    config_usage.update_temporary(_RESERVE, "off", second)
    monkeypatch.setattr(time, "time", lambda: 250.0)
    assert usage_settings.temporary_settings() == {_RESERVE: "off"}
    assert _main(tmp_path, "config", "temporary", "show") == 0
    shown = capsys.readouterr().out.splitlines()
    assert shown == [
        f"一時指定の期限: {first}",
        f"{_BUDGET}: 5（期限切れ）",
        f"{_RESERVE}: off（適用期間内。期限は単独で {second}）",
    ]
    usage_settings.record_metadata("claude", {"account": "two", "contract": "max"})
    assert _main(tmp_path, "config", "temporary", "show") == 0
    assert "アカウントが違うため適用外" in capsys.readouterr().out
    monkeypatch.setattr(time, "time", lambda: 300.0)
    assert _main(tmp_path, "config", "temporary", "show") == 0
    assert f"{_RESERVE}: off（期限切れ。" in capsys.readouterr().out


def test_release_saved_with_a_shared_deadline_stays_until_that_deadline(tmp_path, capsys):
    """解除の期限の欄を持たない版が保存した解除を、更新後も同じ期限まで保つ。  pyfltr: allow-comment"""
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    state = usage_settings.read_settings()
    state.update(values={_RESERVE: "off", _BUDGET: "5"}, until=_RESERVE_UNTIL, reserve_account="one")
    usage_settings.settings_path().write_text(json.dumps(state), encoding="utf-8")
    assert config_resolution.claude_weekly_guard_enabled() is False

    assert _main(tmp_path, "config", "temporary", "set", _BUDGET, "6") == 0

    assert _shown_temporary(tmp_path, capsys)["temporary"] == {
        "values": {_RESERVE: "off", _BUDGET: "6"},
        "until": None,
        "claude_weekly_reserve_until": _RESERVE_UNTIL,
    }
    assert config_resolution.claude_weekly_guard_enabled() is False


def test_release_ends_when_a_shared_deadline_version_clears_it(tmp_path, capsys):
    """解除の期限の欄を知らない版で戻した後は、その欄が残っても解除を有効と読まない。  pyfltr: allow-comment"""
    usage_settings.record_metadata("claude", {"account": "one", "contract": "max"})
    config_usage.update_temporary(_RESERVE, "off", _RESERVE_UNTIL)
    state = usage_settings.read_settings()
    for name in ("values", "until", "reserve_account"):
        state.pop(name, None)
    usage_settings.settings_path().write_text(json.dumps(state), encoding="utf-8")

    assert config_resolution.claude_weekly_guard_enabled() is True
    assert _shown_temporary(tmp_path, capsys)["temporary"]["claude_weekly_reserve_until"] is None


def test_clear_all_recovers_from_unreadable_temporary_values(tmp_path, capsys):
    path = usage_settings.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"values": {_BUDGET: 5}}), encoding="utf-8")
    assert _main(tmp_path, "config", "temporary", "clear") == 0
    assert _shown_temporary(tmp_path, capsys)["effective"] == {}
