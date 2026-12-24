import datetime
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from agent_toolkit._atk import git_sync
from agent_toolkit._atk.wi import archive, archive_writer, background_sync, conflict_copy, mutations, sync, uwi, uwi_thread
from agent_toolkit._atk.wi.mutations import targets
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_archive import records
from agent_toolkit._testing.git_repository import (
    commit_all,
    git_output,
    init_bare_repository,
    init_repository,
    run_git,
)
from agent_toolkit._testing.git_repository import leaf_git_commands as leaf_git_commands

pytestmark = pytest.mark.usefixtures("leaf_git_commands")
_NOW = datetime.datetime(2027, 1, 3, tzinfo=datetime.UTC)
_REPO = "github.com/owner/repo"
_LOCAL = sync.Storage(local_only=True)
_UWI = "20260101-010101-009.md"
_CLOSED = "adopted_at: '2026-12-01T00:00:00Z'\nstate: adopted"


def _name(number: int) -> str:
    return f"20260101-010101-{number:03}.md"


def _path(notes: Path, name: str) -> Path:
    return notes / "2026/01" / name


def _awi(number: int) -> str:
    return f"---\ntype: awi\ntarget_repo: {_REPO}\n{_CLOSED}\n---\n# 項目{number}\n\n本文{number}\n"


@pytest.fixture(name="clones")
def _clones(tmp_path: Path) -> tuple[Path, Path]:
    origin = init_bare_repository(tmp_path / "remote")
    thread = uwi_thread.new_report_thread("# 報告: 結果\n\n確認済み").render()
    files = {f"2026/01/{_name(number)}": _awi(number) for number in range(1, 6)}
    files[f"2026/01/{_UWI}"] = f"---\ntype: uwi\ntarget_repo: {_REPO}\nstate: adopted\n---\n{thread}"
    first = init_repository(
        tmp_path / "first",
        initial_branch="main",
        origin=str(origin),
        files=files,
        commit_message="初期",
        env={**os.environ, "GIT_COMMITTER_DATE": "2026-11-20T01:02:03Z"},
    )
    run_git(first, "push", "-u", "origin", "main")
    second = tmp_path / "second"
    run_git(tmp_path, "clone", str(origin), str(second))
    return first, second


def _reopen(notes: Path, name: str) -> None:
    mutations.transition_entries(notes, action="return-to-inbox", filenames=[name], state="adopted", now=_NOW, storage=_LOCAL)


def _reply(notes: Path, text: str) -> None:
    assert uwi.answer_uwi(notes, filename=_UWI, answer=text, storage=_LOCAL)


def _append(notes: Path, name: str, text: str) -> None:
    path = _path(notes, name)
    path.write_text(path.read_text(encoding="utf-8") + f"\n{text}\n", encoding="utf-8")
    commit_all(notes, "追記")


def _live(notes: Path) -> dict[str, str]:
    return {path.name: path.read_text(encoding="utf-8") for path in _path(notes, "").glob("*.md")}


def _assert_shared(first: Path, second: Path) -> None:
    assert background_sync.run(first)
    assert git_output(first, "rev-parse", "HEAD") == git_output(second, "rev-parse", "HEAD")
    for clone in (first, second):
        assert not git_output(clone, "status", "--porcelain")
        live, archived = _live(clone).keys(), records(clone).keys()
        assert not live & archived
        assert live | archived == {*(_name(number) for number in range(1, 6)), _UWI}


def _worker(notes: Path) -> None:
    assert background_sync.run(notes), background_sync.read_status(notes)


@pytest.mark.parametrize("synchronize", [_worker, sync.synchronize], ids=["worker", "explicit"])
def test_changes_made_before_receiving_the_archive(clones: tuple[Path, Path], synchronize: Callable[[Path], object]) -> None:
    first, second = clones
    assert archive_writer.run(first, _NOW)
    _reopen(second, _name(1))
    _reply(second, "追伸の返事")
    _append(second, _name(2), "閉じたままの訂正")
    _append(second, _name(1), "再開の後の追記")
    expected = _live(second)

    synchronize(second)

    _assert_shared(first, second)
    changed = {_name(1), _name(2), _UWI}
    assert _live(first) == {name: expected[name] for name in changed}
    assert "追伸の返事" in _live(first)[_UWI] and "state: inbox" in _live(first)[_name(1)]
    assert archive.bodies(first, records(first))[_name(3)] == _awi(3)


