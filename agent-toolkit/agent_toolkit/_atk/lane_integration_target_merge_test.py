import json
import pathlib
import sys

import pytest

from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_setup
from agent_toolkit._testing.lane_support import _create, _invoke


def _prepare(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, shared: str
) -> tuple[pathlib.Path, pathlib.Path, dict[str, object], pathlib.Path, str]:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(str(record["worktree"]))
    (worktree / "共有.txt").write_text("レーンの成果\n", encoding="utf-8")
    approved = git_repository.commit_all(worktree, "レーンの成果")
    (repo / shared).write_text("統合先の変更\n", encoding="utf-8")
    git_repository.commit_all(repo, "統合先の変更")
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps(
            {
                "plans": [],
                "wis": [{"name": "20261023-000000-001.md", "commands": []}],
                "verification": [[sys.executable, "-c", "pass"]],
            }
        ),
        encoding="utf-8",
    )
    return repo, worktree, record, manifest, approved


def test_merged_head_after_approval_integrates_without_new_approval(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, worktree, record, manifest, _approved = _prepare(tmp_path, monkeypatch, capsys, shared="other.txt")
    git_repository.run_git(worktree, "merge", "--no-edit", "main")
    merged = git_repository.git_output(worktree, "rev-parse", "HEAD")
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, merged))
    assert code == 0 and result["phase"] == "finalized", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == merged


def test_conflict_resolution_resumes_with_resolved_head(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, worktree, record, manifest, approved = _prepare(tmp_path, monkeypatch, capsys, shared="共有.txt")
    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, approved))
    assert code == 2 and "競合した: 共有.txt" in stderr and "--restart-review" in stderr, stderr
    (worktree / "共有.txt").write_text("レーンの成果\n統合先の変更\n", encoding="utf-8")
    git_repository.run_git(worktree, "add", "共有.txt")
    git_repository.run_git(worktree, "commit", "--no-edit")
    resolved = git_repository.git_output(worktree, "rev-parse", "HEAD")
    code, _result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, approved))
    assert code == 2 and "追随だけなら再レビューしない" in stderr and "--restart-review" in stderr
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, resolved), "--restart-review")
    assert code == 0 and result["phase"] == "finalized", stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == resolved
