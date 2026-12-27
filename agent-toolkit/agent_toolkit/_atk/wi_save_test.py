import datetime
import multiprocessing
import os
from pathlib import Path
from unittest import mock

import pytest

from agent_toolkit._atk import git_sync
from agent_toolkit._atk.wi import background_sync, mutations, sync
from agent_toolkit._common import atomic_file
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository as git

_NAMES = ["20260101-120000-001.md", "20260101-120000-002.md"]
_FIRST, _SECOND = (f"2026/01/{name}" for name in _NAMES)
_OTHER = "2026/01/20260101-120000-003.md"
_NOW = datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC)


def _repository(root: Path, state: str) -> Path:
    remote = git.init_bare_repository(root / "remote.git")
    body = f"---\ntarget_repo: github.com/example/repo\ntype: awi\nstate: {state}\n---\n本文\n"
    notes = git.init_repository(
        root / "notes",
        initial_branch="main",
        origin=str(remote),
        files=dict.fromkeys([_FIRST, _SECOND, _OTHER], body),
        commit_message="base",
    )
    git.run_git(notes, "push", "-u", "origin", "main")
    return notes


def _change(notes: Path, action: str, count: int) -> None:
    mutations.transition_entries(notes, action=action, filenames=_NAMES[:count], now=_NOW, force=action == "remove")


def _interrupt(notes: Path, action: str, count: int, at: str) -> None:
    replace = atomic_file.replace_file
    run = sync.run_git

    def after_write(source: str | Path, destination: Path) -> None:
        replace(source, destination)
        if at == "first" and destination == notes / _FIRST:
            os._exit(9)

    def after_git(args: list[str], cwd: Path, *, forward_error_output: bool = True) -> None:
        run(args, cwd, forward_error_output=forward_error_output)
        if args[0] == at:
            os._exit(9)

    with mock.patch.object(atomic_file, "replace_file", after_write), mock.patch.object(sync, "run_git", after_git):
        if at == "written":
            with mock.patch.object(git_sync, "commit_and_push", side_effect=lambda *_args, **_kwargs: os._exit(9)):
                _change(notes, action, count)
        else:
            _change(notes, action, count)


def _kill(notes: Path, at: str, action: str = "adopt", count: int = 2) -> None:
    process = multiprocessing.get_context("spawn").Process(target=_interrupt, args=(notes, action, count, at))
    process.start()
    process.join()
    assert process.exitcode == 9


@pytest.mark.parametrize(
    ("action", "state", "result", "count", "at"),
    [
        ("adopt", "inbox", "adopted", 2, "first"),
        ("adopt", "inbox", "adopted", 1, "written"),
        ("start-processing", "inbox", "processing", 2, "add"),
        ("start-processing", "inbox", "processing", 1, "first"),
        ("return-to-inbox", "processing", "inbox", 2, "written"),
        ("return-to-inbox", "processing", "inbox", 1, "add"),
        ("adopt", "inbox", "adopted", 2, "commit"),
    ],
)
def test_recover_and_retry(tmp_path: Path, action: str, state: str, result: str, count: int, at: str) -> None:
    notes = _repository(tmp_path, state)
    _kill(notes, at, action, count)
    assert background_sync.run(notes)
    if at != "commit":
        assert not git.git_output(notes, "status", "--porcelain")
        assert git.git_output(notes, "rev-parse", "HEAD") == git.git_output(tmp_path / "remote.git", "rev-parse", "main")
        _change(notes, action, count)
    assert not git.git_output(notes, "status", "--porcelain")
    for path in [_FIRST, _SECOND][:count]:
        remote = git.git_output(tmp_path / "remote.git", "show", f"main:{path}")
        assert f"state: {result}" in remote
        assert (notes / path).read_text(encoding="utf-8").strip() == remote


@pytest.mark.parametrize("restage", [False, True])
def test_preserve_manual_edits_and_index_separately(tmp_path: Path, restage: bool) -> None:
    notes = _repository(tmp_path, "inbox")
    for path in [_FIRST, _OTHER]:
        (notes / path).write_bytes((notes / path).read_bytes() + b"staged\r\n")
        git.run_git(notes, "add", path)
    git.run_git(notes, "rm", "--cached", _SECOND)
    before = git.git_output(notes, "ls-files", "-s")
    for path in [_FIRST, _SECOND, _OTHER]:
        (notes / path).write_bytes((notes / path).read_bytes() + b"draft\r\n")
    second = (notes / _SECOND).read_bytes()
    other = (notes / _OTHER).read_bytes()
    _kill(notes, "add")
    (notes / _FIRST).write_bytes(b"manual")
    if restage:
        git.run_git(notes, "add", _FIRST)
    (notes / "unrelated").write_bytes(b"unrelated")
    git.run_git(notes, "add", "unrelated")
    git.run_git(notes, "commit", "-m", "elsewhere", "--", "unrelated")
    with pytest.raises(ActionableError, match=_NAMES[0]):
        sync.synchronize(notes)
    assert (notes / _FIRST).read_bytes() == b"manual"
    assert (notes / _SECOND).read_bytes() == second
    assert (notes / _OTHER).read_bytes() == other
    if restage:
        assert git.git_output(notes, "show", f":{_FIRST}") == "manual"
        assert not git.git_output(notes, "ls-files", _SECOND)
    else:
        assert git.git_output(notes, "ls-files", "-s", "--", "2026") == before
    assert not git.git_output(notes, "diff", "HEAD^", "HEAD", "--", "2026")


def test_retry_without_background_sync(tmp_path: Path) -> None:
    notes = _repository(tmp_path, "inbox")
    other = notes / _OTHER
    other.write_bytes(other.read_bytes() + b"manual")
    _kill(notes, "written")
    _change(notes, "adopt", 2)
    for path in [_FIRST, _SECOND]:
        assert "state: adopted" in git.git_output(tmp_path / "remote.git", "show", f"main:{path}")
    assert other.read_bytes().endswith(b"manual")
    assert git.git_output(notes, "status", "--porcelain") == f"M {_OTHER}"


def test_restore_entry_and_attachment_after_remove(tmp_path: Path) -> None:
    notes = _repository(tmp_path, "inbox")
    attachment = notes / "attachments" / _NAMES[0][:-3] / "memo.txt"
    attachment.parent.mkdir(parents=True)
    attachment.write_bytes(b"memo")
    git.commit_all(notes, "attachment")
    git.run_git(notes, "push")
    _kill(notes, "add", action="remove")
    assert not attachment.exists()
    assert background_sync.run(notes)
    assert attachment.read_bytes() == b"memo"
    assert not git.git_output(notes, "status", "--porcelain")
