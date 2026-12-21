"""活動中の担当が公開CLIで配分を更新し、認証や実費なしで別プロセスの起動先を確かめる。  pyfltr: allow-comment"""

import json
import time

import pytest

from agent_toolkit._atk import config_settings, usage_control, usage_refresh
from agent_toolkit._common import model_catalog, usage_allocation, usage_demand, usage_observation
from agent_toolkit._testing.config_support import _main
from agent_toolkit._testing.limit_policies import review_fields
from agent_toolkit._testing.run_skill_support import _engine_env, _records, _run

__all__ = ["_engine_env"]


def _prepare(monkeypatch, weekly, *, reset_in=86400):
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL")
    monkeypatch.setattr(model_catalog, "cached", lambda engine: {"gpt-6-astra": ["high"]} if engine == "codex" else None)
    now = time.time()
    store = usage_control.local_store()
    row = usage_allocation.Observation(
        engine="codex",
        account="fixture",
        observed_at=now,
        windows=(usage_observation.QuotaWindow("codex", "fixture", "codex:secondary", weekly, now + reset_in, now),),
    )
    assert store.record_inputs(store.snapshot().revisions, permissions=(), observations=(row,))
    usage_refresh.record_claude_report(
        {
            "rate_limits": {
                "limits": [{"kind": "weekly_all", "percent": 30, "resets_at": now + 86400}],
                "extra_usage": {"is_enabled": False},
            }
        },
        account="fixture",
        contract="team",
    )


def _review(tmp_path, capsys, action, *args):
    assert _main(tmp_path, "config", "allocation", action, *args) == 0
    return json.loads(capsys.readouterr().out)


def _save(tmp_path, capsys, review, reason, engine, model):
    source = tmp_path / "decision.json"
    # Claudeの`reserve_percent`は判定に使わないため、取り置かない値を保存する。  pyfltr: allow-comment
    reserve = None
    decision = {
        "reason": reason,
        **review_fields(reserve),
        "next_review_at": time.time() + 120,
        "candidates": [
            {
                "engine": engine,
                "account": "fixture",
                "stage": "orchestrate",
                "model": model,
                "payment": "subscription",
                "effort": "high",
            }
        ],
    }
    source.write_text(json.dumps({"claim": review["claim"], "decision": decision}), encoding="utf-8")
    saved = _review(tmp_path, capsys, "commit", "--decision-file", str(source))
    assert saved["current"] and saved["reason"] == reason
    assert saved["stage_candidates"][0]["model"] == model
    assert next(row for row in saved["limits"] if row["engine"] == "claude")["reserve_percent"] == reserve


def test_manual_demand_and_rework_change_the_next_launch(engine_env, tmp_path, monkeypatch, capsys):
    _prepare(monkeypatch, 95)
    monkeypatch.setattr(
        usage_demand,
        "forecast",
        lambda: {
            "manual_half_hours_last_day": 3,
            "matching_half_hours": 2,
            "manual_window_percent": 24.5,
        },
    )
    review = _review(tmp_path, capsys, "claim", "--work-revision", "週前半・小修正")
    assert "suggested_reserve_percent" not in review["demand"]["claude"]
    assert review["snapshot"]["observations"][0]["windows"][0]["used_percent"] == 95
    _save(
        tmp_path,
        capsys,
        review,
        "手動利用のためClaudeを25%残し、新版Astraを評判から暫定採用。残り5%で小修正を先行",
        "codex",
        "gpt-6-astra",
    )
    args = ["--target-repo", str(engine_env.repo), "my-skill"]
    code, _, error = _run(args, capsys)
    assert code == 0, error
    assert [r["name"] for r in _records(engine_env, "session")] == ["codex"]
    review = _review(tmp_path, capsys, "claim", "--work-revision", "金曜の重要修正・手戻り2回")
    _save(
        tmp_path,
        capsys,
        review,
        "月曜公開に必要な金曜修正を優先。Astraで手戻り2回のため次版前倒しをやめOpusで精度を取る",
        "claude",
        "opus",
    )
    monkeypatch.setenv("FAKE_SESSION_EXIT", "1")
    assert _run(args, capsys)[0] != 0
    initial = _records(engine_env, "session")[-1]
    assert initial["name"] == "claude" and "opus" in initial["argv"]
    monkeypatch.setenv("FAKE_SESSION_EXIT", "0")
    code, _, error = _run(["--resume", initial["env"]["AGENT_TOOLKIT_RUN_SKILL_ID"]], capsys)
    assert code == 0, error
    assert [r["name"] for r in _records(engine_env, "session")] == ["codex", "claude", "claude"]


