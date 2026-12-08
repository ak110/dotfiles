import pathlib

from agent_toolkit._common import review_batch_observation as rules
from agent_toolkit._common import session_review, session_review_analysis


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
