import json
import pathlib

import process_loop_quality


def test_quality_record_records_unreviewed_and_filtered_candidates_as_gaps(tmp_path: pathlib.Path, capsys) -> None:
    prepared = tmp_path / "prepared.json"
    judgments = tmp_path / "judgments.json"
    output = tmp_path / "process-loop-quality.json"
    prepared.write_text(
        json.dumps(
            {
                "id": "batch",
                "notes_revision": None,
                "gaps": ["準備時の欠落"],
                "filtered_out": {"corrective-awi:source:surplus-improvement": 12},
                "candidates": [
                    {
                        "id": "new-answer",
                        "kind": "uwi-answer",
                        "evidence": "private-notes:rev:2026/12/20261210-110000-001.md#p1",
                    },
                    {
                        "id": "conv-completion",
                        "kind": "completion-review",
                        "location": {"record": "/rec/session.jsonl", "line": 42},
                        "evidence": "/tmp/bundle/timeline.jsonl",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    observation = {
        "id": "new-window",
        "since": "2026-12-10T10:00:00+09:00",
        "until": "2026-12-10T12:00:00+09:00",
        "channels": dict.fromkeys(("conversation", "awi-comment", "uwi-answer", "adoption"), False),
        "checkpoints": {},
        "gaps": ["取得範囲が未確認"],
    }
    judgments.write_text(json.dumps({"observations": [], "decisions": []}), encoding="utf-8")
    args = ["record", "--prepared", str(prepared), "--judgments", str(judgments), "--output", str(output)]
    assert process_loop_quality.main(args) == 1
    assert "件数が0件でも観測した区間" in capsys.readouterr().err
    judgments.write_text(json.dumps({"observations": [observation], "decisions": []}), encoding="utf-8")
    assert process_loop_quality.main(args) == 0
    saved = json.loads(output.read_text(encoding="utf-8"))
    gaps = saved["observations"][0]["gaps"]
    assert "準備時の欠落" in gaps
    assert "未確認の候補: 2件（completion-review 1件・uwi-answer 1件）" in gaps
    assert "対象外とした候補: 12件（corrective-awi:source:surplus-improvement 12件）" in gaps
    by_evidence = {row["evidence"][0]: row for row in saved["decisions"]}
    assert set(by_evidence) == {"new-answer", "conv-completion"}
    assert by_evidence["new-answer"]["status"] == "unknown"
    assert by_evidence["conv-completion"]["status"] == "unknown"
    assert by_evidence["conv-completion"]["references"] == ["/rec/session.jsonl:42", "/tmp/bundle/timeline.jsonl"]
    judgments.write_text(
        json.dumps(
            {
                "observations": [observation],
                "decisions": [
                    {
                        "id": "unclassified",
                        "at": "2026-12-10T12:00:00+09:00",
                        "observed_at": "2026-12-10T11:00:00+09:00",
                        "status": "unknown",
                        "evidence": ["new-answer", "conv-completion"],
                        "references": ["wi:20261210-110000-001.md", "/rec/session.jsonl:42"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert process_loop_quality.main(args) == 0
    saved_with_decision = json.loads(output.read_text(encoding="utf-8"))
    assert saved_with_decision["decisions"][0]["status"] == "unknown"
    assert not any("未確認の候補" in gap for gap in saved_with_decision["observations"][0]["gaps"])


def test_quality_record_refuses_evidence_shared_by_separate_events(tmp_path: pathlib.Path, capsys) -> None:
    prepared, judgments, output = (tmp_path / name for name in ("prepared.json", "judgments.json", "process-loop-quality.json"))
    prepared.write_text(
        json.dumps({"id": "batch", "notes_revision": None, "gaps": [], "candidates": [{"id": "answer"}]}), encoding="utf-8"
    )
    observation = {
        "id": "window",
        "since": "2026-12-10T10:00:00+09:00",
        "until": "2026-12-10T12:00:00+09:00",
        "channels": dict.fromkeys(("conversation", "awi-comment", "uwi-answer", "adoption"), False),
        "checkpoints": {},
    }

    def record(*decisions: tuple[str, str, str | None]) -> int:
        rows = [
            {
                "id": identifier,
                "at": at,
                "observed_at": "2026-12-10T11:00:00+09:00",
                "status": "confirmed",
                "axes": ["user-defect"],
                "evidence": ["answer"],
                "references": ["wi:20261210-110000-001.md"],
                "parts": {} if part is None else {"answer": part},
            }
            for identifier, at, part in decisions
        ]
        judgments.write_text(json.dumps({"observations": [observation], "decisions": rows}), encoding="utf-8")
        return process_loop_quality.main(
            ["record", "--prepared", str(prepared), "--judgments", str(judgments), "--output", str(output)]
        )

    first, later = "2026-12-10T12:00:00+09:00", "2026-12-10T13:00:00+09:00"
    for part in (None, "1つ目"):
        assert record(("slow", first, part), ("wrong", first, part)) == 1
        error = capsys.readouterr().err
        assert "answer" in error and "slow, wrong" in error and "parts" in error
        assert not output.exists()
    assert record(("slow", first, "1つ目"), ("wrong", first, "2つ目")) == 0
    assert record(("slow", first, None), ("slow", later, None)) == 0
