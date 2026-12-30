from __future__ import annotations

import datetime
import json
import pathlib
from typing import Any

import pytest
from wi_stage_costs import main
from wi_stage_costs_daily import start_of

LAST = datetime.date(2026, 12, 20)
"""日曜日。 pyfltr: allow-comment(判断の理由)"""


def _state(root: pathlib.Path, usd: dict[datetime.date, float]) -> pathlib.Path:
    path = root / "session-review" / "daily-costs.json"
    path.parent.mkdir(parents=True)
    days = {day.isoformat(): {"cells": [["exec", "opus", "normal", value, 1]], "missing": 0} for day, value in usd.items()}
    path.write_text(json.dumps(days), encoding="utf-8")
    return root


def _adopt(notes: pathlib.Path, day: datetime.date, number: int, source: str) -> None:
    path = notes / f"{day:%Y}" / f"{day:%m}" / f"{day:%Y%m%d}-000000-{number:03}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    at = (start_of(day) + datetime.timedelta(hours=1)).isoformat()
    header = f"---\ntarget_repo: github.com/o/r\ntype: awi\nstate: adopted\nkind: bug\nsource: {source}\n---\n"
    path.write_text(f"{header}\n# 題\n\n## 処理結果\n\n- 採否: adopted\n- 処理日時: {at}\n", encoding="utf-8")


def _tables(output: str) -> list[dict[str, list[str]]]:
    tables: list[dict[str, list[str]]] = []
    for line in output.splitlines():
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if cells[0] in ("週", "期間"):
            tables.append({})
        elif line.startswith("| 2026"):
            tables[-1][cells[0]] = cells[1:]
    return tables


def test_slow_growth_is_visible_across_weeks_and_places(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    notes = tmp_path / "notes"
    before, saturday = LAST - datetime.timedelta(days=7), LAST - datetime.timedelta(days=1)
    recent = [LAST - datetime.timedelta(days=back) for back in range(6)]
    for number, day in enumerate((before, saturday, LAST)):
        _adopt(notes, day, number, "agent")
    _adopt(notes, LAST, 9, "surplus-improvement")
    here = _state(tmp_path / "here", {before: 10.0, **dict.fromkeys(recent, 0.0), saturday: 12.0, LAST: 14.0})
    there = _state(tmp_path / "there", {**dict.fromkeys(recent, 0.0), saturday: 1.0, before: 1.0})
    homes = [part for name in ("codex", "claude") for part in (f"--{name}-home", str(tmp_path / name))]

    def run(state: pathlib.Path, host: str, *extra: str) -> str:
        until = start_of(LAST + datetime.timedelta(days=1)).isoformat()
        shared: list[Any] = ["weeks", *homes, "--state-dir", str(state), "--wi-dir", str(notes), "--host", host]
        assert main([*shared, "--until", until, "--count", "2", *extra]) == 0
        return capsys.readouterr().out

    alone, defects, _ = _tables(run(here, "here"))
    assert (alone["2026-12-07"][0], alone["2026-12-14"][0], alone["2026-12-14"][2]) == ("10.00", "13.00", "8.67")
    assert defects["2026-12-14"][:3] == ["3", "3（100%）", "2"]
    place = run(there, "there", "--summary")
    both = _tables(run(here, "here", "--remote", place))[0]
    assert both["2026-12-07"][0] == "11.00" and both["2026-12-14"][0] == "13.50"
    excluded = _tables(run(here, "here", "--exclude", "there", "SSH不通"))[0]
    assert set(excluded["2026-12-14"][:5]) == {"不明"}


def test_unfinished_week_is_marked(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = _state(tmp_path / "state", {})
    until = start_of(LAST).isoformat()
    paths = [
        "--state-dir",
        str(state),
        "--wi-dir",
        str(tmp_path),
        "--claude-home",
        str(tmp_path),
        "--codex-home",
        str(tmp_path),
    ]
    assert main(["weeks", *paths, "--until", until, "--count", "1"]) == 0
    assert list(_tables(capsys.readouterr().out)[0]) == ["2026-12-14（12-19まで）"]


@pytest.mark.parametrize(
    "raw",
    ["{", '{"kind":"wi-stage-costs-weeks"}', '{"kind":"wi-stage-costs-weeks","host":[]}', '{"kind":"other","host":"there"}'],
)
def test_invalid_remote_explains_which_summary_to_supply(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], raw: str
) -> None:
    paths = [part for name in ("state-dir", "wi-dir", "claude-home", "codex-home") for part in (f"--{name}", str(tmp_path))]
    assert main(["weeks", *paths, "--until", start_of(LAST).isoformat(), "--count", "1", "--remote", raw]) == 2
    result = capsys.readouterr()
    assert not result.out
    assert "--remote" in result.err and "weeks --summary" in result.err
