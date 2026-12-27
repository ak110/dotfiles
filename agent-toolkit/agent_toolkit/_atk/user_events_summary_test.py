import json
import pathlib

import pytest

from agent_toolkit._atk import user_events_summary


def test_lists_user_rows_with_record_position_and_head(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    long_text = "一" * 30 + "\n" + "二" * 40
    rows = [
        {"kind": "user", "text": "短い発話", "line": 9, "record": "claude:aaa"},
        {"kind": "assistant", "text": "応答", "line": 10, "record": "claude:aaa"},
        {"kind": "user", "text": long_text, "line": 111, "record": "claude:aaa"},
    ]
    saved = tmp_path / "output.txt"
    saved.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows) + "読めない行\n", encoding="utf-8")

    user_events_summary.summarize_saved_user_events(saved, 4096)

    assert capsys.readouterr().out.splitlines() == [
        "発話: record=claude:aaa line=9 短い発話",
        "発話: record=claude:aaa line=111 " + "一" * 30 + " " + "二" * 29 + "…",
    ]


def test_reports_zero_when_no_user_rows(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    saved = tmp_path / "output.txt"
    saved.write_text(json.dumps({"kind": "warning", "text": "一致なし"}, ensure_ascii=False) + "\n", encoding="utf-8")

    user_events_summary.summarize_saved_user_events(saved, 4096)

    assert capsys.readouterr().out == "発話: 0件\n"


def test_full_listing_boundary_is_measured_in_utf8_bytes(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    saved = tmp_path / "output.txt"
    text = "一" * 60
    rows = [{"kind": "user", "text": text, "line": line, "record": "claude:aaa"} for line in range(30)]
    saved.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    expected = "".join(f"発話: record=claude:aaa line={row['line']} {text}\n" for row in rows)
    boundary = len(expected.encode("utf-8"))

    user_events_summary.summarize_saved_user_events(saved, boundary)
    assert capsys.readouterr().out == expected

    user_events_summary.summarize_saved_user_events(saved, boundary - 1)
    shortened = capsys.readouterr().out
    assert shortened.startswith("発話: 全30件\n")
    assert shortened.count("発話: record=") == 20
    assert len(shortened.encode("utf-8")) < boundary
    guide = shortened.splitlines()[-1]
    assert "--user-events-file" in guide and "--user-event-at" in guide
    assert "jq" not in guide and "sed" not in guide


def test_empty_scan_reports_scope_and_losses(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    saved = tmp_path / "scan.jsonl"
    summary = {"kind": "summary", "scan_roots": ["projects", "sessions"], "record_count": 5, "unresolved_record_count": 2}
    saved.write_text(json.dumps(summary), encoding="utf-8")
    user_events_summary.summarize_saved_user_events(saved, 4096)
    output = capsys.readouterr().out
    assert "projects" in output and "sessions" in output and "欠落: 2件" in output and "unresolved-record" in output
