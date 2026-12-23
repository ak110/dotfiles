import os
import pathlib
import typing

import pytest

from agent_toolkit._atk.wi import lease
from agent_toolkit._testing import git_repository


def test_starts_since_reads_only_the_period_without_a_path_filter(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """期間の前の着手とほかのcommitは読まない。パスで絞ると全履歴の差分を調べて時間切れになる。  pyfltr: allow-comment"""
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main")
    for name, subject, at in (
        ("old.md", "chore: start processing 1 entry", 1_000),
        ("same.md", "chore: start processing 1 entry", 2_000),
        ("edited.md", "chore: edit wi item", 2_500),
        ("again.md", "chore: start processing 2 entries", 3_000),
    ):
        (notes / name).write_text(subject, encoding="utf-8")
        stamp = {"GIT_AUTHOR_DATE": f"@{at + 1_700_000_000} +0000", "GIT_COMMITTER_DATE": f"@{at + 1_700_000_000} +0000"}
        git_repository.commit_all(notes, subject, env={**os.environ, **stamp})
    commands: list[list[str]] = []
    real = lease._git_command.run

    def run(args: list[str], *rest: typing.Any, **options: typing.Any) -> typing.Any:
        commands.append(args)
        return real(args, *rest, **options)

    monkeypatch.setattr(lease._git_command, "run", run)
    assert lease.starts_since(notes, 1_700_002_000.5) == {"same.md": 1_700_002_000.0, "again.md": 1_700_003_000.0}
    assert commands and all("--" not in args for args in commands)
