from __future__ import annotations

import argparse
import datetime
import json
import time

import pytest

from agent_toolkit._agents_server import backends, configured_model, launch_admission, session_errors
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.manager_exclusions_test import _exhaust_codex_weekly_reserve, _SubscriptionLimitedBackend
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._atk import candidate_exclusions, config_usage_view, usage_refresh
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk.loop import host_status, supervisor_audit
from agent_toolkit._common import (
    antigravity_cli,
    claude_quota_guard,
    connection_limit,
    model_catalog,
    stop_reasons,
    usage_observation,
)
from agent_toolkit._testing.agents_server_support import FakeBackend, _install_backend

pytestmark = pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")

_CLAUDE = ("claude", "opus[1m]", "medium")
_CODEX = ("codex", "gpt-test", "medium")


def _record(candidate: tuple[str, str, str], reason: str) -> None:
    stop_reasons.record("execute", "delegate", candidate, reason, now=datetime.datetime.now(datetime.UTC))


async def _start(tmp_path, *, claude_limited: bool = False) -> dict:
    async with server_manager.AgentsServerManager() as manager:
        claude = _SubscriptionLimitedBackend(manager.sessions, "claude", limited=claude_limited)
        codex = FakeBackend(manager.sessions, "codex")
        _install_backend(manager, "claude", claude)
        _install_backend(manager, "codex", codex)
        try:
            response = await manager.start("execute", "作業", str(tmp_path))
        except session_errors.ActionableRuntimeError:
            return {"engine": None, "status": "failed", "claude_modes": claude.payg_modes}
        return {**response, "claude_modes": claude.payg_modes}


def _displayed() -> tuple[str | None, list[str]]:
    row = config_usage_view._with_admissions({"stage": "execute", "candidates": "", "origin": "user"})  # noqa: SLF001
    return row.get("next"), [item["candidate"] for item in row.get("excluded", [])]


@pytest.mark.parametrize(
    ("scenario", "expected_next", "expected_engine", "expected_modes"),
    [
        ("recorded-retry", "claude:opus[1m]/medium", "claude", ["exclude"]),
        ("payg-pass", "claude:opus[1m]/medium（従量課金）", "claude", ["only"]),
        ("all-recorded", "claude:opus[1m]/medium", "claude", ["exclude"]),
        ("connection-limit", "claude:opus[1m]/medium", "claude", ["all"]),
        ("connection-limit-recorded", "claude:opus[1m]/medium", "claude", ["all"]),
    ],
)
@pytest.mark.asyncio
async def test_display_names_the_candidate_the_start_uses(
    monkeypatch, tmp_path, scenario, expected_next, expected_engine, expected_modes
):
    candidates = [_CLAUDE, _CODEX]
    settings = {"claude_payg_weekly_budget_usd": "0", "codex_payg_weekly_budget_usd": "0"}
    if scenario == "recorded-retry":
        _exhaust_codex_weekly_reserve()
        _record(_CLAUDE, "429:five_hour")
    elif scenario == "payg-pass":
        candidates = [_CODEX, _CLAUDE]
        settings = {
            "claude_payg_env": "ANTHROPIC_API_KEY=payg-test\n",
            "claude_payg_weekly_budget_usd": "50",
            "codex_payg_weekly_budget_usd": "0",
        }
        _exhaust_codex_weekly_reserve()
        from agent_toolkit._agents_server.claude_quota_guard_test import _record_claude_weekly

        now = int(datetime.datetime.now(datetime.UTC).timestamp())
        _record_claude_weekly(monkeypatch, percent=100.0, remaining_seconds=3600, now=now)
    elif scenario == "all-recorded":
        _record(_CLAUDE, "429:five_hour")
        _record(_CODEX, "usageLimitExceeded")
    else:
        candidates = [_CODEX, _CLAUDE]
        if scenario == "connection-limit-recorded":
            candidates.append(("claude", "sonnet[1m]", "medium"))
            _record(_CLAUDE, "429:five_hour")
        monkeypatch.setenv(connection_limit.ENV, "claude:subscription")
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: candidates)
    _atk_config.save_mutable_settings(settings)

    displayed, _excluded = _displayed()
    started = await _start(tmp_path)

    assert displayed == expected_next
    if scenario == "connection-limit-recorded":
        assert started["model"] == _CLAUDE[1]
    assert (started["engine"], started["status"]) == (expected_engine, "running")
    assert started["claude_modes"] == expected_modes
    assert supervisor_audit._execution_exhausted(0.0) is False  # noqa: SLF001


