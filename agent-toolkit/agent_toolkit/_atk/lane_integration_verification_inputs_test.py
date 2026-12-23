from __future__ import annotations

import json
import pathlib
import sys

import pytest

from agent_toolkit._atk import lane_integration_steps, run_command
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_setup,
)
from agent_toolkit._testing.lane_support import _create, _invoke


@pytest.mark.parametrize("fixed", [True, False])
def test_restart_review_hands_previous_failure_to_project_verification_of_fixed_candidate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fixed: bool
) -> None:
    """失敗後に直した候補の再開では前回の実行記録を渡し、直していなければ統合先を進めない。  pyfltr: allow-comment"""
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    seen = tmp_path / "seen"
    project = [
        sys.executable,
        "-c",
        "from pathlib import Path; import os, sys; seen = Path(sys.argv[1]); "
        "seen.write_text((seen.read_text() if seen.exists() else '') "
        f"+ os.environ.get('{lane_integration_steps.PREVIOUS_RECORD_ENV}', '-') + '\\n'); "
        "raise SystemExit(0 if Path('fixed').exists() else 1)",
        str(seen),
    ]
    (worktree / "pyproject.toml").write_text(
        "[tool.agent-toolkit.lane-integration]\nverification = " + json.dumps(project) + "\n", encoding="utf-8"
    )
    head = git_repository.commit_all(worktree, "合成候補の必須検証")
    code, failed, stderr = _invoke(capsys, *_integration_args(record, repo, head), "--run-verification")
    assert code != 0 and failed["failed_step"] == "verification-project-0", stderr
    previous = failed["results"]["verification-project-0"]["record_path"]
    receipt = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["integration"]["results"]
    for result in (failed["results"], receipt):
        measured = result["verification-project-0"]
        assert measured["timing"]["started_at"] and measured["timing"]["elapsed"] > 0
        assert measured["argv_digest"].startswith("sha256-json-v1:")
    target = git_repository.git_output(repo, "rev-parse", "HEAD")
    (worktree / ("fixed" if fixed else "other")).write_text("", encoding="utf-8")
    repaired = git_repository.commit_all(worktree, "失敗の修正")

    args = (*_integration_args(record, repo, repaired), "--restart-review", "--run-verification")
    code, resumed, stderr = _invoke(capsys, *args)

    assert seen.read_text(encoding="utf-8").splitlines() == ["-", previous]
    result = resumed["results"]["verification-project-0"]
    assert result["narrowed_from"] == previous
    if fixed:
        assert code == 0 and resumed["phase"] == "finalized", stderr
        return
    assert code != 0 and resumed["failed_step"] == "verification-project-0", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target


@pytest.mark.parametrize(("name", "same"), [("UPDATE_DOTFILES_RUN_ID", True), ("PATH", False)])
def test_narrowing_compares_conditions_like_reuse(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str, same: bool
) -> None:
    """失敗後の試験の絞り込みも、起動ごとの値の違いだけでは条件を変えたと扱わない。  pyfltr: allow-comment"""
    monkeypatch.setenv(name, "first")
    record = tmp_path / "record.json"
    record.write_text(json.dumps({"execution_conditions": run_command.execution_conditions()}), encoding="utf-8")
    monkeypatch.setenv(name, "second")
    assert lane_integration_steps._same_conditions(str(record), None) is same
