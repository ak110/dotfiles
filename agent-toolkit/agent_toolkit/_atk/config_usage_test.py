"""公開設定操作と実際の候補解決の一致、期限後の最新設定を検証する。"""

import datetime
import json
import os
import pathlib
import time

import pytest
import quart

from agent_toolkit._agents_server import manager_start
from agent_toolkit._atk import claude_connection, codex_connection, config, config_resolution, config_usage, usage_refresh
from agent_toolkit._atk.serve import usage_routes
from agent_toolkit._common import (
    display_time,
    payg_budget,
    session_cost,
    session_registry,
    state_paths,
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
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "usage")
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path / "usage")
    monkeypatch.setattr(config_usage.time, "time", lambda: 100.0)
    monkeypatch.setattr(usage_refresh, "ensure_fresh", lambda **_kwargs: None)


def test_temporary_terminal_summary_preserves_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_usage, "is_human_terminal", lambda _stream: True)
    assert _main(tmp_path, "config", "temporary", "set", "codex_fast_mode", "false") == 0
    shown = capsys.readouterr().out
    assert "明示解除まで" in shown and "codex_fast_mode: false（適用期間内）" in shown
    assert _main(tmp_path, "config", "temporary", "show", "--json") == 0
    assert json.loads(capsys.readouterr().out)["effective"] == {"codex_fast_mode": "false"}
    assert _main(tmp_path, "config", "temporary", "clear") == 0
    assert "一時指定はない" in capsys.readouterr().out


def test_temporary_reports_changed_deadline_for_other_active_keys(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config_usage, "is_human_terminal", lambda _stream: True)
    command = ("config", "temporary", "set")
    old, new = "2098-05-01T12:00:00+09:00", "2099-06-01T12:00:00+09:00"
    assert _main(tmp_path, *command, "claude_payg_weekly_budget_usd", "unlimited", "--until", old) == 0
    assert "期限を変更" not in capsys.readouterr().out
    assert _main(tmp_path, *command, "codex_fast_mode", "false", "--until", new) == 0
    shown = capsys.readouterr().out
    assert f"{old} → {new}" in shown and "対象: claude_payg_weekly_budget_usd" in shown
    assert _main(tmp_path, *command, "codex_fast_mode", "true", "--until", new) == 0
    assert "期限を変更" not in capsys.readouterr().out
    assert _main(tmp_path, *command, "codex_fast_mode", "false") == 0
    shown = capsys.readouterr().out
    assert f"{new} → 明示解除まで" in shown and "対象: claude_payg_weekly_budget_usd" in shown


