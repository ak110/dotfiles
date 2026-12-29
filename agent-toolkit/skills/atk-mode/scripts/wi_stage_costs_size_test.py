from __future__ import annotations

import datetime
import pathlib

import pytest
import wi_stage_costs_size
from agent_toolkit._git import command as git_command
from agent_toolkit._testing import git_repository
from wi_stage_costs_daily import start_of

DAY = datetime.date(2026, 12, 21)


def _write(notes: pathlib.Path, name: str, header: str, body: str = "") -> str:
    path = notes / name[:4] / name[4:6] / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntype: awi\n{header}\n---\n\n# 件名\n\n{body}", encoding="utf-8")
    return name


def test_defect_rates_are_split_by_the_size_of_the_landed_code(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notes = tmp_path / "notes"
    large, small, shared, unseen, surplus = (
        _write(notes, f"20261220-000000-{number:03}.md", f"state: adopted\nsource: {source}")
        for number, source in enumerate(["user"] * 4 + ["surplus-improvement"])
    )
    repository = git_repository.init_repository(tmp_path / "repo")
    for name, count, path, wis in (
        ("large", 1300, "a.py", (large, shared)),
        ("small", 600, "b.py", (small,)),
        ("surplus", 700, "e.py", (surplus,)),
        ("doc", 5000, "c.md", (small,)),
        ("unlanded", 5000, "d.py", (unseen,)),
    ):
        if name == "unlanded":
            git_command.run(["-C", str(repository), "update-ref", "refs/remotes/origin/develop", "HEAD"], check=True)
        (repository / path).write_text("x\n" * count, encoding="utf-8")
        git_repository.commit_all(repository, f"feat: {name}\n\n" + "\n".join(f"WI: {wi}" for wi in wis))
    monkeypatch.setattr(wi_stage_costs_size, "_repositories", lambda: [repository])
    _write(
        notes,
        "20261222-000000-000.md",
        "state: inbox\nkind: bug\nsource: implement",
        f"## 原因分析\n\n- 持ち込んだAWI: `{large}`\n- 見つかり方: 使用中に発生\n",
    )
    at = start_of(DAY) + datetime.timedelta(hours=1)
    processed = [{"name": name, "at": at, "counted": True} for name in (large, small, shared, unseen, surplus)]
    week = [DAY, DAY + datetime.timedelta(days=1)]
    rows = wi_stage_costs_size.size_rows(notes, processed, [("週", week)], at + datetime.timedelta(days=3))
    [row] = [line for line in rows if line.startswith("| 週 ")]
    assert [cell.strip() for cell in row.strip("|").split("|")] == [
        "週",
        "3",
        "2（66.7%）",
        "50.0%（1/2）",
        "0.0%（0/1）",
        "1",
    ]
