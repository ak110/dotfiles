from __future__ import annotations

import collections
import datetime
import json
import pathlib
from typing import Any

import pytest
from wi_stage_costs import main
from wi_stage_costs_daily import comparison, purpose, saved_days
from wi_stage_costs_methods_test import WI_1, _homes

__all__ = ["_homes"]

DAY = datetime.date(2026, 12, 6)
MODEL = "claude-opus-5-6"


_REVIEW_COSTS: dict[str, tuple[int, int, list[tuple[str, str, float, int]]]] = {
    "2026-12-14": (
        48,
        0,
        [
            ("exec-review", "sonnet-5-5", 39.9, 33),
            ("reader-fit-review", "sonnet-5-5", 18.6, 7),
        ],
    ),
    "2026-12-15": (
        67,
        0,
        [
            ("exec-review", "sonnet-5-5", 91.9, 52),
            ("reader-fit-review", "sonnet-5-5", 20.8, 22),
        ],
    ),
    "2026-12-16": (
        110,
        0,
        [
            ("exec-review", "sonnet-5-5", 7.8, 12),
        ],
    ),
    "2026-12-17": (
        107,
        0,
        [
            ("exec-review", "sonnet-5-5", 25.4, 17),
            ("reader-fit-review", "sonnet-5-5", 7.2, 12),
        ],
    ),
    "2026-12-18": (
        85,
        0,
        [
            ("exec-review", "sonnet-5-5", 7.6, 12),
        ],
    ),
    "2026-12-19": (
        96,
        0,
        [
            ("exec-review", "sonnet-5-5", 21.2, 8),
            ("reader-fit-review", "sonnet-5-5", 5.2, 6),
        ],
    ),
    "2026-12-20": (
        103,
        0,
        [
            ("exec-review", "sonnet-5-5", 32.5, 12),
            ("reader-fit-review", "sonnet-5-5", 13.8, 19),
        ],
    ),
    "2026-12-21": (
        118,
        0,
        [
            ("exec-review", "sonnet-5-5", 64.0, 72),
            ("reader-fit-review", "sonnet-5-5", 13.5, 22),
        ],
    ),
    "2026-12-22": (
        134,
        0,
        [
            ("exec-review", "opus-5-6", 167.6, 42),
            ("exec-review", "sonnet-5-5", 1.3, 2),
            ("exec-review", "sonnet-5-6", 66.0, 64),
            ("reader-fit-review", "opus-5-6", 67.2, 44),
            ("reader-fit-review", "sonnet-5-6", 16.5, 20),
        ],
    ),
    "2026-12-23": (
        79,
        0,
        [
            ("exec-review", "opus-5-6", 439.3, 128),
            ("reader-fit-review", "opus-5-6", 142.7, 109),
        ],
    ),
    "2026-12-24": (
        230,
        0,
        [
            ("exec-review", "opus-5-6", 458.9, 153),
            ("reader-fit-review", "opus-5-6", 78.7, 91),
        ],
    ),
    "2026-12-25": (
        171,
        4,
        [
            ("exec-review", "opus-5-6", 315.8, 114),
            ("reader-fit-review", "opus-5-6", 100.3, 92),
        ],
    ),
}
"""2026年12月14日から25日の、通常と余り枠の採用と、Claudeのレビューの費用・会話（2つの場所の合計）。
22日に、レビューのモデルを全種類まとめて替えた。 pyfltr: allow-comment(判断の理由)
"""


def _days(rows: dict[str, dict[str, float]], kind: str = "normal") -> dict[str, Any]:
    return {
        day: {"cells": [[role, MODEL, kind, usd, 1.0] for role, usd in roles.items()], "missing": 0}
        for day, roles in rows.items()
    }


def _adopted(rows: dict[str, dict[str, int]]) -> dict[str, collections.Counter[str]]:
    return {day: collections.Counter(counts) for day, counts in rows.items()}


def _rows(lines: list[str], kind: str) -> dict[str, list[str]]:
    cells = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines]
    return {row[1]: row[2:] for row in cells if row[0] == kind and len(row) == 8}


