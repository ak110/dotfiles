from __future__ import annotations

import os

import pytest

from agent_toolkit import atk
from agent_toolkit._plan import locations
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
