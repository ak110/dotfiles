from __future__ import annotations

import datetime
import pathlib

from agent_toolkit._atk.loop import lead_time, snapshot
from agent_toolkit._testing.process_loop_snapshot_support import write_wi

_NOW = datetime.datetime(2026, 12, 20, 12, 0).astimezone()


def _adopt(
    notes: pathlib.Path, serial: int, *, hours: float, ago: float = 1, repo: str = "example.com/a", extra: str = ""
) -> None:
    adopted = _NOW - datetime.timedelta(hours=ago)
    registered = adopted - datetime.timedelta(hours=hours)
    write_wi(
        notes / f"{registered:%Y/%m}" / f"{registered:%Y%m%d-%H%M%S}-{serial:03d}.md",
        frontmatter=f"target_repo: {repo}\ntype: awi\nstate: adopted\nadopted_at: '{adopted.isoformat()}'\n{extra}",
        body="# 採用済み",
    )


def _measure(notes: pathlib.Path) -> dict[str, lead_time.LeadTime]:
    entries = snapshot.scan_entries(notes)
    assert entries is not None
    return lead_time.measure(entries, _NOW.timestamp())


def test_lead_time_counts_only_recent_waiting_work_per_repository(tmp_path: pathlib.Path) -> None:
    for serial, hours in enumerate((1, 2, 3, 4, 5, 6, 7, 8, 9, 100), start=1):
        _adopt(tmp_path, serial, hours=hours)
    _adopt(tmp_path, 20, hours=500, ago=49)
    _adopt(tmp_path, 21, hours=500, extra="observes: 20261219-120000-001.md")
    _adopt(tmp_path, 22, hours=0, extra="source: implement\nmerge_branch: feat/sample")
    for serial in range(30, 34):
        _adopt(tmp_path, serial, hours=1, repo="example.com/few")

    measured = _measure(tmp_path)

    assert measured == {"example.com/a": {"count": 10, "half_hours": 5.0, "ninety_percent_hours": 9.0}}
    assert "example.com/a 半分は5.0時間以内・9割は9.0時間以内（10件）" in lead_time.line(measured)


def test_lead_time_line_tells_missing_records_from_no_result(tmp_path: pathlib.Path) -> None:
    assert lead_time.line(None).endswith("取得不能")
    assert lead_time.line(_measure(tmp_path)).endswith("リポジトリなし")