@pytest.mark.parametrize(
    ("argv", "guidance"),
    [
        (("set", "codex_fast_mode", "review"), "temporary set codex_fast_mode <VALUE>"),
        (("set", "codex_fast_mode", "false", "--until", "2099-01-01T12:00"), "--until 2030-01-01T12:00:00+09:00"),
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
    first = "codex:model-one/low"
    temporary = "claude:temporary-model/high"
    latest = "codex:model-two/medium"
    assert _main(tmp_path, "config", "set", "execute_model", first) == 0
    assert (
        _main(tmp_path, "config", "temporary", "set", "execute_model", temporary, "--until", "1970-01-01T00:03:20+00:00") == 0
    )
    assert config.resolve_mutable_setting("execute_model") == temporary
    assert _main(tmp_path, "config", "set", "execute_model", latest) != 0
    assert config.resolve_mutable_setting("execute_model") == temporary
    monkeypatch.setattr(config_usage.time, "time", lambda: 201.0)
    assert config.resolve_mutable_setting("execute_model") == latest


def test_environment_wins_and_clear_does_not_restore_snapshot(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _main(tmp_path, "config", "set", "execute_model", "codex:model-one/low") == 0
    assert _main(tmp_path, "config", "temporary", "set", "execute_model", "claude:temporary/high") == 0
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:explicit/high")
    assert config.resolve_mutable_setting("execute_model") == "codex:explicit/high"
    assert _main(tmp_path, "config", "temporary", "clear") == 0
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL")
    assert config.resolve_mutable_setting("execute_model") == "codex:model-one/low"


@pytest.mark.parametrize("stage", ["execute", "review", "review_fast", "chores", "chores_fast"])
@pytest.mark.parametrize("override", ["saved", "temporary", "environment"])
def test_quota_observations_do_not_change_candidate_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stage: str, override: str
) -> None:
    key = f"{stage}_model"
    chosen = "claude:opus/high,codex:sol/low,claude:sonnet/medium"
    other = "codex:sol/medium,claude:opus/low"
    assert _main(tmp_path, "config", "set", key, chosen if override == "saved" else other) == 0
    if override == "temporary":
        assert _main(tmp_path, "config", "temporary", "set", key, chosen) == 0
    if override == "environment":
        assert _main(tmp_path, "config", "temporary", "set", key, other) == 0
        monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{key.upper()}", chosen)
    usage_settings.record_metadata("claude", {"account": "account", "contract": "plan"})
    usage_observation.observe(
        [
            usage_observation.QuotaWindow("claude", "account", "weekly", 100, 1000, 100, contract="plan"),
            usage_observation.QuotaWindow(
                "claude", "account", "seven_day_opus", None, 1000, 100, contract="plan", rejected=True
            ),
        ],
        setting_signature="unknown",
        active_seconds=0,
    )
    assert config.parse_unresolved_model_candidates(stage) == [
        ("claude", "opus", "high"),
        ("codex", "sol", "low"),
        ("claude", "sonnet", "medium"),
    ]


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
            window("claude", "example-claude", "weekly_all", 32, 2000, 50, contract="plan"),
            window("codex", "example-codex", "codex:primary", 10, 1000, 100, contract="plan", duration_seconds=18000),
        ],
        setting_signature="contrast",
        active_seconds=0,
    )
    usage_observation.observe(
        [window("claude", "example-claude", "weekly_all", None, 2000, 100, contract="plan")],
        setting_signature="contrast",
        active_seconds=0,
    )
    settings = {"refresh_context": usage_settings.context_id(), "refresh_failures": ["Claude: 接続できない"]}
    monkeypatch.setattr(config_usage, "read_settings", lambda: settings)
    try:
        with monkeypatch.context() as environment:
            environment.setenv("TZ", tz)
            if hasattr(time, "tzset"):
                time.tzset()
            assert _main(tmp_path, "config", "usage") == 0
            shown_at = {seconds: display_time.format_display_time(seconds, weekday=True) for seconds in (1000, 2000, 3000, 0)}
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
        assert shown_at[2000] == {"UTC": "1970-01-01(木) 00:33", "Asia/Tokyo": "1970-01-01(木) 09:33"}[tz]
    assert f"観測残量=68%、次回リセット={shown_at[2000]}、" in observations[0]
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
        ("weekly_all", None, 2000),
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
    assert _main(tmp_path, "config", "temporary", "set", "execute_model", "claude:opus/medium") == 0
    assert _main(tmp_path, "config", "temporary", "set", "review_model", "claude:sonnet/medium") == 0
    capsys.readouterr()
    assert _main(tmp_path, "config", "set", "execute_model", "codex:sol/medium") != 0
    output = capsys.readouterr()
    assert "成功:" not in output.out
    assert "保存済み" in output.err and "temporary clear execute_model" in output.err
    assert _main(tmp_path, "config", "temporary", "clear", "execute_model") == 0
    assert config.resolve_mutable_setting("execute_model") == "codex:sol/medium"
    assert config.resolve_mutable_setting("review_model") == "claude:sonnet/medium"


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


