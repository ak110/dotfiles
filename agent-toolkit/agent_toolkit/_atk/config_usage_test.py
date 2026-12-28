import datetime
import json
import pathlib
import time
from typing import Any

import pytest

from agent_toolkit._atk import (
    claude_connection,
    codex_connection,
    config,
    config_usage,
    launch_admission_port,
    payg_launch,
    usage_refresh,
)
from agent_toolkit._atk.loop import claude_guard
from agent_toolkit._atk.loop import cli as loop_cli
from agent_toolkit._common import (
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


@pytest.mark.parametrize("stage", ["execute", "review_fast"])
@pytest.mark.parametrize("override", ["initial", "environment"])
def test_quota_observations_do_not_change_candidate_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stage: str, override: str
) -> None:
    key = f"{stage}_model"
    chosen = "claude:opus/high,codex:sol/low,claude:sonnet/medium"
    other = "codex:sol/medium,claude:opus/low"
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
        (3599, "不足後に同じ認証で始めた要求が成功すれば、新しい委譲では通常の使用順に戻ります"),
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


def test_usage_report_starts_with_the_host_and_the_account_of_each_product(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(config_usage.getpass, "getuser", lambda: "user")
    monkeypatch.setattr(config_usage.socket, "gethostname", lambda: "host")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_ACCOUNT", "仕事用")
    accounts = {"claude": {"account_key": "a" * 64}, "codex": {"account": "unknown"}}
    monkeypatch.setattr(config_usage, "read_metadata", accounts.__getitem__)
    assert _main(tmp_path, "config", "usage") == 0
    assert capsys.readouterr().out.splitlines()[:4] == [
        "このホスト: user@host",
        "Claudeのアカウント: 識別子=aaaaaaaa、従量課金のアカウント名=未設定",
        "Codexのアカウント: 識別子=不明、従量課金のアカウント名=仕事用",
        "agyのアカウント: 識別子=不明、従量課金のアカウント名=未設定",
    ]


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
    assert "未計上の見込み=$0.00" in claude_line and "新しい起動に使える額=$17.50" in claude_line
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


@pytest.mark.parametrize("reason", [payg_budget.NO_GEMINI_RECORD, payg_budget.UNREADABLE_GEMINI_RESPONSE])
@pytest.mark.parametrize(("budget", "shown"), [("0", False), ("5", True), ("unlimited", True)])
def test_gemini_record_notice_is_shown_only_when_the_budget_allows_use(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
    budget: str,
    shown: bool,
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_GEMINI_PAYG_WEEKLY_BUDGET_USD", budget)
    monkeypatch.setattr(payg_budget, "gemini_models", lambda: (frozenset(), reason))
    assert _main(tmp_path, "config", "usage") == 0
    assert (reason in capsys.readouterr().out) is shown
    assert _main(tmp_path, "config", "usage", "--json") == 0
    assert json.loads(capsys.readouterr().out)["payg_budget"]["gemini"]["reason"] == reason


def test_other_gemini_reason_is_shown_without_a_budget(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_GEMINI_PAYG_WEEKLY_BUDGET_USD", "0")
    monkeypatch.setattr(payg_budget, "gemini_models", lambda: (frozenset(), "agyの使用量を取得できません。"))
    assert _main(tmp_path, "config", "usage") == 0
    assert "agyの使用量を取得できません。" in capsys.readouterr().out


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
    window = {"used_percent": 50.0, "observed_at": now, "resets_at": now + 4 * 86400.0}
    prediction = usage_forecast.LimitTime("exhausted", at=now + 3600.0)
    calls = []

    def release(current, *, now):
        calls.append((current, now))
        return released

    monkeypatch.setattr(config_usage.time, "time", lambda: now)
    monkeypatch.setattr(payg_launch, "available", lambda *_args, **_kwargs: False)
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
    status_usage = claude_guard.claude_guard_state(now)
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
