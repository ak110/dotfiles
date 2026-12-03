"""lane integrateの計画最終化が、計画の検査を計画の`target_repo`の作業ツリーで行うことを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import sys

import pytest

from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_selection
from agent_toolkit._testing.lane_support import _create, _invoke

_PROBE = (
    "import os,pathlib,sys; a=sys.argv[1:]; w=pathlib.Path(a[a.index('--work-dir')+1]).resolve(); "
    "sys.exit(0 if w == pathlib.Path(os.getcwd()).resolve() == pathlib.Path(a[-2]).resolve() else 7)"
)


def _plan(path: pathlib.Path, target_repo: pathlib.Path) -> pathlib.Path:
    path.write_text(
        f"---\nlaunch_route: process-wi\ntarget_repo: {target_repo}\nrelated_wis:\n  - 20261023-000000-001.md\n---\n\n# 計画\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("declared", ["inner", "unrelated"])
@pytest.mark.cpu_limit(3.0, reason="実Gitの統合と、計画の検査の作業ツリーの選択を確かめる。")
def test_plan_check_runs_in_plan_target_repo(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], declared: str
) -> None:
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selected, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    inner = tmp_path / "inner"
    git_repository.run_git(repo, "worktree", "add", "--quiet", "--detach", str(inner))
    unrelated = git_repository.init_repository(tmp_path / "unrelated", initial_branch="main", commit_message="別")
    expected = inner if declared == "inner" else worktree
    plan = _plan(tmp_path / "plan.md", inner if declared == "inner" else unrelated)
    prior = _plan(tmp_path / "prior.md", repo)
    head = git_repository.commit_all(worktree, "成果")
    check = [
        sys.executable,
        "-c",
        _PROBE,
        "wi-processing-list-check",
        "--",
        "--prior-plan",
        str(prior),
        "--work-dir",
        str(worktree),
    ]
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps(
            {
                "plans": [{"name": "plan.md", "commands": [[*check, str(expected), str(plan)]]}],
                "wis": [{"name": "20261023-000000-001.md", "commands": []}],
                "verification": [],
            }
        ),
        encoding="utf-8",
    )

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))

    assert code == 0 and result["phase"] == "finalized", stderr
