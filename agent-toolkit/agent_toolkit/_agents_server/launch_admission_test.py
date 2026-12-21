"""表示の判定（`launch_admission.evaluate`）と実際の起動が、同じ入力で同じ候補を選ぶ。  pyfltr: allow-comment

変更前は、表示が除外の記録を最終の除外とし、全滅時の記録の解除・利用枠の記録の再試行・支払いの順・接続限定を
扱わなかったため、「どの候補も今は起動できない」と出た時に実際はClaudeが起動していた。
"""

from __future__ import annotations

import argparse
import datetime
import json

import pytest

from agent_toolkit._agents_server import launch_admission, session_errors
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.manager_exclusions_test import _exhaust_codex_weekly_reserve, _SubscriptionLimitedBackend
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk import config_usage_view
from agent_toolkit._atk.loop import supervisor_audit
from agent_toolkit._common import claude_quota_guard, connection_limit, unavailable_candidates
from agent_toolkit._testing.agents_server_support import FakeBackend, _install_backend

pytestmark = pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")

_CLAUDE = ("claude", "opus[1m]", "medium")
_CODEX = ("codex", "gpt-test", "medium")


def _record(candidate: tuple[str, str, str], reason: str) -> None:
    unavailable_candidates.record_unavailable_candidate(
        "execute", "delegate", candidate, reason, now=datetime.datetime.now(datetime.UTC)
    )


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
        return {"engine": response.get("engine"), "status": response["status"], "claude_modes": claude.payg_modes}


def _displayed() -> tuple[str | None, list[str]]:
    row = config_usage_view._with_admissions({"stage": "execute", "candidates": "", "origin": "user"})  # noqa: SLF001
    return row.get("next"), [item["candidate"] for item in row.get("excluded", [])]


@pytest.mark.parametrize(
    ("scenario", "expected_next", "expected_engine", "expected_modes"),
    [
        # Codexが上限、Claudeに429:five_hourの記録。起動は記録した候補をサブスクリプションで試し直す。  pyfltr: allow-comment
        ("recorded-retry", "claude:opus[1m]/medium", "claude", ["exclude"]),
        # Claudeの週の利用枠が上限で、従量課金の週予算が残る。起動はClaudeを従量課金の巡で起動する。  pyfltr: allow-comment
        ("payg-pass", "claude:opus[1m]/medium（従量課金）", "claude", ["only"]),
        # 全候補に記録がある。起動は記録で外さずに先頭から試す（全滅時の解除）。  pyfltr: allow-comment
        ("all-recorded", "claude:opus[1m]/medium", "claude", ["exclude"]),
        # 起点がClaudeのサブスクリプションに限られている。Codexの候補は試さない。  pyfltr: allow-comment
        ("connection-limit", "claude:opus[1m]/medium", "claude", ["all"]),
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
        monkeypatch.setenv(connection_limit.ENV, "claude:subscription")
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: candidates)
    _atk_config.save_mutable_settings(settings)

    displayed, _excluded = _displayed()
    started = await _start(tmp_path)

    assert displayed == expected_next
    assert (started["engine"], started["status"]) == (expected_engine, "running")
    assert started["claude_modes"] == expected_modes
    # 監査役も同じ結果を使い、起動できる候補があれば尽きたとしない。  pyfltr: allow-comment
    assert supervisor_audit._execution_exhausted(0.0) is False  # noqa: SLF001


@pytest.mark.asyncio
async def test_display_shows_no_candidate_when_the_start_fails(monkeypatch, tmp_path):
    """記録した候補の再試行も外れる時は、表示も起動もどの候補も使わない。  pyfltr: allow-comment"""
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [_CLAUDE, _CODEX])
    _atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "0", "codex_payg_weekly_budget_usd": "0"})
    _exhaust_codex_weekly_reserve()
    _record(_CLAUDE, "429:five_hour")
    now = datetime.datetime.now(datetime.UTC).timestamp()
    # Claudeの週の利用枠も上限に達している。  pyfltr: allow-comment
    from agent_toolkit._agents_server.claude_quota_guard_test import _record_claude_weekly

    _record_claude_weekly(monkeypatch, percent=100.0, remaining_seconds=3600, now=int(now))

    displayed, excluded = _displayed()
    started = await _start(tmp_path)

    assert displayed is None
    assert set(excluded) == {"claude:opus[1m]/medium", "codex:gpt-test/medium"}
    assert started["status"] == "failed"
    assert supervisor_audit._execution_exhausted(0.0) is True  # noqa: SLF001