def test_usage_output_includes_payg_weekly_budget_in_text_and_json(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "25")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "0")
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda engine, **_kwargs: {"claude": 7.5, "codex": 3.0}[engine])
    assert _main(tmp_path, "config", "usage") == 0
    lines = capsys.readouterr().out.splitlines()
    claude_line = next(line for line in lines if line.startswith("Claude 従量課金 週次予算"))
    assert "$7.50" in claude_line and "$25.00" in claude_line and "$17.50" in claude_line
    assert next(line for line in lines if line.startswith("Codex 従量課金 週次予算")).endswith("禁止（0）")

    assert _main(tmp_path, "config", "usage", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    claude = payload["payg_budget"]["claude"]
    assert (claude["budget_usd"], claude["used_usd"], claude["remaining_usd"], claude["allowed"]) == (25.0, 7.5, 17.5, True)
    codex = payload["payg_budget"]["codex"]
    assert (codex["budget_usd"], codex["used_usd"], codex["allowed"]) == (0.0, 3.0, False)


def _weekly_payg_entries(engine, monday):
    rows = []
    if engine == "codex":
        rows.append({"type": "turn_context", "payload": {"model": "gpt-5.6-sol"}})
    total = 0
    token_usage = ((-1, 750_000), (1, 250_000)) if engine == "claude" else ((-1, 150_000), (1, 50_000))
    for seconds, tokens in token_usage:
        timestamp = (monday + datetime.timedelta(seconds=seconds)).isoformat()
        if engine == "claude":
            rows.append(
                {
                    "type": "assistant",
                    "timestamp": timestamp,
                    "message": {"id": str(seconds), "model": "claude-opus-5-5", "usage": {"input_tokens": tokens}},
                }
            )
        else:
            total += tokens
            rows.append(
                {
                    "type": "event_msg",
                    "timestamp": timestamp,
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "last_token_usage": {"output_tokens": tokens},
                            "total_token_usage": {"output_tokens": total, "total_tokens": total},
                        },
                    },
                }
            )
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize(
    ("already_running", "budget", "remaining", "allowed", "first"),
    [(False, "3", 2, True, "payg"), (True, "1", 0, False, "subscription"), (False, "5", 4, True, "payg")],
)
async def test_payg_week_boundary_corrects_accounting_and_permission(
    tmp_path, monkeypatch, capsys, engine, already_running, budget, remaining, allowed, first
) -> None:
    monday = datetime.datetime(2026, 11, 30, 0, 0, tzinfo=payg_budget.JST)
    session_id = "86def2a3-00e4-4c3c-ba2f-955054203b6f"
    provider = "payg-test-provider"
    record_path = (
        tmp_path / "claude" / "projects" / "work" / f"{session_id}.jsonl"
        if engine == "claude"
        else tmp_path / "codex" / "archived_sessions" / f"rollout-2026-11-29T23-59-59-{session_id}.jsonl"
    )
    record_path.parent.mkdir(parents=True)
    rows = _weekly_payg_entries(engine, monday)
    record_path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    assert session_cost.estimate_record(session_cost.CostRecord(session_id, engine, rows)).to_json()["known_usd"] == 4.0
    session_registry.publish(
        session_id,
        state=session_registry.PublicationState.PENDING_RUNNING,
        engine=engine,
        cwd=str(tmp_path),
        claude_connection="payg" if engine == "claude" else None,
        codex_model_provider=provider if engine == "codex" else None,
        state_root=state_paths.state_dir(),
    )
    published = session_registry.registry_directory(state_paths.state_dir()) / f"{session_id}.json"
    current = monday.timestamp() + 1
    registry_update = monday.timestamp() - 1 if already_running else current
    os.utime(published, (registry_update, registry_update))
    os.utime(record_path, (registry_update, registry_update))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{engine.upper()}_PAYG_WEEKLY_BUDGET_USD", budget)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_PROVIDER", provider)
    monkeypatch.setattr(payg_budget, "week_start_jst", lambda _now=None: monday)
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setattr(config_resolution, "_orchestrator_weekly_high_utilization", lambda _engine: False)
    assert _main(tmp_path, "config", "usage", "--json") == 0
    cli = json.loads(capsys.readouterr().out)["payg_budget"][engine]
    assert (cli["used_usd"], cli["remaining_usd"], cli["allowed"]) == (1.0, remaining, allowed)
    assert set(cli) == {
        "engine",
        "setting",
        "budget_usd",
        "unlimited",
        "used_usd",
        "remaining_usd",
        "week_start",
        "allowed",
    }
    app = quart.Quart(__name__)
    usage_routes.register_usage_routes(app)
    response = await app.test_client().get("/api/usage/payg-budget")
    assert response.status_code == 200
    display = (await response.get_json())[engine]
    assert (display["used_usd"], display["remaining_usd"]) == (1.0, remaining)
    assert config.connection_order(engine, "worker", payg_mode="only") == (("payg",) if allowed else ())

    orders = []
    if engine == "claude":
        monkeypatch.setattr(claude_connection, "managed", lambda: True)
        monkeypatch.setattr(
            claude_connection, "_api_env_file", lambda kind: ("fake.env", None) if kind == "payg" else (None, None)
        )
        monkeypatch.setattr(claude_connection, "subscription_available", lambda *_args, **_kwargs: True)
        orders = [item.kind for item in claude_connection.candidates("cli", env={}, cli=True).connections]
    else:
        orders = [kind for kind, _ in codex_connection.provider_entries("cli")]
    assert orders == ([first, "subscription"] if allowed else ["subscription"])
    candidate = (engine, "isolated-fixture", "medium")
    assert manager_start._payg_pass_candidates([candidate], "execute") == ([candidate] if allowed else [])

    old_spend = 0.0 if already_running else 4.0
    old_allowed = old_spend < float(budget)
    with monkeypatch.context() as old:
        old.setattr(payg_budget, "weekly_payg_spend_usd", lambda *_args, **_kwargs: old_spend)
        old.setattr(payg_budget, "_spend_cache", {})
        assert (payg_budget.check_payg_budget(engine, budget, codex_payg_provider=provider).allowed) is old_allowed
        if engine == "claude":
            old_order = [item.kind for item in claude_connection.candidates("cli", env={}, cli=True).connections]
        else:
            old_order = [kind for kind, _ in codex_connection.provider_entries("cli")]
        expected_old = (
            ["subscription", "payg"]
            if old_allowed and old_spend
            else ["payg", "subscription"]
            if old_allowed
            else ["subscription"]
        )
        assert old_order == expected_old


