import datetime
import multiprocessing
import os
from pathlib import Path
from unittest import mock

import pytest

from agent_toolkit._atk import git_sync_lock
from agent_toolkit._atk.wi import attachments, batch, bulk_sync, mutations, restore, sync, uwi, uwi_thread
from agent_toolkit._atk.wi.mutations import targets
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._common import wi_archive
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository

_AWI = "20260101-120000-001.md"
_UWI = "20260101-120000-002.md"
_REPO = "github.com/owner/repo"
_TEXT = f"---\ntype: awi\nstate: adopted\ntarget_repo: {_REPO}\n---\n元の本文\n"
_LOCAL = sync.Storage(local_only=True)
_NOW = datetime.datetime(2026, 1, 1, 12, tzinfo=datetime.UTC)


@pytest.fixture
def notes(tmp_path: Path) -> Path:
    thread = uwi_thread.new_report_thread("# 報告: 結果\n\n確認済み").render()
    content = f"---\ntype: uwi\nstate: rejected\ntarget_repo: {_REPO}\n---\n{thread}"
    root = init_repository(
        tmp_path / "notes",
        files={
            f"2026/01/{_AWI}": _TEXT,
            f"2026/01/{_UWI}": content,
            f"attachments/{_AWI[:-3]}/memo.txt": "資料",
        },
        commit_message="完了",
    )
    items = {}
    for name, kind, state in [(_AWI, "awi", "adopted"), (_UWI, "uwi", "rejected")]:
        path = f"2026/01/{name}"
        items[name] = wi_archive.Record(
            path,
            git_output(root, "rev-parse", "HEAD"),
            git_output(root, "rev-parse", f"HEAD:{path}"),
            {"type": kind, "state": state, "target_repo": _REPO},
            False,
            None,
            "過去の採否",
        )
        (root / path).unlink()
    ledger = wi_archive.ledger_path(root, "202601")
    ledger.parent.mkdir()
    ledger.write_bytes(wi_archive.encode(items))
    commit_all(root, "退避")
    return root


@pytest.mark.parametrize(("action", "destination"), [("return-to-inbox", "inbox"), ("hold", "hold")])
def test_reopen(notes: Path, action: str, destination: str) -> None:
    mutations.transition_entries(notes, action=action, filenames=[_AWI[:-3]], state="adopted", now=_NOW, storage=_LOCAL)
    assert set(git_output(notes, "diff", "--name-only", "HEAD^", "HEAD").splitlines()) == {
        f"2026/01/{_AWI}",
        "wi-archive/202601.json",
    }
    assert set(wi_archive.records(notes)) == {_UWI}
    text = git_output(notes, "show", f"HEAD:2026/01/{_AWI}")
    assert f"state: {destination}" in text and "元の本文" in text
    assert attachments.read_attachment(notes, _AWI, "memo.txt")[0].decode() == "資料"


def test_answer_and_conflict(notes: Path) -> None:
    with pytest.raises(RuntimeError, match="編集中"):
        uwi.answer_uwi(notes, filename=_UWI, answer="追伸", expected_content="古い内容", storage=_LOCAL)
    assert not git_output(notes, "status", "--porcelain")
    assert uwi.answer_uwi(notes, filename=_UWI, answer="追伸", storage=_LOCAL)
    text = git_output(notes, "show", f"HEAD:2026/01/{_UWI}")
    assert "追伸" in text and "state: inbox" in text
    assert set(wi_archive.records(notes)) == {_AWI}


def test_reject_overwrite(notes: Path) -> None:
    path = notes / "2026/01" / _AWI
    path.write_text("未保存", encoding="utf-8")
    with pytest.raises(ActionableError, match="競合"):
        mutations.transition_entries(notes, action="hold", filenames=[_AWI], state="adopted", now=_NOW, storage=_LOCAL)
    assert path.read_text(encoding="utf-8") == "未保存"
    assert _AWI in wi_archive.records(notes)


@pytest.mark.parametrize("length", [0, 20, None], ids=["empty", "part", "whole"])
def test_reopen_after_interruption(notes: Path, length: int | None) -> None:
    path = notes / "2026/01" / _AWI
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_TEXT.encode()[:length])
    mutations.transition_entries(notes, action="return-to-inbox", filenames=[_AWI], state="adopted", now=_NOW, storage=_LOCAL)
    assert set(wi_archive.records(notes)) == {_UWI}
    text = path.read_text(encoding="utf-8")
    assert "state: inbox" in text and "元の本文" in text
    assert not git_output(notes, "status", "--porcelain")


