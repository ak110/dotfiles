import datetime

from agent_toolkit._atk import phase_costs


def _operation(
    record: str, line: int, command: str, start: int, end: int | None, result: str = "終了: 成功:"
) -> list[dict[str, object]]:
    scope = {"record": record}
    events: list[dict[str, object]] = [
        {**scope, "line": line, "kind": "tool-call", "timestamp": f"2026-11-29T04:00:{start:02}Z", "text": command}
    ]
    if end is not None:
        events.append(
            {
                **scope,
                "input_line": line,
                "kind": "tool-result",
                "timestamp": f"2026-11-29T04:00:{end:02}Z",
                "text": result,
            }
        )
    return events


def test_classified_denominator_excludes_wait_and_overlap() -> None:
    current = [
        *_operation("a", 1, "atk lane integrate", 0, 10),
        *_operation("a", 3, "atk run-script pick-wi-check", 8, 14, "YAML構文が不正"),
        *_operation("b", 1, "atk run-script pick-wi-check", 12, 18, "未知の欄"),
        *_operation("a", 5, "gh run watch 1", 0, 40),
        *_operation("c", 1, "git commit", 19, 29, "応答のみ、終了は不明"),
        *_operation("a", 7, "git push", 41, None),
    ]

    result = phase_costs.report(current)

    assert result["costs"]["classified_seconds"] == 18
    assert result["costs"]["procedure_seconds"] == 8
    assert result["costs"]["procedure_ratio"] == 8 / 18
    assert result["costs"]["external_seconds"] == 40
    assert result["costs"]["unclassified_seconds"] == 10
    assert result["unobserved_calls"] == {"publication": 1}
    assert result["by_phase"]["selection"]["review"]
    assert not result["by_phase"]["integration"]["review"]
    assert not result["by_phase"]["publication-wait"]["review"]


def test_reference_is_never_replaced_by_current_slow_operations() -> None:
    reference = [event for i in range(3) for event in _operation(f"healthy-{i}", 1, "atk lane integrate", 0, 5)]
    current = [event for i in range(2) for event in _operation(f"slow-{i}", 1, "atk lane integrate", 0, 20)]
    comparison = phase_costs.report(current, reference=reference)["by_phase"]["integration"]
    assert comparison["reference_median_seconds"] == 5
    assert comparison["work_median_seconds"] == 20
    assert comparison["review"]
    insufficient = phase_costs.report(current, reference=reference[:2])["by_phase"]["integration"]
    assert insufficient["reference_median_seconds"] is None
    assert not insufficient["review"]


def test_planning_observes_current_and_legacy_wi_list_commands() -> None:
    events = [
        *_operation("a", 1, "atk run-script wi-processing-list-create -- --name example", 0, 3),
        *_operation("a", 3, "atk run-script plan-check -- /example.md", 4, 6),
    ]

    result = phase_costs.report(events)

    assert result["costs"]["classified_seconds"] == 5
    assert "planning" in result["by_phase"]


def test_handoff_phase_samples_keep_rounds_overlaps_and_missing_boundaries() -> None:
    lane_a = """2026-11-29T04:00:00Z 実行レビュー起動 [round 1]: accepted
2026-11-29T04:00:08Z 実行レビュー起動 [round 2]: accepted
2026-11-29T04:00:10Z 実行レビュー返却 [round 1]: returned
2026-11-29T04:00:25Z 実行レビュー受理 [round 2]: returned
2026-11-29T04:00:26Z 実行レビュー受理: duplicate
2026-11-29T04:00:26Z 統合開始: working
"""
    lane_b = """2026-11-29T04:00:07Z 実装開始: working
2026-11-29T04:00:18Z 実装終了: committed
"""
    healthy = "2026-11-29T04:00:00Z 統合開始: working\n2026-11-29T04:00:05Z 統合完了: finalized"
    result = phase_costs.handoff_report(
        {"lane-a": lane_a, "lane-b": lane_b},
        [healthy] * 3,
        observed_at=datetime.datetime.fromisoformat("2026-11-29T04:00:50Z"),
    )
    assert result["union_seconds"] == 25
    assert result["by_phase"]["review"]["samples"] == 2
    assert [row["unit"] for row in result["observations"] if row["phase"] == "review"] == ["round 1", "round 2"]
    assert result["unpaired"] == {"review": 1}
    assert result["open"] == [
        {
            "handoff": "lane-a",
            "phase": "integration",
            "unit": "",
            "elapsed_seconds": 24,
            "reference_median_seconds": 5,
            "needs_check": True,
        }
    ]


def test_recorded_review_turns_keep_distinct_intervals_from_same_session() -> None:
    session = "8a223e44-3c95-7b92-9d76-568d2d0575c3"

    def run(turn: int, start: str, end: str) -> dict[str, object]:
        return {
            "model_type": "review",
            "status": "completed",
            "turn_seq": turn,
            "session_id": session,
            "started_at": f"2026-11-29T04:00:{start}Z",
            "updated_at": f"2026-11-29T04:00:{end}Z",
        }

    first = run(1, "00", "05")
    later = run(2, "10", "17")
    result = phase_costs.handoff_report(
        {"handoff": f"2026-11-29T04:00:00Z 実行レビュー開始: session {session}"},
        [],
        observed_at=datetime.datetime.fromisoformat("2026-11-29T04:00:20Z"),
        recorded_runs={"first": first, "later": later, "duplicate": later},
    )

    assert result["by_phase"]["review"]["samples"] == 2
    assert result["union_seconds"] == 12
    assert [(item["unit"], item["seconds"]) for item in result["observations"]] == [
        (session, 5),
        (f"{session} turn 2", 7),
    ]
    assert result["open"] == []
