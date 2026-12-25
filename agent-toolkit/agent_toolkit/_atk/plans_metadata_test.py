from __future__ import annotations

import datetime
import json
import os
import pathlib

import pytest

from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._atk import plans_bundle as _plans_bundle
from agent_toolkit._atk import plans_checkout as _plans_checkout
from agent_toolkit._atk import plans_commit as _plans_commit
from agent_toolkit._atk import plans_storage as _plans_storage
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._plan import locations as _plan_file
from agent_toolkit._testing.plans_support import (
    _create_saved_plan,
    _init_local_notes,
    _isolate_state_directory,
)

__all__ = ["_isolate_state_directory"]


@pytest.mark.parametrize("record", ['{"date":"2026-11-01"}', '{"date":"2026-02-30"}', '{"date":42}', "[]", "{"])
def test_commit_rejects_invalid_creation_record_before_saving(
    tmp_path: pathlib.Path,
    record: str,
) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "notes"
    _init_local_notes(notes)
    main = _plan_file.working_plans_root(home) / "31-0900_計画.md"
    main.parent.mkdir(parents=True)
    main.write_text("# 計画\n", encoding="utf-8")
    main.with_suffix(".created.json").write_text(record, encoding="utf-8")
    with pytest.raises(ActionableError) as rejected:
        _plans_commit.commit_plan(notes, main.name, home=home, skip_push=True)
    assert rejected.value.next_action
    assert main.read_text(encoding="utf-8") == "# 計画\n"
    assert not (notes / "plans").exists()