@pytest.mark.parametrize("seat", ["standard", "premium"])
def test_team_subscription_without_credits_selects_included_model(engine_env, tmp_path, monkeypatch, capsys, seat):
    monkeypatch.setitem(config_settings.MODEL_DEFAULTS, "orchestrate_model", "claude:opus/high,claude:fable/high")
    _prepare(monkeypatch, 100)
    now = time.time()
    limits = [{"kind": "weekly_all", "percent": 30, "resets_at": now + 86400}]
    if seat == "premium":
        limits.append(
            {"kind": "weekly_scoped", "percent": 0, "resets_at": now + 86400, "scope": {"model": {"display_name": "Fable"}}}
        )
    usage_refresh.record_claude_report(
        {"rate_limits": {"limits": limits, "extra_usage": {"is_enabled": False}}}, account="fixture", contract="team"
    )
    review = _review(tmp_path, capsys, "claim", "--work-revision", f"Team {seat}・月曜公開前の確認")
    windows = review["demand"]["windows"]["claude"]
    assert next(w for w in windows if w["window_id"] == "weekly_all")["used_percent"] == 30
    scoped = any("Fable" in w["scope"] for w in windows)
    assert scoped == (seat == "premium")
    model = "fable" if scoped else "opus"
    reason = "premiumのFable分は共通週の内数として使う" if scoped else "standardではクレジットを使えないためOpusで公開を確認"
    _save(tmp_path, capsys, review, reason, "claude", model)
    code, _, error = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)
    assert code == 0, error
    [started] = _records(engine_env, "session")
    assert started["name"] == "claude" and model in started["argv"]
    assert not any(r["connection"] == "payg" for r in _records(engine_env, "session"))


def test_expiring_quota_does_not_start_work_without_an_invocation(engine_env, tmp_path, monkeypatch, capsys):
    _prepare(monkeypatch, 15, reset_in=180)
    review = _review(tmp_path, capsys, "claim", "--work-revision", "失効前・重要修正は確認待ち")
    window = review["snapshot"]["observations"][0]["windows"][0]
    assert 0 < window["resets_at"] - time.time() < 180
    _save(tmp_path, capsys, review, "確認前の修正は手戻りが大きい。失効を許容して入力を待つ", "codex", "gpt-6-astra")
    assert _review(tmp_path, capsys, "claim")["claim"] is None
    assert not _records(engine_env, "session")
    review = _review(tmp_path, capsys, "claim", "--work-revision", "独立して進められる再現試験が到着")
    _save(
        tmp_path,
        capsys,
        review,
        "回答待ちの間に失効前の枠で独立した再現試験を先行。重要修正の品質を保つ",
        "codex",
        "gpt-6-astra",
    )
    code, _, error = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)
    assert code == 0, error
    [started] = _records(engine_env, "session")
    assert started["name"] == "codex" and "gpt-6-astra" in started["argv"]


def test_standard_team_rejects_fable_charged_as_subscription(engine_env, tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(config_settings.MODEL_DEFAULTS, "orchestrate_model", "claude:opus/high,claude:fable/high")
    _prepare(monkeypatch, 100)
    review = _review(tmp_path, capsys, "claim")
    decision = {
        "reason": "Teamの共通枠だけを観測",
        **review_fields(),
        "next_review_at": time.time() + 120,
        "candidates": [
            {
                "engine": "claude",
                "account": "fixture",
                "stage": "orchestrate",
                "model": "fable",
                "payment": "subscription",
                "effort": "high",
            }
        ],
    }
    source = tmp_path / "decision.json"
    source.write_text(json.dumps({"claim": review["claim"], "decision": decision}), encoding="utf-8")
    assert _main(tmp_path, "config", "allocation", "commit", "--decision-file", str(source)) == 2
    assert "Fable" in capsys.readouterr().err
    assert not _records(engine_env, "session")