def test_growth_is_shown_against_the_past_week_and_the_same_weekday() -> None:
    before = {(DAY - datetime.timedelta(days=back)).isoformat(): {"exec-review": 10.0, "exec": 40.0} for back in range(1, 8)}
    weekday = (DAY - datetime.timedelta(weeks=2)).isoformat()
    days = _days({**before, weekday: {"exec-review": 40.0}, DAY.isoformat(): {"exec-review": 40.0, "exec": 40.0}})
    lines = comparison({"here": days}, _adopted(dict.fromkeys(days, {"normal": 10})), DAY, {})
    rows = _rows(lines, "通常のWI")
    assert rows["exec-review"] == ["4.00", "1.00", "2.50", "4.0倍", "1.6倍", "増えた"]
    assert rows["exec"] == ["4.00", "4.00", "2.00", "1.0倍", "2.0倍", "増えた"]


@pytest.mark.parametrize("day", [22, 23])
def test_review_growth_of_december_is_shown(day: int) -> None:
    cells = {
        name: {"cells": [[role, model, "normal", usd, count] for role, model, usd, count in rows], "missing": 0}
        for name, (_, _, rows) in _REVIEW_COSTS.items()
    }
    adopted = _adopted({name: {"normal": normal, "surplus": surplus} for name, (normal, surplus, _) in _REVIEW_COSTS.items()})
    lines = comparison({"here": cells}, adopted, datetime.date(2026, 12, day), {})
    for role in ("exec-review", "reader-fit-review"):
        assert _rows(lines, "通常のWI")[role][-1] == "増えた"
    review = next(line for line in lines if line.startswith("| exec-review | opus-5-6 |"))
    now, before = (float(cell) for cell in review.split("|")[4:7:2])
    assert now > 2 * before


def test_days_missing_at_a_place_are_not_compared() -> None:
    yesterday = (DAY - datetime.timedelta(days=1)).isoformat()
    here = _days({yesterday: {"exec": 1.0}, DAY.isoformat(): {"exec": 10.0}})
    there = _days({DAY.isoformat(): {"exec": 10.0}})
    adopted = _adopted({DAY.isoformat(): {"normal": 10}})
    lines = comparison({"here": here, "there": there}, adopted, DAY, {})
    assert _rows(lines, "通常のWI")["exec"] == ["2.00", "不明", "不明", "不明", "不明", ""]
    lines = comparison({"here": here, "gone": {}}, adopted, DAY, {"unreachable": "SSH不通"})
    assert not _rows(lines, "通常のWI")
    assert any("gone（この日の記録がない）、unreachable（SSH不通）" in line for line in lines)


def test_days_are_kept_after_their_records_are_gone(tmp_path: pathlib.Path) -> None:
    until = datetime.datetime(2026, 12, 7, 9).astimezone()
    asked: list[datetime.date] = []

    def price(day: datetime.date) -> dict[str, Any]:
        asked.append(day)
        cells = [["exec", MODEL, "normal", 5.0, 1.0]]
        return {"pruned": day < DAY, "usd_by_role_model_kind": cells, "missing_sessions": []}

    first = saved_days(tmp_path, until, price)
    assert list(first) == [DAY.isoformat()]
    asked.clear()
    later = saved_days(tmp_path, until + datetime.timedelta(days=30), lambda day: {**price(day), "usd_by_role_model_kind": []})
    assert later[DAY.isoformat()] == first[DAY.isoformat()]
    assert DAY not in asked


@pytest.mark.parametrize(
    ("kind", "label", "expected"),
    [
        ("delegate", "調査-規範", "調査と点検"),
        ("delegate", "hunt-serve", "調査と点検"),
        ("delegate", "trial-revert-1", "判定と試行"),
        ("explore", "a-image-03", "調査と点検"),
        ("write", "n-cur-a-1", "起草"),
        ("delegate", "words", "その他"),
    ],
)
def test_purpose_groups_labels(kind: str, label: str, expected: str) -> None:
    assert purpose(kind, label) == f"役割なし: {expected}"