@pytest.mark.parametrize(
    ("beside", "attached_first"),
    [("archive", False), ("reopen", True), ("reopen", False), ("reply", True), ("reply", False)],
)
def test_attachment_added_beside_a_move_leaves_one_place(clones: tuple[Path, Path], beside: str, attached_first: bool) -> None:
    first, second = clones
    name = _UWI if beside == "reply" else _name(1)
    if beside != "archive":
        assert archive_writer.run(first, _NOW)
        _worker(first)
        _worker(second)
    folder = second / "attachments" / name.removesuffix(".md")
    folder.mkdir(parents=True)
    (folder / "note.txt").write_text("後からの添付", encoding="utf-8")
    commit_all(second, "添付")
    if attached_first:
        _worker(second)
    if beside == "archive":
        assert archive_writer.run(first, _NOW)
    elif beside == "reopen":
        _reopen(first, name)
    else:
        _reply(first, "返事")
    _worker(first)
    _worker(second)

    _assert_shared(first, second)
    assert name in (_live(first) if beside != "archive" else records(first))
    assert (first / folder.relative_to(second) / "note.txt").read_text(encoding="utf-8") == "後からの添付"


def test_reopen_is_not_written_into_a_similar_new_item(clones: tuple[Path, Path]) -> None:
    first, second = clones
    assert archive_writer.run(first, _NOW)
    new, content = _add_similar_item(first)
    _reopen(second, _name(1))

    _worker(second)

    _assert_shared(first, second)
    assert new.read_text(encoding="utf-8") == content
    assert "state: inbox" in _live(first)[_name(1)]


@pytest.mark.parametrize("number", [2, 3, 5], ids=["adjacent", "apart", "last"])
def test_two_clones_reopen_different_items_of_one_month(clones: tuple[Path, Path], number: int) -> None:
    first, second = clones
    assert archive_writer.run(first, _NOW)
    _worker(second)
    _reopen(first, _name(1))
    _worker(first)
    _reopen(second, _name(number))

    _worker(second)

    _assert_shared(first, second)
    assert _live(first).keys() == {_name(1), _name(number)}
    assert all("state: inbox" in text for text in _live(first).values())


def test_reopen_overlaps_a_new_archive_of_the_month(clones: tuple[Path, Path]) -> None:
    first, second = clones
    _append(first, _name(2), "期限より後に閉じる")
    text = _path(first, _name(2)).read_text(encoding="utf-8")
    _path(first, _name(2)).write_text(text.replace("2026-12-01", "2027-01-01"), encoding="utf-8")
    commit_all(first, "閉じた日時を後へ移す")
    run_git(first, "push")
    assert archive_writer.run(first, _NOW)
    _worker(second)
    assert archive_writer.run(first, _NOW + datetime.timedelta(days=60))
    _reopen(second, _name(1))
    _reopen(second, _name(3))

    _worker(second)

    _assert_shared(first, second)
    assert _live(first).keys() == {_name(1), _name(3)}


def test_append_archived_with_the_upstream_append_keeps_both(clones: tuple[Path, Path]) -> None:
    first, second = clones
    _append(first, _name(1), "上流の追記")
    run_git(first, "push")
    assert archive_writer.run(first, _NOW)
    _append(second, _name(1), "手元の追記")

    _worker(second)

    _assert_shared(first, second)
    assert _live(first) == {_name(1): _awi(1) + "\n上流の追記\n\n手元の追記\n"}


def test_same_archived_item_reopened_twice_keeps_both_appends(clones: tuple[Path, Path]) -> None:
    first, second = clones
    assert archive_writer.run(first, _NOW)
    _worker(second)
    for notes, text in ((first, "上流の追記"), (second, "手元の追記")):
        _reopen(notes, _name(1))
        _append(notes, _name(1), text)
    _worker(first)

    _worker(second)

    _assert_shared(first, second)
    text = _live(first)[_name(1)]
    assert "上流の追記" in text and "手元の追記" in text and "state: inbox" in text


def test_reopen_survives_closing_and_archiving_again(clones: tuple[Path, Path]) -> None:
    first, second = clones
    assert archive_writer.run(first, _NOW)
    _worker(second)
    _reopen(first, _name(1))
    _path(first, _name(1)).write_text(_awi(1) + "\n上流の追記\n", encoding="utf-8")
    commit_all(first, "閉じ直す")
    _worker(first)
    assert archive_writer.run(first, _NOW)
    mutations.transition_entries(
        second, action="hold", filenames=[_name(1)], state="adopted", now=_NOW, note="保留の理由", storage=_LOCAL
    )

    _worker(second)

    _assert_shared(first, second)
    assert "上流の追記" in _live(first)[_name(1)] and "state: hold" in _live(first)[_name(1)]


