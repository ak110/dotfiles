import json
import pathlib

import process_loop_quality


def test_quality_record_does_not_finalize_unreviewed_candidates(tmp_path: pathlib.Path, capsys) -> None:
    prepared = tmp_path / "prepared.json"
    judgments = tmp_path / "judgments.json"
    output = tmp_path / "process-loop-quality.json"
    prepared.write_text(
        json.dumps({"id": "batch", "notes_revision": None, "gaps": [], "candidates": [{"id": "new-answer"}]}),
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
    assert process_loop_quality.main(args) == 1
    assert "判定・未確定の記録が無い候補" in capsys.readouterr().err
    assert not output.exists()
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
                        "evidence": ["new-answer"],
                        "references": ["wi:20261210-110000-001.md"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert process_loop_quality.main(args) == 0
    assert json.loads(output.read_text(encoding="utf-8"))["decisions"][0]["status"] == "unknown"
