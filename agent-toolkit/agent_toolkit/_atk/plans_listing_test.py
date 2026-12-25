from __future__ import annotations

import datetime
import os
import pathlib
import types

import pytest

from agent_toolkit._atk import plans as _atk_plans
from agent_toolkit._plan import locations as _plan_file


def test_list_shows_what_commit_accepts_with_the_last_update(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    root = _plan_file.working_plans_root(home)
    root.mkdir(parents=True)
    epoch = 1_700_000_000
    listed = {
        "30-以前の一覧-a1b2.md": 0,
        "ci-0123456.exec-review.tsv": 100,
        "wi-0123456-20261225-000000-001.exec-review.tsv": 200,
    }
    companions = {
        "30-以前の一覧-a1b2.exec-review.tsv": 50,
        "30-以前の一覧-a1b2.owner.json": 900,
        "30-以前の一覧-a1b2.created.json": 900,
        "30-以前の一覧-a1b2.exec-review.tsv.lock": 900,
        "wi-0123456-20261225-000000-001.similar-review.md": 250,
        "メモ.txt": 900,
    }
    for name, offset in (listed | companions).items():
        path = root / name
        path.write_text("本文\n", encoding="utf-8")
        os.utime(path, (epoch + offset, epoch + offset))

    assert _atk_plans.dispatch(types.SimpleNamespace(plans_subcommand="list"), tmp_path / "notes", home) == 0

    updated = dict(zip(listed, (50, 100, 250), strict=True))
    expected = [
        f"{root / name}\t{datetime.datetime.fromtimestamp(epoch + offset).astimezone().isoformat()}"
        for name, offset in updated.items()
    ]
    assert capsys.readouterr().out.splitlines() == expected
