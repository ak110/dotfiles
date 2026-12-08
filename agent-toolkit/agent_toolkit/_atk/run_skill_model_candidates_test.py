"""run-skillの起動前確認で、解決できないCodexの候補だけを外して残りの候補で起動する。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import typing

import pytest

from agent_toolkit._atk import outcome, run_skill
from agent_toolkit._atk.wi import submit
from agent_toolkit._common import codex_models, next_action, session_activity, session_review
from agent_toolkit._testing.run_skill_support import (
    _engine_env,
    _Env,
    _log_files,
    _records,
    _run,
    set_orchestrate_environment,
)

__all__ = ["_engine_env"]

_CANDIDATES = "claude:opus[1m]/medium,codex:sol/medium"
_NO_SOL_CATALOG = [{"model": "gpt-6-terra", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}]
_NO_SOL_REASON = "Codex App Serverのmodel/listに利用可能なsol系列がありません"


def _catalog_without_sol(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_models, "list_models", lambda **_kwargs: _NO_SOL_CATALOG)


def _assert_started_with_claude(env: _Env, reason: str) -> None:
    (session,) = _records(env, "session")
    assert session["name"] == "claude"
    assert "opus[1m]" in session["argv"]
    (log_path,) = _log_files(env)
    log = log_path.read_text(encoding="utf-8")
    (line,) = [item for item in log.splitlines() if item.startswith("起動候補から外した: ")]
    assert "codex:sol/medium" in line and reason in line
    assert "run-skill-preflight-model-config" not in log


def _assert_no_exclusion_report(env: _Env) -> None:
    notes = pathlib.Path(env.repo.parent / "notes")
    assert not [path for path in notes.rglob("*.md") if "codex:sol" in path.read_text(encoding="utf-8")]


@pytest.mark.parametrize("candidates", [_CANDIDATES, "codex:sol/medium,claude:opus[1m]/medium"])
def test_unresolvable_codex_candidate_is_excluded_and_claude_starts(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], candidates: str
) -> None:
    set_orchestrate_environment(monkeypatch, candidates)
    _catalog_without_sol(monkeypatch)

    code, _out, err = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)

    assert code == 0, err
    _assert_started_with_claude(engine_env, _NO_SOL_REASON)
    _assert_no_exclusion_report(engine_env)


def test_catalog_failure_excludes_family_candidate_and_claude_starts(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    set_orchestrate_environment(monkeypatch, _CANDIDATES)

    def fail(**_kwargs: object) -> list[dict[str, typing.Any]]:
        raise next_action.ActionableError(
            "Codexの利用可能モデル一覧を取得できません: Codex App Serverを起動できません: 合成の失敗",
            next_action="`codex login status`で`codex`へのログインを確認して再実行する",
        )

    monkeypatch.setattr(codex_models, "list_models", fail)

    code, _out, err = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)

    assert code == 0, err
    _assert_started_with_claude(engine_env, "Codexの利用可能モデル一覧を取得できません")


def test_all_candidates_unresolvable_fails_preflight_with_each_reason(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    set_orchestrate_environment(monkeypatch, "codex:sol/medium,codex:terra/max")
    _catalog_without_sol(monkeypatch)

    code, _out, err = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)

    assert code == 2
    assert outcome.FAILURE_PREFIX in err
    assert _NO_SOL_REASON in err and "reasoning effort max" in err
    assert "atk config set orchestrate_model <候補列>" in err
    assert not _records(engine_env, "session")
    (log_path,) = _log_files(engine_env)
    log = log_path.read_text(encoding="utf-8")
    assert "終了状態: run-skill-preflight-model-config: " in log
    assert _NO_SOL_REASON in log and "reasoning effort max" in log


def test_submit_launch_excludes_unresolvable_codex_candidate(engine_env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    set_orchestrate_environment(monkeypatch, _CANDIDATES)
    _catalog_without_sol(monkeypatch)
    args = argparse.Namespace(
        skill=submit.SKILL,
        args="独立WI受付の合成入力",
        launch=submit._LAUNCH,  # pylint: disable=protected-access
        target_repo=str(engine_env.repo),
        work_dir=None,
        timeout=60,
        resume=None,
        lock_timeout=0,
        log_path=None,
    )

    run_skill.dispatch(args)

    assert not getattr(args, "batch_failure", None)
    _assert_started_with_claude(engine_env, _NO_SOL_REASON)


@pytest.mark.cpu_limit(1.0, reason="実prepare・偽ホストの子プロセス・実Gitの報告同期を通してbatchの完了を検収する。")
def test_review_session_batch_runs_when_sol_family_is_missing(
    engine_env: _Env,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_toolkit._atk.run_skill_state_test import (  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
        _prepare_batch_run,
    )

    monkeypatch.setattr(session_activity, "host_processes", lambda: ())
    session_id, _notes, _remote = _prepare_batch_run(engine_env, tmp_path, monkeypatch)
    set_orchestrate_environment(monkeypatch, _CANDIDATES)
    _catalog_without_sol(monkeypatch)

    code, _out, err = _run(["agent-toolkit:review-session", "--args", "batch"], capsys)

    assert code == 0, err
    (manifest_path,) = (session_review.directory() / "runs").glob("*.json")
    manifest: dict[str, typing.Any] = session_review.read(manifest_path)
    assert [item["session_id"] for item in manifest["prepared"]] == [session_id]
    assert manifest["analysis_succeeded"] and manifest["status"] == "completed"
    assert not session_review.pending()
    _assert_started_with_claude(engine_env, _NO_SOL_REASON)


def test_shared_row_key_added_by_newer_version_does_not_fail_preflight(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """新しい版が共有設定の行へ足したキーがあっても、起動前確認でorchestrateのモデル設定を読める。  pyfltr: allow-comment"""
    set_orchestrate_environment(monkeypatch, "claude:opus[1m]/medium")
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL")
    notes = engine_env.repo.parent / "notes"
    table = {"codex:a": {"codex_usage_limit_wait": "always", "codex_future_guard": "true"}}
    settings = {"orchestrate_model": "claude:opus[1m]/medium", "account_settings": json.dumps(table)}
    (notes / "atk-config.json").write_text(json.dumps(settings) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(notes), "add", "atk-config.json"], check=True)
    subprocess.run(["git", "-C", str(notes), "commit", "-qm", "settings"], check=True)

    code, _out, err = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)

    assert code == 0, err
    (session,) = _records(engine_env, "session")
    assert session["name"] == "claude"
    (log_path,) = _log_files(engine_env)
    assert "run-skill-preflight-model-config" not in log_path.read_text(encoding="utf-8")
