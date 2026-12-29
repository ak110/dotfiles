from __future__ import annotations

import datetime
import pathlib
from typing import Any

import pytest
from agent_toolkit._atk import review_quality_sources
from agent_toolkit._common import review_quality
from wi_stage_costs_daily import start_of
from wi_stage_costs_quality import quality_table

LAST = datetime.date(2026, 12, 23)
OLD = LAST - datetime.timedelta(days=2)


def _adopted(notes: pathlib.Path, day: datetime.date, number: int, kind: str | None) -> dict[str, Any]:
    name = f"{day:%Y%m%d}-000000-{number:03}.md"
    path = notes / f"{day:%Y}" / f"{day:%m}" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\ntype: awi\n{f'kind: {kind}{chr(10)}' if kind else ''}state: adopted\n---\n", encoding="utf-8")
    return {"name": name, "at": start_of(day) + datetime.timedelta(hours=1), "counted": True}


def _cells(lines: list[str]) -> dict[str, list[str]]:
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines if line.startswith("| ")]
    return {row[0]: row[1:] for row in rows}


def _decision(identity: str, day: datetime.date, wi: str | None, status: Any) -> review_quality.Decision:
    at = start_of(day) + datetime.timedelta(hours=2)
    return review_quality.Decision(
        id=identity,
        at=at,
        observed_at=at,
        wi=wi,
        status=status,
        axes=("incomplete-wi",) if status == "confirmed" else (),
        evidence=(identity,),
        references=(identity,),
    )


def test_defects_found_later_belong_to_the_day_of_the_adoption(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kinds = ["bug", "bug", "feature", None]
    processed = [_adopted(tmp_path, OLD, number, kind) for number, kind in enumerate(kinds)]
    processed.append(_adopted(tmp_path, LAST, 0, "feature"))
    observation = review_quality.Observation(
        id="all",
        since=start_of(LAST - datetime.timedelta(days=40)),
        until=start_of(LAST),
        channels=dict.fromkeys(review_quality.CHANNELS, True),
        checkpoints=dict.fromkeys(review_quality.CHANNELS, ("record:1",)),
    )
    batch = review_quality.QualityBatch(
        id="batch",
        observations=(observation,),
        decisions=(
            _decision("found", LAST, processed[0]["name"], "confirmed"),
            _decision("unknown", OLD, processed[1]["name"], "unknown"),
        ),
    )
    monkeypatch.setattr(review_quality_sources, "reports", lambda _notes: [batch])
    rows = _cells(quality_table(tmp_path, processed, LAST))
    partial = batch.model_copy(update={"observations": (observation.model_copy(update={"gaps": ("一部だけ読んだ",)}),)})
    monkeypatch.setattr(review_quality_sources, "reports", lambda _notes: [partial])
    assert _cells(quality_table(tmp_path, processed, LAST))["前の7日"][-1] == "記録に欠けの記載7日"
    assert rows["前の7日"] == ["4", "2（50%）", "2", "1", "1", "1（25.0%以上）", "1", "なし"]
    assert rows["この日"] == [
        "1",
        "0（0%）",
        "0",
        "1",
        "0",
        "0（0.0%以上）",
        "0",
        "対話1日・AWIのコメント1日・UWIの回答1日・記録に欠けの記載1日",
    ]


def test_unreadable_quality_records_are_unknown_not_zero(tmp_path: pathlib.Path) -> None:
    lines = quality_table(tmp_path, [_adopted(tmp_path, LAST, 0, "bug")], LAST)
    assert _cells(lines)["この日"] == ["1", "1（100%）", "1", "0", "0", "不明", "不明", "不明"]
    assert any(line.startswith("不備の記録を読めない") for line in lines)