def test_display_returns_the_known_review_time_without_saving(monkeypatch):
    """表示の判定は、Claudeの解除見込みとCodexの上限のリセットを見直しの時刻として返し、保存しない。  pyfltr: allow-comment

    変更前は、表示（record=False）では解除見込みを捨て、Codexの上限でも見直しの時刻が空だった。
    """
    from agent_toolkit._agents_server.claude_quota_guard_test import _record_claude_weekly

    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [_CLAUDE, _CODEX])
    _atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "0", "codex_payg_weekly_budget_usd": "0"})
    _exhaust_codex_weekly_reserve()
    week = 7 * 86400
    now = int(datetime.datetime.now(datetime.UTC).timestamp())
    # 週の30%の経過で使用率60%（ペース超過）。解除見込みは週の60%の経過の時点。  pyfltr: allow-comment
    _record_claude_weekly(monkeypatch, percent=60.0, remaining_seconds=int(week * 0.7), now=now)
    recorded: list[object] = []
    monkeypatch.setattr(claude_quota_guard, "record_quota_block", lambda *args: recorded.append(args))

    admissions = {item.candidate: item for item in launch_admission.evaluate("execute")}

    claude, codex = admissions[_CLAUDE], admissions[_CODEX]
    assert claude.blocked is not None and codex.blocked is not None
    assert claude.retry_at is not None and abs(claude.retry_at.timestamp() - (now + week * 0.3)) <= 120
    assert codex.retry_at is not None and codex.retry_at.timestamp() > now
    # 除外の期限は保存しない。  pyfltr: allow-comment
    assert claude.blocked.retain_until is None
    assert not recorded
    assert not unavailable_candidates.load_unavailable_candidates(
        "execute", "delegate", now=datetime.datetime.now(datetime.UTC)
    )
    lines = config_usage_view.stage_model_lines()
    assert any(line.startswith("  外れる候補: claude:opus[1m]/medium") and "見直し" in line for line in lines)
    assert any(line.startswith("  外れる候補: codex:gpt-test/medium") and "見直し" in line for line in lines)


@pytest.mark.parametrize("scenario", ["claude-reached", "codex-limit"])
@pytest.mark.asyncio
async def test_process_loop_status_shows_the_same_stage_rows_as_config_usage(monkeypatch, tmp_path, capsys, scenario):
    """`process-loop status`（`--json`も）は`config usage`と同じ工程別の行を出し、起動はその候補を使う。  pyfltr: allow-comment

    変更前の`process-loop status`はClaudeの保護の1行だけで、工程別の次の候補と外れる候補を示さなかった。
    """

    from agent_toolkit._agents_server.claude_quota_guard_test import _record_claude_weekly
    from agent_toolkit._atk.loop import cli, runner, service
    from agent_toolkit._atk.serve import process_loop_status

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
    monkeypatch.setattr(process_loop_status, "collect", lambda *_args, **_kwargs: {})

    usage_rows = config_usage_view.stage_model_lines()
    cli.print_status(local=True)
    text = capsys.readouterr().out
    cli.print_status_json(tmp_path, argparse.Namespace(at=None, previous=None, local=True))
    data = json.loads(capsys.readouterr().out)
    started = await _start(tmp_path)

    assert f"  新しい作業の起動: {expected}" in usage_rows
    for line in usage_rows:
        assert f"  {line}" in text.splitlines()
    (execute,) = [row for row in data["stages"] if row["stage"] == "execute"]
    assert execute["next"] == expected
    assert execute["excluded"] and all(item["candidate"] != expected for item in execute["excluded"])
    assert started["engine"] == expected.split(":", 1)[0]