def test_usage_output_includes_claude_quota_guards(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = 2_000_000_000
    monkeypatch.setattr(config_usage.time, "time", lambda: now)
    usage_settings.record_metadata("claude", {"account": "account", "contract": "max"})
    for stamp, used in ((now - 900, 30), (now, 50)):
        usage_observation.observe(
            [usage_observation.QuotaWindow("claude", "account", "session", used, now + 3600, stamp, contract="max")],
            setting_signature="unknown",
            active_seconds=0,
        )
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", "true")
    assert _main(tmp_path, "config", "usage") == 0
    lines = capsys.readouterr().out.splitlines()
    for label in ("Claude 週次のペース保護", "Claude 5時間枠のペース保護"):
        guard_line = next(line for line in lines if line.startswith(label))
        assert "有効" in guard_line and "90%" in guard_line

        assert ("現在停止中" in guard_line) == ("5時間枠" in label)
    assert "上限に達する見込み" in guard_line

    assert _main(tmp_path, "config", "usage", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    for key in ("claude_weekly_quota_guard", "claude_five_hour_quota_guard"):
        assert payload[key]["enabled"] is True
        assert payload[key]["threshold"] == 90

    assert payload["claude_five_hour_quota_guard"]["blocked"] is True
    assert payload["claude_weekly_quota_guard"]["blocked"] is False

    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", "false")
    assert _main(tmp_path, "config", "usage") == 0
    lines = capsys.readouterr().out.splitlines()
    for label in ("Claude 週次のペース保護", "Claude 5時間枠のペース保護"):
        guard_line = next(line for line in lines if line.startswith(label))
        assert "無効" in guard_line and "現在停止中" not in guard_line


@pytest.mark.parametrize(
    ("contract", "session_active", "expected_labels"),
    [
        ("team", True, ["Claude · 週 · 全体", "Claude · 5時間 · 全体", "Claude · 週 · Fable"]),
        ("team", False, ["Claude · 週 · 全体", "Claude · 5時間 · 全体", "Claude · 週 · Fable"]),
        ("max", None, ["Claude · 週 · 全体", "Claude · 週 · Fable"]),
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
