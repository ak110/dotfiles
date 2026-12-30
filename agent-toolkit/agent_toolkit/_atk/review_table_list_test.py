from __future__ import annotations

import contextlib
import json
import os
import pathlib
from collections.abc import Generator

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import plans_wi_review, review_table
from agent_toolkit._plan import locations
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.review_table_support import _isolated_home

__all__ = ["_isolated_home"]


def _run(*arguments: str) -> None:
    with pytest.raises(SystemExit) as finished:
        atk.main(["review-table", *arguments])
    assert finished.value.code == 0


def _listed(capsys: pytest.CaptureFixture[str], *arguments: str) -> list[str]:
    _run("list", *arguments)
    return [line.split("\t")[0] for line in capsys.readouterr().out.splitlines()]


def test_listed_tables_are_newest_first_filtered_by_wi_and_open_with_show(capsys: pytest.CaptureFixture[str]) -> None:
    current, legacy = (locations.working_lists_root(None, directory) for directory in locations.PLAN_DIRECTORIES)
    older = current / "wi-0123456-20261225-000000-001.exec-review.tsv"
    newest = current / "wi-0123456-20261225-000000-002.exec-review.tsv"
    middle = legacy / "25-以前の一覧.exec-review.tsv"
    for offset, path in ((0, older), (200, newest), (100, middle)):
        _run("init", str(path))
        os.utime(path, (1_700_000_000 + offset, 1_700_000_000 + offset))
    (current / "25-以前の一覧.md").write_text("本文\n", encoding="utf-8")
    capsys.readouterr()

    wi = "20261225-000000-001.md"
    with pytest.raises(SystemExit) as failed:
        atk.main(["review-table", "show", wi, "--round", "1"])
    assert failed.value.code == 1
    error = capsys.readouterr().err
    assert "`atk review-table list`" in error
    assert "atk review-table list <先頭WIのファイル名>" in error

    assert _listed(capsys) == [str(newest), str(middle), str(older)]
    matches = _listed(capsys, wi)
    assert matches == [str(older)]
    _run("show", matches[0])


@pytest.mark.parametrize("arguments", [(), ("20261225-000000-001.md",)])
def test_list_without_tables_shows_where_to_create_one(capsys: pytest.CaptureFixture[str], arguments: tuple[str, ...]) -> None:
    root = locations.working_plans_root()
    _run("list", *arguments)
    assert str(root) in capsys.readouterr().out


def test_first_finding_creates_a_named_table_only_once(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    wi = "20261225-000000-001.md"
    oid = "0123456789" * 4
    new = ["--new-wi", oid, wi]
    data = tmp_path / "items.json"
    options = ["--round=1", "--track=exec-review", f"--items-file={data}"]
    data.write_text('[{"location":"a:1","issue":"説明が古い。変更後に表示を確かめる"}]', encoding="utf-8")
    _run("add", *new, *options)
    table = locations.working_plans_root() / f"wi-{oid}-20261225-000000-001.exec-review.tsv"
    assert str(table) in capsys.readouterr().out
    assert _listed(capsys, wi) == [str(table)]
    original = table.read_bytes()
    data.write_text('[{"location":"b:1","issue":"別の指摘"}]', encoding="utf-8")
    for args in (["add", *new, *options], ["init", *new]):
        with pytest.raises(SystemExit) as failed:
            atk.main(["review-table", *args])
        assert failed.value.code == 1
        assert "既に存在" in capsys.readouterr().err
        assert table.read_bytes() == original
    _run("add", str(table), *options)
    capsys.readouterr()
    _run("show", str(table), "--format=summary", "--round=2")
    assert json.loads(capsys.readouterr().out)["recheck_pending_count"] == 2

    for args in (["init"], ["add", *options]):
        with pytest.raises(SystemExit) as failed:
            atk.main(["review-table", *args, "--new-wi", oid[:12], wi])
        assert failed.value.code == 1
        assert "完全OID" in capsys.readouterr().err
        assert _listed(capsys, wi) == [str(table)]


@pytest.mark.parametrize("saved", [False, True])
def test_new_table_protects_short_oid_tables(
    saved: bool, capsys: pytest.CaptureFixture[str], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "notes"))
    oid = "0123456789" * 4
    wi = "20261225-000000-001.md"
    root = locations.working_plans_root()
    if saved:
        root = tmp_path / "notes/plans/2026/12"
    root.mkdir(parents=True, exist_ok=True)
    table = root / f"wi-{oid[:12]}-{wi[:-3]}.exec-review.tsv"
    table.write_bytes(b"")
    with pytest.raises(SystemExit) as failed:
        atk.main(["review-table", "init", "--new-wi", oid, wi])
    assert failed.value.code == 1
    error = capsys.readouterr().err
    assert str(table) in error
    assert ("review-records checkout" in error) == saved
    assert table.read_bytes() == b""
    assert not (locations.working_plans_root() / f"wi-{oid}-{wi[:-3]}.exec-review.tsv").exists()
    _run("init", "--new-wi", oid[:11] + "a" * 29, wi)


@pytest.mark.parametrize("command", ["add-new-wi", "init-new-wi", "add-path"])
def test_table_archived_before_the_lock_is_not_recreated(
    command: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = git_repository.init_repository(locations.private_notes_root(), commit_message="初期")
    wi = "20261225-000000-001.md"
    new = ["--new-wi", "0123456789" * 4, wi]
    data = tmp_path / "items.json"
    options = ["--round=1", "--track=exec-review", f"--items-file={data}"]
    data.write_text('[{"location":"a:1","issue":"前の指摘"}]', encoding="utf-8")
    _run("add", *new, *options)
    (table,) = locations.working_plans_root().glob("wi-*.exec-review.tsv")
    original = table.read_bytes()
    data.write_text('[{"location":"b:1","issue":"別の指摘"}]', encoding="utf-8")
    table_lock = review_table._table_lock

    @contextlib.contextmanager
    def archived_before_lock(path: pathlib.Path) -> Generator[None]:
        plans_wi_review.archive_lane_review([wi])
        assert not table.exists()
        with table_lock(path):
            yield

    monkeypatch.setattr(review_table, "_table_lock", archived_before_lock)
    arguments = {
        "add-new-wi": ["add", *new, *options],
        "init-new-wi": ["init", *new],
        "add-path": ["add", str(table), *options],
    }[command]
    capsys.readouterr()
    with pytest.raises(SystemExit) as failed:
        atk.main(["review-table", *arguments])

    assert failed.value.code == 1
    assert "review-records checkout" in capsys.readouterr().err
    assert not table.exists()
    (saved,) = notes.glob(f"plans/*/*/{table.name}")
    assert saved.read_bytes() == original
