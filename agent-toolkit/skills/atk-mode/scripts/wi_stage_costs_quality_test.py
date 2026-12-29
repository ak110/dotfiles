from __future__ import annotations

import datetime
import pathlib
from typing import Any

from wi_stage_costs_daily import start_of
from wi_stage_costs_quality import quality_table

LAST = datetime.date(2026, 12, 23)
OLD = LAST - datetime.timedelta(days=6)
"""木曜。3日の追跡は終わり、7日の追跡は終わっていない。 pyfltr: allow-comment(判断の理由)"""
NOW = start_of(LAST + datetime.timedelta(days=1))


def _write(notes: pathlib.Path, day: datetime.date, number: int, header: str, body: str = "") -> str:
    name = f"{day:%Y%m%d}-120000-{number:03}.md"
    path = notes / f"{day:%Y}" / f"{day:%m}" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntype: awi\n{header}\n---\n\n# 件名\n\n{body}", encoding="utf-8")
    return name


def _adopted(notes: pathlib.Path, day: datetime.date, number: int, header: str) -> dict[str, Any]:
    name = _write(notes, day, number, f"state: adopted\n{header}")
    return {"name": name, "at": start_of(day) + datetime.timedelta(hours=1), "counted": True}


def _bug(notes: pathlib.Path, day: datetime.date, number: int, lines: str, header: str = "source: implement") -> str:
    return _write(notes, day, number, f"state: inbox\nkind: bug\n{header}", f"## 原因分析\n\n{lines}\n")


def _cells(lines: list[str]) -> dict[str, list[str]]:
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines if line.startswith("| ")]
    return {row[0]: row[1:] for row in rows}


def _caused(name: str, found: str = "使用中に発生") -> str:
    return f"- 持ち込んだAWI: `{name}`\n- 見つかり方: {found}"


def test_rate_counts_adopted_awis_named_by_later_defects(tmp_path: pathlib.Path) -> None:
    kinds = ["kind: bug", "kind: bug", "kind: feature", "scope: self", "kind: bug\nsource: surplus-improvement"]
    processed = [_adopted(tmp_path, OLD, number, header) for number, header in enumerate(kinds)]
    names = [wi["name"] for wi in processed]
    soon, late = OLD + datetime.timedelta(days=1), OLD + datetime.timedelta(days=4)
    _bug(tmp_path, soon, 10, _caused(names[0]))
    _bug(tmp_path, soon, 11, _caused(names[0], "ユーザーの指摘"))
    _bug(tmp_path, soon, 12, _caused(names[4]))
    _bug(tmp_path, soon, 13, "- 持ち込んだAWI: 不明\n- 見つかり方: 点検")
    _bug(tmp_path, soon, 14, "- 原因: 書き漏らした")
    _bug(tmp_path, soon, 15, "- 持ち込んだAWI: 採用した変更の不備ではない")
    _bug(tmp_path, soon, 16, _caused(names[1]), "source: session-review")
    _bug(tmp_path, late, 17, _caused(names[2]))
    rows = _cells(quality_table(tmp_path, processed, LAST, NOW))
    assert rows["前の7日"] == [
        "5",
        "3（60%）",
        "2",
        "1",
        "1",
        "25.0%（1/4）",
        "まだ数えられない",
        "ユーザーの指摘1・使用中に発生1",
        "不明1・記入なし3／9",
        "1",
    ]


def test_tracking_gets_the_same_number_of_days_for_every_adoption(tmp_path: pathlib.Path) -> None:
    processed = [_adopted(tmp_path, OLD, 0, "kind: feature")]
    _bug(tmp_path, OLD + datetime.timedelta(days=4), 10, _caused(processed[0]["name"]))
    later = NOW + datetime.timedelta(days=7)
    assert _cells(quality_table(tmp_path, processed, LAST, later))["前の7日"][5:8] == ["0.0%（0/1）", "100.0%（1/1）", "なし"]


def test_periods_before_the_records_began_are_unknown_not_zero(tmp_path: pathlib.Path) -> None:
    processed = [_adopted(tmp_path, OLD, 0, "kind: feature")]
    _bug(tmp_path, OLD + datetime.timedelta(days=1), 10, "- 原因: 設定")
    assert _cells(quality_table(tmp_path, processed, LAST, NOW))["前の7日"][5:8] == ["不明"] * 3


def test_only_periods_after_the_first_record_can_have_no_defects(tmp_path: pathlib.Path) -> None:
    processed = [_adopted(tmp_path, OLD, 0, "kind: feature")]
    assert _cells(quality_table(tmp_path, processed, LAST, NOW))["前の7日"][5] == "不明"
    _bug(tmp_path, LAST, 10, "- 持ち込んだAWI: 不明\n- 見つかり方: 点検")
    assert _cells(quality_table(tmp_path, processed, LAST, NOW))["前の7日"][5] == "不明"
    _bug(tmp_path, OLD - datetime.timedelta(days=5), 11, "- 持ち込んだAWI: 不明\n- 見つかり方: 点検")
    assert _cells(quality_table(tmp_path, processed, LAST, NOW))["前の7日"][5] == "0.0%（0/1）"


def test_unreadable_records_are_unknown_not_zero(tmp_path: pathlib.Path) -> None:
    processed = [_adopted(tmp_path, LAST, 0, "kind: bug")]
    broken = tmp_path / f"{LAST:%Y/%m}" / f"{LAST:%Y%m%d}-130000-001.md"
    broken.write_bytes(b"\xff\xfe")
    lines = quality_table(tmp_path, processed, LAST, NOW)
    assert _cells(lines)["この日"] == ["1", "1（100%）", "1", "0", "0", *["不明"] * 5]
    assert any(line.startswith("不備の記録を読めない") for line in lines)