@pytest.mark.parametrize("remover", ["upstream", "local"])
def test_reopen_wins_over_removal_of_the_archived_item(clones: tuple[Path, Path], remover: str) -> None:
    first, second = clones
    assert archive_writer.run(first, _NOW)
    _worker(second)
    removing, reopening = (first, second) if remover == "upstream" else (second, first)
    mutations.transition_entries(removing, action="remove", filenames=[_name(1)], now=_NOW, storage=_LOCAL)
    _reopen(removing, _name(2))
    _reopen(reopening, _name(1))
    _reopen(reopening, _name(3))
    _worker(first)

    _worker(second)

    _assert_shared(first, second)
    assert _live(first).keys() == {_name(1), _name(2), _name(3)}


def _copies(notes: Path, name: str) -> list[str]:
    return [
        (notes / "attachments" / name[:-3] / copy).read_text(encoding="utf-8") for copy in conflict_copy.pending(notes, name)
    ]


def test_two_replies_to_one_archived_item_keep_both_versions(clones: tuple[Path, Path]) -> None:
    first, second = clones
    assert archive_writer.run(first, _NOW)
    _worker(second)
    _reply(first, "上流の返事")
    _worker(first)
    _reply(second, "手元の返事")

    _worker(second)

    _assert_shared(first, second)
    (copy,) = _copies(first, _UWI)
    assert "上流の返事" in _live(first)[_UWI] and "手元の返事" in copy
    assert records(first).keys() == {_name(number) for number in range(1, 6)}


def _add_similar_item(notes: Path) -> tuple[Path, str]:
    path = notes / "2027/01/20270103-000000-001.md"
    path.parent.mkdir(parents=True)
    content = _awi(1).replace("# 項目1", "# 新しい項目")
    path.write_text(content, encoding="utf-8")
    commit_all(notes, "新しいWI")
    run_git(notes, "push")
    return path, content


def _conflicting_replies(first: Path, second: Path) -> None:
    _reply(second, "手元の返事")
    _reply(first, "上流の返事")
    mutations.transition_entries(first, action="adopt", filenames=[_UWI], now=_NOW.replace(year=2026, month=11), storage=_LOCAL)
    _worker(first)
    assert archive_writer.run(first, _NOW)
    assert _UWI in records(first)


def test_unsaved_file_and_similar_item_are_kept(clones: tuple[Path, Path]) -> None:
    first, second = clones
    assert archive_writer.run(first, _NOW)
    new, content = _add_similar_item(first)
    _reopen(second, _name(1))
    (second / "plans").mkdir()
    (second / "plans/memo.md").write_text("書きかけ", encoding="utf-8")
    with git_sync.repo_lock(second):
        sync.pull(second)
    assert git_output(second, "status", "--porcelain", "--untracked-files=all") == "?? plans/memo.md"

    targets.commit_entries(second)

    _assert_shared(first, second)
    assert new.read_text(encoding="utf-8") == content
    assert "state: inbox" in _live(first)[_name(1)]


@pytest.mark.parametrize("name", ["__pycache__/a.pyc", "attachments/__pycache__/a.pyc", "memo.txt"])
def test_untracked_files_outside_the_queue_neither_block_nor_are_sent(clones: tuple[Path, Path], name: str) -> None:
    first, second = clones
    _append(first, _name(1), "上流の追記")
    run_git(first, "push")
    _append(second, _name(2), "手元の追記")
    stray = second / name
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_text("無関係", encoding="utf-8")

    _worker(second)
    result = targets.commit_entries(second)

    assert not result.changed and stray.exists()
    assert name not in git_output(second, "ls-tree", "-r", "--name-only", "origin/main").splitlines()
    assert "手元の追記" in git_output(second, "show", f"origin/main:2026/01/{_name(2)}")


def test_conflict_beside_an_archive_keeps_every_other_item(clones: tuple[Path, Path]) -> None:
    first, second = clones
    _conflicting_replies(first, second)
    new, content = _add_similar_item(first)
    _reopen(second, _name(1))
    _reopen(second, _name(2))

    _worker(second)

    _assert_shared(first, second)
    assert new.read_text(encoding="utf-8") == content
    live = _live(first)
    assert live.keys() == {_UWI, _name(1), _name(2)}
    (copy,) = _copies(first, _UWI)
    assert {"上流の返事", "手元の返事"} == {text for text in ("上流の返事", "手元の返事") if text in live[_UWI] or text in copy}
    assert "state: adopted" not in live[_UWI]
    _reply(second, "さらに返事")
    assert "さらに返事" in _live(second)[_UWI]


