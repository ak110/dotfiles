import pathlib
import typing

import pytest

from agent_toolkit._atk import lane_records
from agent_toolkit._common import process_tree
from agent_toolkit._git import command as git_command


def test_cleanup_reports_git_timeout_as_unreadable_repository(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def stalled(command: list[str], **_kwargs: typing.Any) -> typing.NoReturn:
        raise process_tree.CommandTimeoutError(command, 30)

    monkeypatch.setattr(git_command, "_launch", stalled)
    record = {"repo": str(tmp_path / "missing"), "common_dir": str(tmp_path), "worktree": str(tmp_path / "lane")}
    with pytest.raises(ValueError, match="同じリポジトリを照会できない.*timed out after 30"):
        lane_records.cleanup_repository(record)