def test_creation_record_precedes_available_creation_time(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "notes"
    _init_local_notes(notes)
    main = _plan_file.working_plans_root(home) / "31-0900_計画.md"
    main.parent.mkdir(parents=True)
    main.write_text("# 計画\n", encoding="utf-8")
    main.with_suffix(".created.json").write_text(json.dumps({"date": "2025-12-31"}), encoding="utf-8")

    def fixed_creation(_path: pathlib.Path, **_kwargs: object) -> float:
        return datetime.datetime(2026, 1, 31, 12).timestamp()

    monkeypatch.setattr(_plan_file, "_creation_epoch", fixed_creation)
    result = _plans_commit.commit_plan(notes, main.name, home=home, skip_push=True)
    assert result["plan_file"] == "2025/12/31-0900_計画.md"
    assert not main.with_suffix(".created.json").exists()


def test_commit_plan_moves_direct_working_bundle_to_birth_month(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "private-notes"
    _init_local_notes(notes)
    relative = pathlib.Path("30-計画保存先移行-d4f9.md")
    main = _plan_file.working_plans_root(home) / relative
    main.parent.mkdir(parents=True)
    contents = {
        main: "# main\n",
        main.with_name(main.stem + ".detail.md"): "# detail\n",
        main.with_name(main.stem + ".bugs.md"): "# bugs\n",
        main.with_name(main.stem + ".exec-review.tsv"): '1\t"implementation-review"\n',
        main.with_name(main.stem + ".supplement.md"): "# supplement\n",
    }
    for path, content in contents.items():
        path.write_text(content, encoding="utf-8")
    birth_date = _plans_storage.birth_date(main)
    year, month, _day = birth_date.split("/")

    result = _plans_commit.commit_plan(notes, relative.as_posix(), home=home)

    saved_relative = pathlib.Path(year, month, relative.name)
    assert result["plan_file"] == saved_relative.as_posix()
    assert result.get("message") == "chore: update plan 30-計画保存先移行-d4f9"
    current_sources = {main, main.with_name(main.stem + ".bugs.md"), main.with_name(main.stem + ".exec-review.tsv")}
    for source, content in contents.items():
        destination = notes / "plans" / year / month / source.name
        if source in current_sources:
            assert destination.read_text(encoding="utf-8") == content
            assert not source.exists()
        else:
            assert not destination.exists()
            assert source.read_text(encoding="utf-8") == content


def test_commit_plan_succeeds_without_creation_time(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "private-notes"
    _init_local_notes(notes)
    relative = pathlib.Path("04-作成日時なし-d4f9.md")
    main = _plan_file.working_plans_root(home) / relative
    main.parent.mkdir(parents=True)
    main.write_text("# main\n", encoding="utf-8")
    modified_epoch = datetime.datetime(2025, 4, 4, 12).timestamp()
    os.utime(main, (modified_epoch, modified_epoch))
    expected_date = datetime.datetime.fromtimestamp(modified_epoch).date()

    def unavailable_creation(_path: pathlib.Path) -> None:
        return None

    monkeypatch.setattr(_plan_file, "_creation_epoch", unavailable_creation)

    result = _plans_commit.commit_plan(notes, relative.as_posix(), home=home)

    expected_relative = pathlib.Path(f"{expected_date.year:04d}", f"{expected_date.month:02d}", relative.name)
    assert result["plan_file"] == expected_relative.as_posix()
    assert (notes / "plans" / expected_relative).read_text(encoding="utf-8") == "# main\n"
    assert not main.exists()


def test_commit_plan_prefers_creation_time_over_mtime(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "private-notes"
    _init_local_notes(notes)
    relative = pathlib.Path("03-作成日時優先-d4f9.md")
    main = _plan_file.working_plans_root(home) / relative
    main.parent.mkdir(parents=True)
    main.write_text("# main\n", encoding="utf-8")
    creation_epoch = datetime.datetime(2025, 3, 3, 12).timestamp()
    modified_epoch = datetime.datetime(2024, 2, 2, 12).timestamp()
    os.utime(main, (modified_epoch, modified_epoch))
    expected_date = datetime.datetime.fromtimestamp(creation_epoch).date()

    def fixed_creation(_path: pathlib.Path) -> float:
        return creation_epoch

    monkeypatch.setattr(_plan_file, "_creation_epoch", fixed_creation)

    result = _plans_commit.commit_plan(notes, relative.as_posix(), home=home)

    expected_relative = pathlib.Path(f"{expected_date.year:04d}", f"{expected_date.month:02d}", relative.name)
    assert result["plan_file"] == expected_relative.as_posix()
    assert (notes / "plans" / expected_relative).read_text(encoding="utf-8") == "# main\n"
    assert not main.exists()


def test_commit_removes_working_residue(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "private-notes"
    _init_local_notes(notes)
    relative = pathlib.Path("2026/08/30-残骸回収-d4f9.md")
    working_root = _plan_file.working_plans_root(home)
    main = working_root / relative.name
    main.parent.mkdir(parents=True)
    main.write_text("# main\n", encoding="utf-8")
    review = main.with_name(main.stem + ".exec-review.tsv")
    review.write_text('1\t"implementation-review"\n', encoding="utf-8")
    residue = (
        main.with_name(main.name + ".lock"),
        review.with_name(review.name + ".lock"),
        main.with_name(main.name + ".bak"),
        main.with_name(main.stem + ".detail.md.tmp"),
    )
    for path in residue:
        path.touch()

    _plans_commit.commit_plan(notes, relative.as_posix(), home=home)

    assert [path for path in residue if path.exists()] == []


def test_commit_keeps_shared_plan_creation_lock_in_working_root(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "private-notes"
    _init_local_notes(notes)
    relative = pathlib.Path("30-共有ロック-d4f9.md")
    working_root = _plan_file.working_plans_root(home)
    main = working_root / relative
    main.parent.mkdir(parents=True)
    main.write_text("# main\n", encoding="utf-8")
    own_lock = main.with_name(main.name + ".lock")
    own_lock.touch()
    shared_lock = working_root / ".agent-toolkit-plan-create.lock"
    shared_lock.touch()
    other_lock = working_root / "30-別計画-a1b2.md.lock"
    other_lock.touch()

    _plans_commit.commit_plan(notes, relative.as_posix(), home=home)

    assert not own_lock.exists()
    assert shared_lock.exists()
    assert other_lock.exists()


def test_commit_removes_working_residue_of_checked_out_plan(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "private-notes"
    _init_local_notes(notes)
    relative = pathlib.Path("2026/08/30-取得残骸-d4f9.md")
    main, _detail = _create_saved_plan(notes, relative)
    _plans_checkout.checkout_plan(notes, relative.as_posix(), home=home)
    working_main = _plan_file.working_plans_root(home) / main.name
    working_main.write_text("# updated main\n", encoding="utf-8")
    lock = working_main.with_name(working_main.name + ".lock")
    lock.touch()

    _plans_commit.commit_plan(notes, main.name, home=home)

    assert not working_main.exists()
    assert not lock.exists()


def test_commit_keeps_working_file_changed_while_saving(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    notes = tmp_path / "private-notes"
    _init_local_notes(notes)
    source = _plan_file.working_plans_root(home) / "01-example-1a2b.md"
    source.parent.mkdir(parents=True)
    source.write_text("確認時の本文\n", encoding="utf-8")
    original = _atk_git_sync.commit_and_push

    def edit_after_commit(private_notes, message, paths, *, skip_push: bool = False):
        original(private_notes, message, paths, skip_push=skip_push)
        source.write_text("書き換えた本文\n", encoding="utf-8")

    monkeypatch.setattr(_atk_git_sync, "commit_and_push", edit_after_commit)
    with pytest.raises(_wi_web_input.WebInputError) as exc_info:
        _plans_commit.commit_plan(notes, source.name, home=home, skip_push=True)

    assert exc_info.value.next_action == _plans_bundle.CHANGED_DURING_SAVE_NEXT_ACTION
    assert source.read_text(encoding="utf-8") == "書き換えた本文\n"