@pytest.mark.parametrize("attachment", [True, False], ids=["image", "quoted-marker"])
def test_other_version_is_attached_as_it_was(clones: tuple[Path, Path], attachment: bool) -> None:
    first, second = clones
    quoted = "\n<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> 0123abc (件名)\n"
    name = f"attachments/{_name(1)[:-3]}/image.png" if attachment else f"2026/01/{_name(1)}"
    upstream, local = (
        b"\x89PNG\0" + text.encode() if attachment else _awi(1).replace("本文1", text + quoted).encode()
        for text in ("上流", "手元")
    )
    for notes, content in ((first, upstream), (second, local)):
        (notes / name).parent.mkdir(parents=True, exist_ok=True)
        (notes / name).write_bytes(content)
        commit_all(notes, "変更")
    run_git(first, "push")

    _worker(second)

    _assert_shared(first, second)
    (copy,) = conflict_copy.pending(first, _name(1))
    assert (first / name).read_bytes() == upstream
    assert (first / "attachments" / _name(1)[:-3] / copy).read_bytes() == local


def test_adopting_after_an_unseen_append_leaves_the_item_open(clones: tuple[Path, Path]) -> None:
    first, second = clones
    text = _awi(1).replace(_CLOSED, "state: inbox")
    _path(first, _name(1)).write_text(text, encoding="utf-8")
    commit_all(first, "開いたWI")
    run_git(first, "push")
    _worker(second)
    _path(first, _name(1)).write_text(text.replace("本文1", "直した要求"), encoding="utf-8")
    commit_all(first, "要求を直す")
    run_git(first, "push")
    _path(second, _name(1)).write_text(text.replace("本文1", "本文1の記録"), encoding="utf-8")
    commit_all(second, "記録")
    adopted = _path(second, _name(1)).read_text(encoding="utf-8").replace("state: inbox", "state: adopted")
    _path(second, _name(1)).write_text(adopted, encoding="utf-8")
    commit_all(second, "採用")
    _append(second, _name(2), "別のWIの追記")

    _worker(second)

    _assert_shared(first, second)
    live = _live(first)
    assert live[_name(1)] == text.replace("本文1", "直した要求")
    assert _copies(first, _name(1)) == [adopted] and "別のWIの追記" in live[_name(2)]


def test_closing_waits_until_the_other_version_is_removed(clones: tuple[Path, Path]) -> None:
    first, second = clones
    _reopen(first, _name(1))
    run_git(first, "push")
    _worker(second)
    for notes, action in ((first, "adopt"), (second, "hold")):
        mutations.transition_entries(notes, action=action, filenames=[_name(1)], now=_NOW, note="理由", storage=_LOCAL)
    _worker(first)
    _worker(second)
    _assert_shared(first, second)
    assert "state: hold" in _live(first)[_name(1)]

    with pytest.raises(ActionableError, match="conflict-") as caught:
        mutations.transition_entries(second, action="adopt", filenames=[_name(1)], now=_NOW, storage=_LOCAL)
    assert "atk wi detach" in caught.value.next_action
    for copy in conflict_copy.pending(second, _name(1)):
        (second / "attachments" / _name(1)[:-3] / copy).unlink()
    commit_all(second, "写しを外す")
    mutations.transition_entries(second, action="adopt", filenames=[_name(1)], now=_NOW, storage=_LOCAL)
    assert "state: adopted" in _live(second)[_name(1)]


def test_other_items_of_the_month_are_merged_beside_a_conflict(clones: tuple[Path, Path]) -> None:
    first, second = clones
    assert archive_writer.run(first, _NOW)
    _worker(second)
    for notes, action, names in ((first, "return-to-inbox", [1]), (second, "hold", [1, 2])):
        mutations.transition_entries(
            notes, action=action, filenames=[_name(n) for n in names], state="adopted", now=_NOW, note="理由", storage=_LOCAL
        )
    _worker(first)
    _worker(second)
    _assert_shared(first, second)
    assert "state: inbox" in _live(first)[_name(1)] and "state: hold" in "".join(_copies(first, _name(1)))
    assert records(second).keys() == {_name(3), _name(4), _name(5), _UWI}
    assert "state: hold" in _live(second)[_name(2)]
