import pathlib
import subprocess
import typing

import pytest

from agent_toolkit._atk import config_repositories, config_settings, lane_records
from agent_toolkit._common import process_tree
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository


def test_cleanup_reports_git_timeout_as_unreadable_repository(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def stalled(command: list[str], **_kwargs: typing.Any) -> typing.NoReturn:
        raise process_tree.CommandTimeoutError(command, 30)

    monkeypatch.setattr(git_command, "_launch", stalled)
    record = {"repo": str(tmp_path / "missing"), "common_dir": str(tmp_path), "worktree": str(tmp_path / "lane")}
    with pytest.raises(ValueError, match="同じリポジトリを照会できない.*timed out after 30"):
        lane_records.cleanup_repository(record)


@pytest.mark.parametrize("stalled_query", ["rev-parse", "branch.local-develop.remote", "branch.local-develop.merge"])
def test_git_timeout_is_not_taken_for_an_unregistered_branch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stalled_query: str
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", commit_message="初版")
    registered = config_repositories.BranchSettings(("develop",), "develop", {})
    location = config_repositories.locate(repo)
    assert location is not None
    monkeypatch.setattr(config_settings, "repository_branch_settings", lambda **_kwargs: {location.repo_id: registered})
    assert lane_records.registered_branch(repo, "local-develop") == "local-develop"
    git_repository.run_git(repo, "config", "branch.local-develop.remote", "origin")
    git_repository.run_git(repo, "config", "branch.local-develop.merge", "refs/heads/develop")
    assert lane_records.registered_branch(repo, "local-develop") == "develop"
    assert lane_records.branch_scope(repo, "develop") is not None
    launch = git_command._launch

    def stalled(command: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[bytes]:
        if stalled_query in command:
            raise process_tree.CommandTimeoutError(command, 30)
        return launch(command, **kwargs)

    monkeypatch.setattr(git_command, "_launch", stalled)
    with pytest.raises(subprocess.TimeoutExpired):
        lane_records.registered_branch(repo, "local-develop")
    if stalled_query == "rev-parse":
        with pytest.raises(subprocess.TimeoutExpired):
            lane_records.branch_scope(repo, "develop")
