"""別々のクローンが同じ秒にWIを追加した時の、名前と同期を確かめる。  pyfltr: allow-comment"""

import datetime
import pathlib

import pytest

from agent_toolkit._atk import git_sync
from agent_toolkit._atk.wi import add, batch, filenames, sync
from agent_toolkit._testing import git_repository

_NOW = datetime.datetime(2026, 12, 21, 13, 21, 49, tzinfo=datetime.UTC)
_SECOND = "20261221-132149"


def _clones(root: pathlib.Path) -> list[pathlib.Path]:
    remote = git_repository.init_bare_repository(root / "remote.git")
    seed = git_repository.init_repository(root / "euryale", initial_branch="main", origin=str(remote), files={".gitkeep": ""})
    git_repository.commit_all(seed, "initial")
    git_repository.run_git(seed, "push", "--quiet", "-u", "origin", "main")
    git_repository.run_git(root, "clone", "--quiet", "--branch", "main", str(remote), "circe")
    return [seed, root / "circe"]


def _add(notes: pathlib.Path, *titles: str) -> list[str]:
    with sync.repo_lock(notes):
        written = add.add_entries_locked(
            notes,
            parsed_messages=[({}, f"# {title}\n") for title in titles],
            target_repo="github.com/example/app",
            source="test",
            now=_NOW,
            entry_type="awi",
            scope=None,
            question_type=None,
            choices=None,
        )
        git_repository.commit_all(notes, "追加")
    return [name for name, _text in written]


def test_same_second_adds_on_two_clones_keep_both_names(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = _clones(tmp_path)
    names = []
    for clone, first in zip(notes, (137, 642), strict=True):
        monkeypatch.setattr(filenames.random, "randint", lambda _low, _high, first=first: first)
        monkeypatch.setattr(filenames, "_first_seq", _FIRST_SEQ)
        names += _add(clone, "1件目", "2件目")
        names += _add(clone, "同じ秒の次の追加")
    assert names == [f"{_SECOND}-{seq}.md" for seq in (137, 138, 139, 642, 643, 644)]
    for clone in (*notes, notes[0]):
        with sync.repo_lock(clone):
            sync.pull(clone)
            sync.push_pending_commits(clone)
        assert not git_sync.is_rebase_in_progress(clone)
    assert all(filenames.existing_entry_filenames(clone) == set(names) for clone in notes)


def test_batch_renumbering_uses_the_same_first_number(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(filenames, "_first_seq", lambda: 642)
    entry = batch.BatchEntry(original_name="20261201-000000-001.md", frontmatter={}, raw_text="", body="")
    assigned = batch._assign_filenames(tmp_path, [entry], existing={entry.original_name}, now=_NOW, case_sensitive=True)
    assert assigned == {entry.original_name: f"{_SECOND}-642.md"}


def test_first_number_leaves_room_for_following_entries() -> None:
    drawn = {_FIRST_SEQ() for _ in range(200)}
    assert len(drawn) > 1 and min(drawn) >= 1 and max(drawn) <= 900


_FIRST_SEQ = filenames._first_seq
"""共通の隔離が001へ固定する前の、製品の選び方。  pyfltr: allow-comment"""
