import pathlib

from agent_toolkit._common import review_batch_observation as rules
from agent_toolkit._common import session_review, session_review_analysis, session_review_lines


def _template(tmp_path: pathlib.Path, names: tuple[str, ...]) -> tuple[pathlib.Path, str]:
    writer = session_review.BatchWriter(tmp_path / "batch.json")
    for name in names:
        event = {"hook_event_name": "SessionStart", "session_id": name, "transcript_path": str(tmp_path / f"{name}.jsonl")}
        assert session_review.record(event, host="claude")
    writer.create({"run_id": "batch", "targets": session_review.pending(), "prepared": []})
    path = session_review_analysis.ensure(writer)
    return path, path.read_text(encoding="utf-8")


def test_template_states_come_from_the_shared_definitions(tmp_path: pathlib.Path) -> None:
    _path, text = _template(tmp_path, ())
    aggregates = text.partition("## 横断の集計\n")[2]
    assert rules.states_guide(rules.AGGREGATE_STATES) in aggregates
    assert rules.states_guide(rules.TARGET_STATES) in text.partition("## 対象ごとの分析\n")[2]
    rows = [line for line in aggregates.splitlines() if line.startswith("- ")]
    assert rows == [f"- {label}: 未着手" for label in rules.AGGREGATE_ROWS]
    assert set(rules.AGGREGATES.values()) <= set(rules.AGGREGATE_ROWS)
    assert rules.aggregate_expected("未着手") is True
    assert rules.TARGET_STATES["未着手"][0] is False


def test_unfinished_uses_the_target_state_definition(tmp_path: pathlib.Path) -> None:
    path, text = _template(tmp_path, ("done", "partial", "fresh"))
    text = text.replace("| done | 未着手 |", "| done | 完了 |").replace("| partial | 未着手 |", "| partial | 途中 |")
    path.write_text(text, encoding="utf-8")
    batch = session_review.BatchWriter(tmp_path / "batch.json").load()
    assert set(session_review_analysis.unfinished(tmp_path / "batch.json", batch)) == {"partial", "fresh"}


def test_completed_target_names_every_mandatory_candidate(tmp_path: pathlib.Path) -> None:
    path, text = _template(tmp_path, ("one",))
    manifest = tmp_path / "batch.json"
    writer = session_review.BatchWriter(manifest)
    candidates = ["c0003", "c0011", "c0012", "c0013"]
    writer.prepare({"host": "claude", "session_id": "one", "mandatory_candidates": candidates})
    row = next(line for line in text.splitlines() if line.startswith("| one |"))

    def missing(conclusion: str) -> tuple[str, ...]:
        cells = row.replace("| 未着手 |", "| 完了 |").rpartition("| なし |")[0] + f"| {conclusion} |"
        path.write_text(text.replace(row, cells), encoding="utf-8")
        return session_review_analysis.unfinished(manifest, writer.load())

    assert missing("c0003は見送り。c0011〜c0013は採用") == ()
    [found] = missing("c0003は見送り。c0011は採用")
    assert "c0012、c0013" in found and "c0011" not in found


def test_uwi_threads_section_renders_and_blocks_unfinished(tmp_path: pathlib.Path) -> None:
    manifest = tmp_path / "batch.json"
    writer = session_review.BatchWriter(manifest)
    with session_review_lines.edit() as ledger:
        line_ids = session_review_lines.add(
            ledger, [session_review_lines.Found("気付いた改善点: テスト改善", "sess-a")], now=1.0
        )
    writer.create({"run_id": "batch", "targets": [], "prepared": [], "line_ids": line_ids})
    path = session_review_analysis.ensure(
        writer,
        uwi_threads=[
            {
                "wi_file": "20261227-100000-001.md",
                "target_repo": "github.com/example/repo",
                "title": "方針確認",
                "rounds": 2,
                "sessions": ["sess-a", "sess-b"],
                "transcript": "[agent/question 2026-12-27]\n```sh\necho hi\n```\n````\nA\n````\n\n[user/answer 2026-12-27]\nA",
            }
        ],
    )
    text = path.read_text(encoding="utf-8")
    assert "## UWIスレッド単位の振り返り" in text
    assert "`````text" in text
    assert "| 20261227-100000-001.md | 未着手 |" in text
    assert "[user/answer 2026-12-27]" in text

    batch = writer.load()
    line_id = line_ids[0]
    text = text.replace(f"| {line_id} |  |  |", f"| {line_id} | 見送り | 理由 |")
    path.write_text(text, encoding="utf-8")
    assert session_review_analysis.unfinished(manifest, batch) == ("20261227-100000-001.md（状態が未完了）",)
    path.write_text(text.replace("| 20261227-100000-001.md | 未着手 |", "| 20261227-100000-001.md | 完了 |"), encoding="utf-8")
    assert session_review_analysis.unfinished(manifest, batch) == (
        "20261227-100000-001.md（結論が空か「なし」。問題と対策か「問題なし」を書く）",
    )
    completed = text.replace(
        "| 20261227-100000-001.md | 未着手 | github.com/example/repo | 2往復 | sess-a、sess-b | なし |",
        "| 20261227-100000-001.md | 完了 | github.com/example/repo | 2往復 | sess-a、sess-b | 問題なし |",
    )
    path.write_text(completed, encoding="utf-8")
    assert session_review_analysis.unfinished(manifest, batch) == ()