@pytest.mark.parametrize("edited", [False, True])
def test_commit_after_interruption_keeps_one_place(notes: Path, edited: bool) -> None:
    path = notes / "2026/01" / _AWI
    path.parent.mkdir(parents=True, exist_ok=True)
    text = _TEXT.replace("adopted", "inbox") if edited else _TEXT
    path.write_text(text, encoding="utf-8")
    targets.commit_entries(notes)
    assert path.exists() == edited
    assert set(wi_archive.records(notes)) == ({_UWI} if edited else {_AWI, _UWI})
    assert not git_output(notes, "status", "--porcelain")


class _Killed(BaseException):
    pass


@pytest.mark.parametrize("phase", ["edited", "ledger"])
def test_retry_reopening_with_journal(notes: Path, phase: str) -> None:
    target = (restore.Restoration, "changes") if phase == "edited" else (sync, "commit_and_push")

    def reopen() -> None:
        mutations.transition_entries(
            notes, action="return-to-inbox", filenames=[_AWI], state="adopted", now=_NOW, storage=_LOCAL
        )

    with mock.patch.object(*target, side_effect=_Killed), pytest.raises(_Killed):
        reopen()
    assert uwi.answer_uwi(notes, filename=_UWI, answer="追伸", storage=_LOCAL)
    assert set(wi_archive.records(notes)) == {_AWI}
    assert not (notes / "2026/01" / _AWI).exists()
    reopen()
    assert not wi_archive.records(notes)
    assert "state: inbox" in git_output(notes, "show", f"HEAD:2026/01/{_AWI}")
    assert not git_output(notes, "status", "--porcelain")