@pytest.mark.asyncio
async def test_display_shows_no_candidate_when_the_start_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [_CLAUDE, _CODEX])
    _atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "0", "codex_payg_weekly_budget_usd": "0"})
    _exhaust_codex_weekly_reserve()
    _record(_CLAUDE, "429:five_hour")
    now = datetime.datetime.now(datetime.UTC).timestamp()
    from agent_toolkit._agents_server.claude_quota_guard_test import _record_claude_weekly

    _record_claude_weekly(monkeypatch, percent=100.0, remaining_seconds=3600, now=int(now))

    displayed, excluded = _displayed()
    started = await _start(tmp_path)

    assert displayed is None
    assert set(excluded) == {"claude:opus[1m]/medium", "codex:gpt-test/medium"}
    assert started["status"] == "failed"
    assert supervisor_audit._execution_exhausted(0.0) is True  # noqa: SLF001


def test_display_returns_the_known_review_time_without_saving(monkeypatch):
    from agent_toolkit._agents_server.claude_quota_guard_test import _record_claude_weekly

    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [_CLAUDE, _CODEX])
    _atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "0", "codex_payg_weekly_budget_usd": "0"})
    _exhaust_codex_weekly_reserve()
    week = 7 * 86400
    now = int(datetime.datetime.now(datetime.UTC).timestamp())
    _record_claude_weekly(monkeypatch, percent=60.0, remaining_seconds=int(week * 0.7), now=now)
    recorded: list[object] = []
    monkeypatch.setattr(claude_quota_guard, "record_quota_block", lambda *args: recorded.append(args))

    admissions = {item.candidate: item for item in launch_admission.evaluate("execute")}

    claude, codex = admissions[_CLAUDE], admissions[_CODEX]
    assert claude.blocked is not None and codex.blocked is not None
    assert claude.retry_at is not None and abs(claude.retry_at.timestamp() - (now + week * 0.3)) <= 120
    assert codex.retry_at is not None and codex.retry_at.timestamp() > now
    assert claude.blocked.retain_until is None
    assert not recorded
    assert not stop_reasons.load("execute", "delegate", now=datetime.datetime.now(datetime.UTC))
    lines = config_usage_view.stage_model_lines()
    assert any(line.startswith("  外れる候補: claude:opus[1m]/medium") and "見直し" in line for line in lines)
    assert any(line.startswith("  外れる候補: codex:gpt-test/medium") and "見直し" in line for line in lines)


def test_process_loop_status_shows_only_the_stages_that_cannot_start(monkeypatch, tmp_path, capsys):
    from agent_toolkit._atk.loop import cli, runner
    from agent_toolkit._atk.loop_state import service

    excluded = {"candidate": "codex:gpt-test/medium", "reason": "週の枠が尽きた", "retry_at": None}
    rows = [
        {"stage": "plan", "candidates": "claude:opus", "origin": "explicit", "next": "claude:opus", "excluded": [excluded]},
        {"stage": "execute", "candidates": "codex:gpt-test/medium", "origin": "explicit", "next": None, "excluded": [excluded]},
        {"stage": "review", "candidates": None, "origin": None, "error": "設定を読めない"},
    ]
    monkeypatch.setattr(config_usage_view, "stage_models_view", lambda: rows)
    monkeypatch.setattr(runner, "root", lambda: tmp_path)
    monkeypatch.setattr(service, "status_line", lambda: None)
    cli.print_status(local=True)
    text = capsys.readouterr().out
    assert "execute: codex:gpt-test/medium" in text and "週の枠が尽きた" in text
    assert "review: 取得不可（設定を読めない）" in text and "plan" not in text


@pytest.mark.parametrize("scenario", ["claude-reached", "codex-limit"])
@pytest.mark.asyncio
async def test_process_loop_status_leaves_the_startable_stages_to_config_usage(monkeypatch, tmp_path, capsys, scenario):
    from agent_toolkit._agents_server.claude_quota_guard_test import _record_claude_weekly
    from agent_toolkit._atk.loop import cli, runner
    from agent_toolkit._atk.loop_state import service

    _atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "0", "codex_payg_weekly_budget_usd": "0"})
    if scenario == "claude-reached":
        candidates, expected = [_CLAUDE, _CODEX], "codex:gpt-test/medium"
        now = int(datetime.datetime.now(datetime.UTC).timestamp())
        _record_claude_weekly(monkeypatch, percent=100.0, remaining_seconds=3600, now=now)
    else:
        candidates, expected = [_CODEX, _CLAUDE], "claude:opus[1m]/medium"
        _exhaust_codex_weekly_reserve()
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: candidates)
    monkeypatch.setattr(runner, "root", lambda: tmp_path)
    monkeypatch.setattr(service, "status_line", lambda: None)
    monkeypatch.setattr(host_status, "collect", lambda *_args, **_kwargs: {})

    usage_rows = config_usage_view.stage_model_lines()
    cli.print_status(local=True)
    text = capsys.readouterr().out
    cli.print_status_json(tmp_path, argparse.Namespace(at=None, previous=None, local=True))
    data = json.loads(capsys.readouterr().out)
    started = await _start(tmp_path)

    assert f"  新しい作業の起動: {expected}" in usage_rows
    assert not config_usage_view.blocked_stage_lines()
    assert "工程" not in text and expected not in text
    (execute,) = [row for row in data["stages"] if row["stage"] == "execute"]
    assert execute["next"] == expected
    assert execute["excluded"] and all(item["candidate"] != expected for item in execute["excluded"])
    assert started["engine"] == expected.split(":", 1)[0]


