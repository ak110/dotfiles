import pathlib
import subprocess

import pytest

from agent_toolkit._git import release_content
from agent_toolkit._testing import git_repository


def _repository(tmp_path: pathlib.Path) -> pathlib.Path:
    return git_repository.init_repository(
        tmp_path / "repo", initial_branch="main", files={"a.txt": "a\n"}, commit_message="init"
    )


def test_resolution_only_in_the_merge_commit_is_unreleased(tmp_path):
    repo = _repository(tmp_path)
    released, candidate = git_repository.diverging_resolutions(repo)

    assert git_repository.git_output(repo, "rev-list", "--count", "--no-merges", f"{released}..{candidate}") == "0"
    assert release_content.unreleased(repo, released, candidate) is True


def test_release_merged_back_into_the_candidate_is_not_unreleased(tmp_path):
    repo = _repository(tmp_path)
    git_repository.run_git(repo, "branch", "develop")
    released = git_repository.commit_all(repo, "chore(release): 採番")
    git_repository.run_git(repo, "checkout", "--quiet", "develop")
    git_repository.run_git(repo, "merge", "--quiet", "--no-ff", "--no-edit", released)
    candidate = git_repository.git_output(repo, "rev-parse", "HEAD")

    assert release_content.unreleased(repo, released, candidate) is False
    assert release_content.unreleased(repo, released, released) is False


def test_new_commit_and_released_only_change(tmp_path):
    repo = _repository(tmp_path)
    git_repository.run_git(repo, "branch", "develop")
    (repo / "a.txt").write_text("hotfix\n", encoding="utf-8")
    released = git_repository.commit_all(repo, "fix: 公開先だけの修正")
    git_repository.run_git(repo, "checkout", "--quiet", "develop")
    behind = git_repository.git_output(repo, "rev-parse", "HEAD")
    assert release_content.unreleased(repo, released, behind) is False
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    candidate = git_repository.commit_all(repo, "feat: 新規")
    assert release_content.unreleased(repo, released, candidate) is True
    with pytest.raises(subprocess.CalledProcessError):
        release_content.unreleased(repo, released, "no-such-revision")