@pytest.fixture(name="interrupted", params=["edited", "ledger"])
def _interrupted_without_journal(notes: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Path:
    def kill(*_args: object, **_kwargs: object) -> None:
        raise _Killed

    target = (restore.Restoration, "changes") if request.param == "edited" else (sync, "commit_and_push")
    with monkeypatch.context() as patch, pytest.raises(_Killed):
        patch.setattr(git_sync_lock, "journal_for", lambda _path: None)
        patch.setattr(*target, kill)
        mutations.transition_entries(
            notes, action="return-to-inbox", filenames=[_AWI], state="adopted", now=_NOW, storage=_LOCAL
        )
    assert "state: inbox" in (notes / "2026/01" / _AWI).read_text(encoding="utf-8")
    assert (_AWI in wi_archive.records(notes)) == (request.param == "edited")
    return notes


def test_next_operation_saves_the_interrupted_one(interrupted: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert uwi.answer_uwi(interrupted, filename=_UWI, answer="追伸", storage=_LOCAL)
    warning = capsys.readouterr().err
    assert _AWI in warning and "次の操作: " in warning
    assert not wi_archive.records(interrupted)
    assert not git_output(interrupted, "status", "--porcelain")
    assert "state: inbox" in git_output(interrupted, "show", f"HEAD:2026/01/{_AWI}")
    assert "追伸" in git_output(interrupted, "show", f"HEAD:2026/01/{_UWI}")


def test_same_item_after_interruption_is_named(interrupted: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        mutations.transition_entries(
            interrupted, action="return-to-inbox", filenames=[_AWI], state="adopted", now=_NOW, storage=_LOCAL
        )
    message = capsys.readouterr().err
    assert f"保存した: {_AWI}" in message and "atk wi show" in message
    assert set(wi_archive.records(interrupted)) == {_UWI}
    assert "state: inbox" in git_output(interrupted, "show", f"HEAD:2026/01/{_AWI}")
    assert not git_output(interrupted, "status", "--porcelain")


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_save_warns_about_broken_ledger(notes: Path, committed: bool, capsys: pytest.CaptureFixture[str]) -> None:
    ledger = wi_archive.ledger_path(notes, "202601")
    original = ledger.read_bytes()
    ledger.write_bytes(b"[]")
    if committed:
        commit_all(notes, "破損した台帳")
        ledger.write_bytes(original)
    head = git_output(notes, "rev-parse", "HEAD")
    with sync.repo_lock(notes):
        restore.save_interrupted(notes)
    warning = capsys.readouterr().err
    target = "HEAD:wi-archive/202601.json" if committed else str(ledger)
    assert "警告: " in warning and target in warning and "形式が不正" in warning
    assert "次の操作: " in warning and "Git履歴" in warning
    assert git_output(notes, "rev-parse", "HEAD") == head
    assert ledger.read_bytes() == (original if committed else b"[]")


def test_external_commit_warns_when_duplicate_check_fails(notes: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ledger = wi_archive.ledger_path(notes, "202601")
    ledger.write_bytes(b"[]")
    assert targets.commit_entries(notes).changed
    warning = capsys.readouterr().err
    assert "警告: " in warning and str(ledger) in warning and "形式が不正" in warning
    assert "次の操作: " in warning and "Git履歴" in warning


def test_unrelated_edit_is_not_saved_by_an_operation(notes: Path) -> None:
    other = notes / "2026/01/20260101-120000-003.md"
    other.write_text(_TEXT, encoding="utf-8")
    commit_all(notes, "追加")
    other.write_text(_TEXT + "編集中", encoding="utf-8")
    mutations.transition_entries(notes, action="hold", filenames=[_AWI], state="adopted", now=_NOW, storage=_LOCAL)
    assert git_output(notes, "status", "--porcelain").split() == ["M", f"2026/01/{other.name}"]


def test_batch_name_conflict(notes: Path) -> None:
    text = f"### {_AWI}\n{_TEXT}"
    assert batch.add_batch_entries(notes, texts=[text], now=_NOW, storage=_LOCAL) == ([], [_AWI], [])
    changed = text.replace("元の本文", "別の本文")
    with pytest.raises(WebInputError, match="決められません"):
        batch.add_batch_entries(notes, texts=[changed], now=_NOW, storage=_LOCAL)
    mapping, _, _ = batch.add_batch_entries(notes, texts=[changed], now=_NOW, storage=_LOCAL, resolutions={_AWI: "distinct"})
    assert mapping == [(_AWI, "20260101-120000-003.md")]
    assert set(wi_archive.records(notes)) == {_AWI, _UWI}


def test_bulk_remove(notes: Path) -> None:
    with sync.repo_lock(notes):
        bulk_sync.remove_candidates(notes, [(notes / "2026/01" / _AWI, _REPO, _TEXT, "adopted", "awi")], note=None)
    assert not attachments.paths(notes, _AWI)
    assert set(wi_archive.records(notes)) == {_UWI}


def test_terminal_edit(notes: Path) -> None:
    assert mutations.edit_entry_content(
        notes,
        state="adopted",
        draft=None,
        filename=_AWI,
        content=_TEXT.replace("元の本文", "訂正した本文"),
        allow_terminal=True,
        expected_content=_TEXT,
        storage=_LOCAL,
    )
    assert "訂正した本文" in git_output(notes, "show", f"HEAD:2026/01/{_AWI}")
    assert set(wi_archive.records(notes)) == {_UWI}


def test_remove_one(notes: Path) -> None:
    mutations.transition_entries(notes, action="remove", filenames=[_AWI], now=_NOW, storage=_LOCAL)
    assert not attachments.paths(notes, _AWI)
    assert set(wi_archive.records(notes)) == {_UWI}


def _stop_reopening(notes: Path) -> None:
    run = sync.run_git

    def after_add(args: list[str], cwd: Path, *, forward_error_output: bool = True) -> None:
        run(args, cwd, forward_error_output=forward_error_output)
        if args[0] == "add":
            os._exit(9)

    with mock.patch.object(sync, "run_git", after_add):
        mutations.transition_entries(notes, action="hold", filenames=[_AWI], state="adopted", now=_NOW, storage=_LOCAL)


@pytest.mark.parametrize("edited", [False, True])
def test_interrupted_reopening_restores_ledger_before_retry(notes: Path, edited: bool) -> None:
    head = git_output(notes, "rev-parse", "HEAD")
    process = multiprocessing.get_context("spawn").Process(target=_stop_reopening, args=(notes,))
    process.start()
    process.join()
    assert process.exitcode == 9
    assert set(wi_archive.records(notes)) == {_UWI}
    path = notes / "2026/01" / _AWI
    if edited:
        text = path.read_bytes() + b"manual"
        path.write_bytes(text)
        for _ in range(2):
            with pytest.raises(ActionableError, match=_AWI):
                uwi.answer_uwi(notes, filename=_UWI, answer="追伸", storage=_LOCAL)
            assert git_output(notes, "rev-parse", "HEAD") == head
            assert set(wi_archive.records(notes)) == {_AWI, _UWI}
            assert path.read_bytes() == text
        path.rename(notes.parent / _AWI)
    mutations.transition_entries(notes, action="hold", filenames=[_AWI], state="adopted", now=_NOW, storage=_LOCAL)
    assert git_output(notes, "rev-parse", "HEAD^") == head
    assert set(wi_archive.records(notes)) == {_UWI}
    assert "state: hold" in path.read_text(encoding="utf-8")
    assert not git_output(notes, "status", "--porcelain")
