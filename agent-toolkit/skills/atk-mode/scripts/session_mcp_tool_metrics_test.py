from __future__ import annotations

import datetime
import json
from pathlib import Path

import session_mcp_tool_metrics


def test_paired_calls_use_start_week_and_count_partial_rotation(tmp_path: Path) -> None:
    log = tmp_path / "agents-server-tool-calls.jsonl"
    previous = log.with_suffix(".jsonl.1")

    def line(call_id: int, phase: str, minute: int, **extra: object) -> str:
        return (
            json.dumps(
                {
                    "timestamp": f"2026-11-29T12:{minute:02}:00+00:00",
                    "tool": "start",
                    "version": "2.323.1",
                    "transport": "mcp",
                    "instance_id": "one",
                    "call_id": call_id,
                    "phase": phase,
                    **extra,
                }
            )
            + "\n"
        )

    previous.write_text(line(1, "start", 2) + line(2, "start", 3), encoding="utf-8")
    log.write_text(
        line(1, "end", 4, result="success", elapsed_ms=2, dropped=2)
        + line(2, "end", 5, result="waiting", elapsed_ms=20)
        + line(3, "start", 6)
        + line(4, "end", 7, result="cancelled", elapsed_ms=1)
        + line(3, "end", 31, result="success", elapsed_ms=3),
        encoding="utf-8",
    )
    rows, coverage = session_mcp_tool_metrics.measure(
        log,
        datetime.datetime.fromisoformat("2026-11-29T12:00:00+00:00"),
        datetime.datetime.fromisoformat("2026-11-29T12:30:00+00:00"),
        lambda timestamp: timestamp.date().isoformat(),
    )

    (row,) = rows
    assert row["count"] == 3
    assert row["week"] == "2026-11-29"
    assert row["tool"] == "start"
    assert row["version"] == "2.323.1"
    assert row["results"]["success"] == row["results"]["waiting"] == row["results"]["unknown"] == 1
    assert row["results"]["cancelled"] == 0
    assert row["median_ms"] == 11
    assert row["p95_ms"] == 20
    assert coverage["period_start_not_retained"]
    assert coverage["dropped_rows_reported"] == 2
    assert coverage["ends_without_in_period_start"] == 1
    assert coverage["malformed_rows"] == 0


def _measure_ends(tmp_path: Path, tool: str, ends: list[dict]) -> tuple[dict, dict]:
    log = tmp_path / "agents-server-tool-calls.jsonl"
    rows = []
    for call_id, extra in enumerate(ends):
        base = {
            "timestamp": "2026-11-29T12:01:00+00:00",
            "tool": tool,
            "version": "1",
            "instance_id": "one",
            "call_id": call_id,
        }
        rows.append({**base, "phase": "start"})
        rows.append({**base, "phase": "end", "elapsed_ms": 1, **extra})
    log.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    (row,), coverage = session_mcp_tool_metrics.measure(
        log,
        datetime.datetime.fromisoformat("2026-11-29T12:00:00+00:00"),
        datetime.datetime.fromisoformat("2026-11-29T12:30:00+00:00"),
        lambda timestamp: timestamp.date().isoformat(),
    )
    return row, coverage


def test_input_error_kinds_count_only_classified_rows_and_reject_mismatched_kind(tmp_path: Path) -> None:
    row, coverage = _measure_ends(
        tmp_path,
        "show",
        [
            {"result": "invalid_input", "input_error": "missing_required", "ignored_fields": 1},
            {"result": "invalid_input", "input_error": "type_mismatch"},
            {"result": "invalid_input"},
            {"result": "success", "ignored_fields": 2},
            {"result": "success", "input_error": "type_mismatch"},
            {"result": "invalid_input", "input_error": "unknown_kind"},
        ],
    )

    assert row["results"]["invalid_input"] == 3
    assert row["results"]["unknown"] == 2
    assert row["input_errors"] == {"unknown_tool": 0, "missing_required": 1, "type_mismatch": 1, "other": 0}
    assert row["calls_with_ignored_fields"] == 2
    assert coverage["malformed_rows"] == 2


def test_unexpected_errors_count_by_exception_type_and_old_rows_as_unknown(tmp_path: Path) -> None:
    row, coverage = _measure_ends(
        tmp_path,
        "start",
        [
            {"result": "unexpected_error", "exception_type": "ValueError"},
            {"result": "unexpected_error", "exception_type": "ValueError"},
            {"result": "unexpected_error", "exception_type": "RuntimeError"},
            {"result": "unexpected_error"},
            {"result": "success", "exception_type": "ValueError"},
        ],
    )

    assert row["results"]["unexpected_error"] == 4
    assert row["unexpected_error_types"] == {"RuntimeError": 1, "ValueError": 2, "不明": 1}
    assert coverage["malformed_rows"] == 1