_AGY = ("agy", "claude-opus-5-5", "medium")


def _observe(engine: str, percent: float, at: float) -> None:
    if engine == "codex":
        weekly = {"usedPercent": percent, "windowDurationMins": 10080, "resetsAt": int(at) + 5 * 86400}
        limits = {"limitId": "codex", "planType": "promax", "secondary": weekly}
        usage_refresh.record_codex({"rateLimits": limits}, account="fixture", contract="promax", observed_at=at)
        return
    window = usage_observation.QuotaWindow(
        engine, antigravity_cli.USAGE_ACCOUNT, "3p-weekly", percent, at + 5 * 86400, at, duration_seconds=604800, group=_AGY[1]
    )
    usage_observation.observe([window])


@pytest.mark.parametrize("limited", [_CODEX, _AGY], ids=["codex", "agy"])
@pytest.mark.asyncio
async def test_a_recorded_limit_ends_when_a_later_observation_shows_recovery(monkeypatch, tmp_path, limited):
    engine = limited[0]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [limited, _CLAUDE])
    monkeypatch.setattr(configured_model.shutil, "which", lambda name: name)
    _atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "0", "codex_payg_weekly_budget_usd": "0"})
    now = datetime.datetime.now(datetime.UTC)
    recorded_at = now - datetime.timedelta(minutes=2)
    reason = "usageLimitExceeded" if engine == "codex" else antigravity_cli.describe_quota("Third-party quota reached.", None)
    until = now + datetime.timedelta(days=3)
    stop_reasons.record("execute", "delegate", limited, reason, now=recorded_at, retain_until=until)
    session = SessionState(session_id="s", cwd=".", engine="claude", model="old", model_type="execute")

    async def used() -> tuple[str, bool]:
        async with server_manager.AgentsServerManager() as manager:
            for name in ("claude", engine):
                _install_backend(manager, name, FakeBackend(manager.sessions, name))
            started = await manager.start("execute", "作業", str(tmp_path))
        return started["engine"], await configured_model.changed_model_error(session) is not None

    before = recorded_at.timestamp() - 60
    _observe(engine, 100, before)
    stopped = candidate_exclusions.current_stops("execute", "delegate", now=now)[limited]
    assert stopped.until == until, "回復の観測がない間は、解除の時刻まで外す"
    assert launch_admission.evaluate("execute")[0].candidate == _CLAUDE
    if engine == "agy":
        assert not configured_model.has_other_pass1_candidate(session)

    _observe(engine, 5, time.time())
    assert launch_admission.evaluate("execute")[0].candidate == limited
    assert configured_model.has_other_pass1_candidate(session)
    assert await used() == (engine, True)


@pytest.mark.parametrize("recorded", [False, True], ids=["起動前に外れた候補の記録", "起動できた候補の記録の削除"])
@pytest.mark.asyncio
async def test_a_locked_usage_database_does_not_fail_the_start(monkeypatch, tmp_path, recorded):
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [_CODEX, _CLAUDE])
    _atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "0", "codex_payg_weekly_budget_usd": "0"})
    if recorded:
        for candidate in (_CODEX, _CLAUDE):
            _record(candidate, "529")
    original = usage_observation.allocation_database

    def locked(root, *, write, best_effort=False):
        if write and not best_effort:
            raise usage_observation._DatabaseLockedError("database is locked")  # noqa: SLF001
        return original(root, write=write, best_effort=best_effort)

    monkeypatch.setattr(usage_observation, "allocation_database", locked)

    class _Missing(FakeBackend):
        async def start(self, *args, **kwargs):
            raise backends.StartCandidateUnavailable("candidateDependencyUnavailable")

    async with server_manager.AgentsServerManager() as manager:
        _install_backend(manager, "codex", (FakeBackend if recorded else _Missing)(manager.sessions, "codex"))
        _install_backend(manager, "claude", FakeBackend(manager.sessions, "claude"))
        started = await manager.start("execute", "作業", str(tmp_path))
    assert started["engine"] == ("codex" if recorded else "claude")
    stop_reasons.record("execute", "delegate", _CODEX, "拒否", now=datetime.datetime.now(datetime.UTC), scope="scope")
    model_catalog.save("agy", {"model": None}, started=time.time())
    assert model_catalog.cached("agy") == {"model": None}
