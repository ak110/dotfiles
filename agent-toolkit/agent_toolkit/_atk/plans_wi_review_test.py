import pathlib
from collections.abc import Iterable

import pytest

from agent_toolkit._atk import git_sync, plans_wi_review
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._plan import locations
from agent_toolkit._testing import git_repository

_TABLE = "wi-0123456789ab-20261226-000000-001.exec-review.tsv"
_SIBLING = "wi-0123456789ab-20261226-000000-001.similar-review.md"


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path) -> pathlib.Path:
    return git_repository.init_repository(tmp_path / "notes", commit_message="初期")


def _write(**contents: str) -> pathlib.Path:
    root = locations.working_lists_root(None, "plans")
    root.mkdir(parents=True, exist_ok=True)
    for key, text in contents.items():
        (root / {"table": _TABLE, "sibling": _SIBLING}[key]).write_text(text, encoding="utf-8")
    return root / _TABLE


def _archive(notes: pathlib.Path, table: pathlib.Path) -> tuple[pathlib.Path, ...]:
    result = plans_wi_review.archive_review(notes, "plans", table, skip_push=True)
    return tuple(notes / path for path in result["paths"])


def test_removed_sibling_is_also_removed_from_the_saved_record(notes: pathlib.Path) -> None:
    table, sibling = _archive(notes, _write(table="1回目", sibling="類似"))
    assert (table.name, sibling.read_text(encoding="utf-8")) == (_TABLE, "類似")

    _archive(notes, _write(table="2回目"))

    assert table.read_text(encoding="utf-8") == "2回目"
    assert not sibling.exists()
    assert not git_repository.git_output(notes, "status", "--porcelain")
    assert git_repository.git_output(notes, "ls-files", "plans").splitlines() == [table.relative_to(notes).as_posix()]


@pytest.mark.parametrize("staged", [False, True])
def test_removal_is_committed_when_the_previous_save_stopped_before_the_commit(
    notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, staged: bool
) -> None:
    table, _sibling = _archive(notes, _write(table="1回目", sibling="類似"))
    working = _write(table="2回目")
    (locations.working_lists_root(None, "plans") / _SIBLING).unlink(missing_ok=True)

    def stop(root: pathlib.Path, _message: str, paths: Iterable[str], **_options: object) -> None:
        if staged:
            git_repository.run_git(root, "add", "--all", "--", *paths)
        raise RuntimeError("止まった")

    with monkeypatch.context() as patched:
        patched.setattr(git_sync, "commit_and_push", stop)
        with pytest.raises(RuntimeError, match="止まった"):
            _archive(notes, working)
    _archive(notes, working)

    assert not git_repository.git_output(notes, "status", "--porcelain")
    assert git_repository.git_output(notes, "ls-files", "plans").splitlines() == [table.relative_to(notes).as_posix()]


def test_non_regular_destination_is_refused_before_anything_is_written(notes: pathlib.Path) -> None:
    (table,) = _archive(notes, _write(table="1回目"))
    table.with_name(_SIBLING).mkdir()
    working = _write(table="2回目", sibling="類似")

    with pytest.raises(WebInputError, match="通常ファイルではありません"):
        _archive(notes, working)

    assert table.read_text(encoding="utf-8") == "1回目"
    assert working.read_text(encoding="utf-8") == "2回目"


def test_uncommitted_saved_edit_is_not_overwritten(notes: pathlib.Path) -> None:
    (table,) = _archive(notes, _write(table="1回目"))
    table.write_text("人の編集", encoding="utf-8")

    with pytest.raises(WebInputError, match="内容の異なるファイル"):
        _archive(notes, _write(table="2回目"))

    assert table.read_text(encoding="utf-8") == "人の編集"


def test_local_save_is_refused_during_a_rebase(notes: pathlib.Path) -> None:
    (table,) = _archive(notes, _write(table="1回目"))
    (notes / ".git" / "rebase-merge").mkdir()
    working = _write(table="2回目")

    with pytest.raises(git_sync.RebaseInProgressError):
        _archive(notes, working)

    assert table.read_text(encoding="utf-8") == "1回目"
    assert working.is_file()
