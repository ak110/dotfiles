import json
import sys

import pytest

from agent_toolkit._atk import lane_publication, trial_worktree
from agent_toolkit._atk.managed_temp import paths
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke


@pytest.mark.parametrize("mode", ("ready", "advanced", "during_verification", "failed"))
def test_publication_is_independent_of_lane_selection(tmp_path, capsys, monkeypatch, mode):
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    code = "raise SystemExit(7)" if mode == "failed" else "print('publication prepared')"
    (repo / "pyproject.toml").write_text(
        "[tool.agent-toolkit.lane-integration]\nverification = " + json.dumps([sys.executable, "-c", code]) + "\n",
        encoding="utf-8",
    )
    base = git_repository.commit_all(repo, "検証の設定")
    path = paths.temp_root() / "publication-candidate"
    trial = trial_worktree.create(repo, path, base=base, branch=True, hold=True)
    (path / "generated-version").write_text("1.0\n", encoding="utf-8")
    reviewed = git_repository.commit_all(path, "採番")
    if mode == "advanced":
        (repo / "other").write_text("他レーンの成果\n", encoding="utf-8")
        expected = git_repository.commit_all(repo, "別の統合")
    else:
        expected = reviewed if mode == "ready" else base
    if mode == "during_verification":
        original = lane_publication.run_command.execute

        def verify(*args, **kwargs):
            nonlocal expected
            (repo / "other").write_text("検証中に届いた別レーンの成果\n", encoding="utf-8")
            expected = git_repository.commit_all(repo, "並行する統合")
            return original(*args, **kwargs)

        monkeypatch.setattr(lane_publication.run_command, "execute", verify)
    args = (
        "integrate-publication",
        "--trial-id",
        trial.id,
        "--target-worktree",
        str(repo),
        "--reviewed-head",
        reviewed,
    )
    rc, result, stderr = _invoke(capsys, *args)
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == expected
    if mode == "ready":
        assert rc == 0 and result["integrated_head"] == reviewed and len(result["verification_records"]) == 1, stderr
        rc, result, stderr = _invoke(capsys, *args)
        assert rc == 0 and result["already_integrated"], stderr
    elif mode in {"advanced", "during_verification"}:
        assert rc == 1 and result["target_advanced"] == {"expected": base, "actual": expected}, stderr
    else:
        assert rc == 2 and "必須検証が終了7" in stderr
    assert trial_worktree.finish(trial.id, expected_path=path, consumed=True, discard=True).removed
