import datetime
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from agent_toolkit._atk.wi import archive, archive_writer, background_sync, mutations, sync, uwi, uwi_thread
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
    """5件のAWIと1件のUWIを持つ2つのclone。全件が閉じて30日を超えている。  pyfltr: allow-comment"""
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
    """両方のcloneが同じ先端を持ち、どのWIもファイルか台帳のどちらか一方だけにある。  pyfltr: allow-comment"""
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
    """退避を受信する前の再開・返信・訂正は、退避より優先して元のパスに残る。  pyfltr: allow-comment"""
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


def test_reopen_is_not_written_into_a_similar_new_item(clones: tuple[Path, Path]) -> None:
    """退避で消えたWIと似た新しいWIが同時に届いても、再開の変更を別のWIへ書き込まない。  pyfltr: allow-comment"""
    first, second = clones
    assert archive_writer.run(first, _NOW)
    new = first / "2027/01/20270103-000000-001.md"
    new.parent.mkdir(parents=True)
    content = _awi(1).replace("# 項目1", "# 新しい項目")
    new.write_text(content, encoding="utf-8")
    commit_all(first, "新しいWI")
    run_git(first, "push")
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
    """同じ月の別のWIが退避で台帳へ加わる間に、退避済みのWIを再開する。  pyfltr: allow-comment"""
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
    """手元の再開が届く前に、上流で同じWIが再開・追記・再退避されても、両方の内容を残す。  pyfltr: allow-comment"""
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


def test_two_replies_to_one_archived_item_stop_with_the_name(clones: tuple[Path, Path]) -> None:
    """両方の返事が残る順を決められない時は、退避していないUWIと同じく、返事を保ったまま止めて対象を示す。

    pyfltr: allow-comment
    """
    first, second = clones
    assert archive_writer.run(first, _NOW)
    _worker(second)
    _reply(first, "上流の返事")
    _worker(first)
    _reply(second, "手元の返事")
    saved = git_output(second, "rev-parse", "HEAD")

    assert not background_sync.run(second)

    status = background_sync.read_status(second)
    assert status["state"] == "recovery-required" and f"2026/01/{_UWI}" in status["reason"]
    assert "手元の返事" in git_output(second, "show", f"{saved}:2026/01/{_UWI}")
    assert "上流の返事" in git_output(second, "show", f"HEAD:2026/01/{_UWI}")
    assert records(second).keys() == {_name(number) for number in range(1, 6)}