def test_unfinished_days_are_neither_saved_nor_compared(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.datetime.now().astimezone()
    paths = ["--state-dir", str(homes["state"]), "--codex-home", str(homes["codex"]), "--claude-home", str(homes["claude"])]
    period = [
        "--since",
        (now - datetime.timedelta(hours=1)).isoformat(),
        "--until",
        (now + datetime.timedelta(days=3)).isoformat(),
    ]
    assert main(["period", *paths, *period, "--wi-dir", str(homes["notes"]), "--table"]) == 0
    saved = json.loads((homes["state"] / "session-review" / "daily-costs.json").read_text(encoding="utf-8"))
    ended = [day for day in saved if datetime.date.fromisoformat(day) < datetime.datetime.now().astimezone().date()]
    assert list(saved) == ended and max(saved) >= (now.date() - datetime.timedelta(days=1)).isoformat()
    assert f"## {max(saved)}の費用と過去の比較" in capsys.readouterr().out


def test_table_separates_surplus_work_and_adds_other_places(
    homes: dict[str, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    surplus = homes["notes"] / "2026" / "12" / WI_1
    text = surplus.read_text(encoding="utf-8")
    surplus.write_text(text.replace("state:", "source: surplus-improvement\nstate:", 1), encoding="utf-8")
    paths = [
        part
        for name in ("state", "codex", "claude")
        for part in (f"--{name}-{'dir' if name == 'state' else 'home'}", str(homes[name]))
    ]
    period = ["--since", "2026-12-07T00:00:00Z", "--until", "2026-12-07T03:00:00Z", "--wi-dir", str(homes["notes"])]
    assert main(["period", *paths, *period, "--host", "there", "--summary"]) == 0
    place = json.loads(capsys.readouterr().out)
    assert main(["period", *paths, *period, "--host", "here", "--table"]) == 0
    alone = capsys.readouterr().out.splitlines()
    assert main(["period", *paths, *period, "--host", "here", "--table", "--remote", json.dumps(place)]) == 0
    both = capsys.readouterr().out.splitlines()
    for kind in ("通常のWI", "余り枠のWI"):
        assert float(_rows(both, kind)["exec"][0]) == pytest.approx(2 * float(_rows(alone, kind)["exec"][0]), abs=0.02)
    excluded = [*period, "--host", "here", "--table", "--exclude", "there", "SSH不通"]
    assert main(["period", *paths, *excluded]) == 0
    without = capsys.readouterr().out.splitlines()
    assert not _rows(without, "全部") and any("there（SSH不通）" in line for line in without)
    assert set(_rows(alone, "余り枠のWI")) == {"合計", "exec"}
    assert set(_rows(alone, "通常のWI")) == {"合計", "exec", "exec-review"}


def test_read_items_comparison_merges_places_and_flags_growth() -> None:
    past1 = (DAY - datetime.timedelta(days=1)).isoformat()
    past2 = (DAY - datetime.timedelta(days=2)).isoformat()
    past3 = (DAY - datetime.timedelta(days=3)).isoformat()
    here = {
        past3: {
            "cells": [["exec", MODEL, "normal", 10.0, 1.0]],
            "missing": 0,
            "reads": [["atk wi process-loop judgment lane-reason", 0.3, 2, 2000, 1200]],
        },
        past2: {
            "cells": [["exec", MODEL, "normal", 10.0, 1.0]],
            "missing": 0,
            "reads": [["atk wi process-loop judgment lane-reason", 0.4, 2, 2400, 1400]],
        },
        past1: {
            "cells": [["exec", MODEL, "normal", 10.0, 1.0]],
            "missing": 0,
            "reads": [["atk wi process-loop judgment lane-reason", 0.5, 2, 2600, 1500]],
        },
        DAY.isoformat(): {
            "cells": [["exec", MODEL, "normal", 20.0, 1.0]],
            "missing": 0,
            "reads": [
                ["atk wi process-loop judgment lane-reason", 2.0, 4, 20000, 8000],
                ["novel-record.md", 1.5, 3, 9000, 5000],
            ],
        },
    }
    there = {
        past3: {
            "cells": [["exec", MODEL, "normal", 5.0, 1.0]],
            "missing": 0,
            "reads": [["atk wi process-loop judgment lane-reason", 0.1, 1, 1000, 1000]],
        },
        past2: {
            "cells": [["exec", MODEL, "normal", 5.0, 1.0]],
            "missing": 0,
            "reads": [["atk wi process-loop judgment lane-reason", 0.1, 1, 1000, 1000]],
        },
        past1: {
            "cells": [["exec", MODEL, "normal", 5.0, 1.0]],
            "missing": 0,
            "reads": [["atk wi process-loop judgment lane-reason", 0.1, 1, 1000, 1000]],
        },
        DAY.isoformat(): {
            "cells": [["exec", MODEL, "normal", 10.0, 1.0]],
            "missing": 0,
            "reads": [["atk wi process-loop judgment lane-reason", 1.0, 1, 10000, 10000]],
        },
    }
    lines = comparison({"here": here, "there": there}, _adopted(dict.fromkeys(here, {"normal": 5})), DAY, {})
    lane_line = next(line for line in lines if line.startswith("| atk wi process-loop judgment lane-reason |"))
    assert "| 3.00 | 0.50 | 6.0倍 | 6,000 | 10,000 | 増えた |" in lane_line
    novel_line = next(line for line in lines if line.startswith("| novel-record.md |"))
    assert "| 1.50 | 0.00 | 新規 | 3,000 | 5,000 | 増えた・初めて上位 |" in novel_line


def test_read_items_marks_first_time_top_without_doubling() -> None:
    past = (DAY - datetime.timedelta(days=1)).isoformat()
    past_reads = [[f"item-{i:02d}.md", float(20 - i), 1, 1000, 1000] for i in range(15)] + [["rising.md", 5.0, 1, 1000, 1000]]
    now_reads = [[f"item-{i:02d}.md", float(20 - i), 1, 1000, 1000] for i in range(14)] + [
        ["item-14.md", 5.5, 1, 1000, 1000],
        ["rising.md", 6.5, 1, 1500, 1500],
    ]
    here = {
        past: {"cells": [["exec", MODEL, "normal", 10.0, 1.0]], "missing": 0, "reads": past_reads},
        DAY.isoformat(): {"cells": [["exec", MODEL, "normal", 10.0, 1.0]], "missing": 0, "reads": now_reads},
    }
    lines = comparison({"here": here}, _adopted(dict.fromkeys(here, {"normal": 5})), DAY, {})
    rising_line = next(line for line in lines if line.startswith("| rising.md |"))
    assert "| 6.50 | 5.00 | 1.3倍 | 1,500 | 1,500 | 初めて上位 |" in rising_line
    steady_line = next(line for line in lines if line.startswith("| item-00.md |"))
    assert steady_line.endswith("|  |")


def test_saved_days_recalculates_existing_days_missing_reads(tmp_path: pathlib.Path) -> None:
    until = datetime.datetime(2026, 12, 7, 9).astimezone()
    path = tmp_path / "session-review" / "daily-costs.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({DAY.isoformat(): {"cells": [["exec", MODEL, "normal", 5.0, 1.0]], "missing": 0}}), encoding="utf-8"
    )
    asked: list[datetime.date] = []

    def price(day: datetime.date) -> dict[str, Any]:
        asked.append(day)
        return {
            "pruned": day < DAY,
            "usd_by_role_model_kind": [],
            "missing_sessions": ["gone"],
            "read_items": {"handoff.md": [1.25, 2, 4000, 2500]},
        }

    updated = saved_days(tmp_path, until, price)
    assert DAY in asked
    assert updated[DAY.isoformat()]["cells"] == [["exec", MODEL, "normal", 5.0, 1.0]]
    assert updated[DAY.isoformat()]["missing"] == 0
    assert updated[DAY.isoformat()]["reads"] == [["handoff.md", 1.25, 2, 4000, 2500]]


def test_old_names_do_not_make_a_document_look_new(tmp_path: pathlib.Path) -> None:
    old = {"cells": [["exec", MODEL, "normal", 5.0, 1.0]], "missing": 0, "reads": [["起動:delivery", 2.0, 1, 50, 50]]}
    past = DAY - datetime.timedelta(days=1)
    path = tmp_path / "session-review" / "daily-costs.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({day.isoformat(): old for day in (DAY, past)}), encoding="utf-8")

    def price(day: datetime.date) -> dict[str, Any]:
        return {
            "pruned": day < DAY,
            "usd_by_role_model_kind": [],
            "missing_sessions": [],
            "read_items": {"起動資料:lane.md": [2.0, 1, 50, 50]},
        }

    here = saved_days(tmp_path, datetime.datetime(2026, 12, 7, 9).astimezone(), price)
    assert here[DAY.isoformat()]["cells"] == old["cells"]
    lines = comparison({"here": here}, _adopted(dict.fromkeys(here, {"normal": 5})), DAY, {})
    assert any(line.startswith("| 起動資料:lane.md |") and line.endswith("|  |") for line in lines)
    assert any("前の日々の中央値（0日分）" in line for line in lines)


def test_saved_days_recalculates_existing_days_with_control_characters_in_reads(tmp_path: pathlib.Path) -> None:
    until = datetime.datetime(2026, 12, 7, 9).astimezone()
    path = tmp_path / "session-review" / "daily-costs.json"
    path.parent.mkdir(parents=True)
    polluted = {
        DAY.isoformat(): {
            "cells": [["exec", MODEL, "normal", 5.0, 1.0]],
            "missing": 0,
            "read_format": "nested-startup-documents",
            "reads": [
                ["skills/\x00/SKILL.md", 1.6693, 33, 66000, 3000],
                ["skills/\x00/references/review.md", 0.4401, 18, 18000, 2000],
            ],
        }
    }
    path.write_text(json.dumps(polluted, ensure_ascii=False), encoding="utf-8")
    asked: list[datetime.date] = []

    def price(day: datetime.date) -> dict[str, Any]:
        asked.append(day)
        return {
            "pruned": day < DAY,
            "usd_by_role_model_kind": [],
            "missing_sessions": [],
            "read_items": {"SKILL.md": [1.6693, 33, 66000, 3000], "review.md": [0.4401, 18, 18000, 2000]},
        }

    updated = saved_days(tmp_path, until, price)
    assert DAY in asked
    assert updated[DAY.isoformat()]["cells"] == [["exec", MODEL, "normal", 5.0, 1.0]]
    assert updated[DAY.isoformat()]["missing"] == 0
    assert updated[DAY.isoformat()]["reads"] == [
        ["SKILL.md", 1.6693, 33, 66000, 3000],
        ["review.md", 0.4401, 18, 18000, 2000],
    ]
    saved_text = path.read_text(encoding="utf-8")
    assert "\x00" not in saved_text


def test_comparison_sanitizes_control_characters_from_unupdated_hosts() -> None:
    past = (DAY - datetime.timedelta(days=1)).isoformat()
    here = {
        past: {
            "cells": [["exec", MODEL, "normal", 10.0, 1.0]],
            "missing": 0,
            "read_format": "nested-startup-documents",
            "reads": [["SKILL.md", 1.0, 2, 2000, 1000]],
        },
        DAY.isoformat(): {
            "cells": [["exec", MODEL, "normal", 10.0, 1.0]],
            "missing": 0,
            "read_format": "nested-startup-documents",
            "reads": [["SKILL.md", 1.0, 2, 2000, 1000]],
        },
    }
    unupdated = {
        past: {
            "cells": [["exec", MODEL, "normal", 5.0, 1.0]],
            "missing": 0,
            "read_format": "nested-startup-documents",
            "reads": [["skills/\x00/SKILL.md", 0.5, 1, 1000, 1000]],
        },
        DAY.isoformat(): {
            "cells": [["exec", MODEL, "normal", 5.0, 1.0]],
            "missing": 0,
            "read_format": "nested-startup-documents",
            "reads": [["skills/\x00/SKILL.md", 1.5, 3, 3000, 1500], ["bad\nname\t.md", 1.2, 1, 1000, 1000]],
        },
    }
    lines = comparison({"here": here, "old": unupdated}, _adopted(dict.fromkeys(here, {"normal": 5})), DAY, {})
    rendered = "\n".join(lines)
    assert all(ch == "\n" or (ord(ch) >= 0x20 and ch != "\ue000") for ch in rendered)
    assert any(line.startswith("| bad name .md |") for line in lines)
