import pathlib

from agent_toolkit._atk import lane_records
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke


def _release_repository(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="develop", commit_message="初期状態")
    (repo / "version").write_text("1.0.0\n", encoding="utf-8")
    cut = git_repository.commit_all(repo, "リリース候補")
    lane_records.git(repo, "branch", "release/test", cut)
    (repo / "feature").write_text("リリース後の統合\n", encoding="utf-8")
    git_repository.commit_all(repo, "リリース中の統合")
    lane_records.git(repo, "switch", "--quiet", "release/test")
    (repo / "version").write_text("1.1.0\n", encoding="utf-8")
    release = git_repository.commit_all(repo, "採番")
    lane_records.git(repo, "switch", "--quiet", "develop")
    return repo, release


def test_merge_release_keeps_integrations_and_adds_release(tmp_path, capsys):
    repo, release = _release_repository(tmp_path)
    develop = lane_records.git(repo, "rev-parse", "HEAD")
    arguments = ("merge-release", "--target-worktree", str(repo), "--release-head", release)

    rc, result, stderr = _invoke(capsys, *arguments)

    assert rc == 0, stderr
    assert result["merged_head"] == lane_records.git(repo, "rev-parse", "HEAD")
    assert lane_records.git(repo, "rev-parse", "HEAD^1", "HEAD^2").splitlines() == [develop, release]
    assert (repo / "version").read_text(encoding="utf-8") == "1.1.0\n"
    assert (repo / "feature").exists()
    rc, again, stderr = _invoke(capsys, *arguments)
    assert rc == 0, stderr
    assert again == {"merged_head": result["merged_head"], "already_merged": True}


def test_merge_release_refuses_dirty_target_and_leaves_it_unchanged(tmp_path, capsys):
    repo, release = _release_repository(tmp_path)
    develop = lane_records.git(repo, "rev-parse", "HEAD")
    (repo / "feature").write_text("未commitの変更\n", encoding="utf-8")

    rc, _, stderr = _invoke(capsys, "merge-release", "--target-worktree", str(repo), "--release-head", release)

    assert rc == 2 and "未commitまたは未追跡の変更" in stderr
    assert lane_records.git(repo, "rev-parse", "HEAD") == develop


def test_merge_release_aborts_conflict_without_moving_target(tmp_path, capsys):
    repo, release = _release_repository(tmp_path)
    (repo / "version").write_text("1.0.1\n", encoding="utf-8")
    develop = git_repository.commit_all(repo, "developで同じ行を変更")

    rc, _, stderr = _invoke(capsys, "merge-release", "--target-worktree", str(repo), "--release-head", release)

    assert rc == 2 and "競合" in stderr
    assert lane_records.git(repo, "rev-parse", "HEAD") == develop
    assert lane_records.git(repo, "status", "--porcelain") == ""
