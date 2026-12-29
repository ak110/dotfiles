import pathlib
import subprocess

import pytest

from agent_toolkit._atk.wi import progress_source
from agent_toolkit._testing import git_repository


def _write(notes: pathlib.Path, number: int, state: str, *extra: str) -> pathlib.Path:
    path = notes / "2026" / "12" / f"20261201-000000-{number:03}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ("target_repo: github.com/example/foo", "type: awi", f"state: {state}", *extra)
    path.write_text("---\n" + "\n".join(fields) + f"\n---\n\n# 題名{number}\n\n本文{number}\n", encoding="utf-8")
    return path


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(progress_source, "_SAVE_THRESHOLD", 2)
    monkeypatch.setattr(progress_source, "_READ_BATCH", 2)
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="空のキュー")
    for number in range(1, 7):
        _write(notes, number, "adopted" if number % 2 else "rejected")
    _write(notes, 7, "inbox", "depends_on:", "- 20261201-000000-003.md")
    git_repository.commit_all(notes, "WI")
    return notes


@pytest.fixture(name="read_counts")
def _read_counts(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    counts: list[int] = []
    original = progress_source._run

    def run(notes: pathlib.Path, args: list[str], *, request: bytes | None = None) -> bytes:
        if request is not None:
            counts.append(request.count(b"\n"))
        return original(notes, args, request=request)

    monkeypatch.setattr(progress_source, "_run", run)
    return counts


def _summary(notes: pathlib.Path) -> dict[str, tuple[str, str | None, bool]]:
    _, entries = progress_source.committed_entries(notes)
    return {path.name[-6:-3]: (state, kind, "本文" in text) for path, _, text, state, kind in entries}


def test_closed_bodies_are_read_once_while_active_and_dependency_bodies_stay_available(
    notes: pathlib.Path, read_counts: list[int]
) -> None:
    first = _summary(notes)
    assert sum(read_counts) == 7
    read_counts.clear()

    second = _summary(notes)

    assert sum(read_counts) == 2
    assert {name: row[:2] for name, row in second.items()} == {name: row[:2] for name, row in first.items()}
    assert [name for name, row in second.items() if row[2]] == ["003", "007"]


def test_committed_scan_skips_unknown_state(notes, capsys):
    path = _write(notes, 8, "future")
    git_repository.commit_all(notes, "未知の状態")
    records = _summary(notes)
    assert "008" not in records and records["007"][0] == "inbox"
    assert path.name in capsys.readouterr().err


def test_reopened_wi_is_read_from_the_new_content(notes: pathlib.Path) -> None:
    _summary(notes)
    _write(notes, 1, "inbox")
    git_repository.commit_all(notes, "戻す")

    assert _summary(notes)["001"] == ("inbox", "awi", True)


def test_timed_out_first_read_resumes_from_what_was_read(
    notes: pathlib.Path, read_counts: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    counted = progress_source._run

    def run(notes: pathlib.Path, args: list[str], *, request: bytes | None = None) -> bytes:
        if request is not None and len(read_counts) == 2:
            raise subprocess.TimeoutExpired(args, 5.0)
        return counted(notes, args, request=request)

    with monkeypatch.context() as patched:
        patched.setattr(progress_source, "_run", run)
        with pytest.raises(subprocess.TimeoutExpired):
            progress_source.committed_entries(notes)
    read_counts.clear()

    assert len(_summary(notes)) == 7
    assert sum(read_counts) == 4


def test_damaged_saved_headers_are_read_again(notes: pathlib.Path) -> None:
    expected = _summary(notes)
    progress_source._closed_headers_path().write_text('{"version": 1, "headers": {"a": 1}}', encoding="utf-8")

    assert _summary(notes) == expected
