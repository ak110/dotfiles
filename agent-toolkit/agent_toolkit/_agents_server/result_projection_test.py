"""`_agents_server/result_projection.py`の振る舞いを検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
# pylint: disable=protected-access
import pytest

from agent_toolkit._agents_server import (
    result_projection,
    state,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def test_repeated_result_keeps_improvement_original_but_not_full_instructions() -> None:
    message = "- 気付いた改善点: 同じ案内を毎回読む。"
    first = result_projection.with_result_next_action({"status": "completed", "agent_message": message}, None)
    repeated = result_projection.with_result_next_action(first, None)
    assert repeated["agent_message"] == message
    assert len(repeated["next_action"]) < 120
    assert repeated["next_action"].count("受領後の扱い") == 1
    assert repeated["read_requirements"] == ["agent-toolkit:delegate/references/delegation-receiving.md#「受領後の扱い」"]


def test_review_wait_statement_does_not_request_review_receipt() -> None:
    """レビュー担当の待機表明を、指摘を受領した完了結果として案内しない。"""
    held = {
        "status": "completed",
        "agent_message": "待機中: child",
        "error": {"heldResultFinalized": True},
    }
    waiting = result_projection.with_result_next_action(held, "scope-review")
    assert "`show`" in waiting["next_action"]
    assert "send_message" not in waiting["next_action"]
    assert "レビュー結果を受領しました" not in waiting["next_action"]
    assert "read_requirements" not in waiting

    finished = result_projection.with_result_next_action({"status": "completed", "agent_message": "適合"}, "scope-review")
    assert "レビュー結果を受領しました" in finished["next_action"]
    assert finished["read_requirements"]


def test_unobserved_child_guidance_preserves_final_review() -> None:
    """未回収の子がいても最終本文を待機表明と取り違えず、元の所有者へ回収を案内する。"""
    result = result_projection.with_result_next_action(
        {"status": "completed", "agent_message": "適合", "error": {"unobservedSessions": ["child-1"]}},
        "scope-review",
    )
    assert result["error"]["unobservedSessions"] == ["child-1"]
    assert result["agent_message"] == "適合"
    assert "レビュー結果を受領しました" in result["next_action"]
    assert "`send_message`で元の委譲先に`atk agents wait`" in result["next_action"]
    assert result["read_requirements"]


@pytest.mark.parametrize("label", ["lane-01-exec", "lane-123-exec", "exec", "lane-01-exec-review"])
def test_lane_completion_guidance_is_specific_to_lane_executors(label: str) -> None:
    """未達の返却にも検収を案内し、他の役割と待機表明には同じ案内を出さない。"""
    result = result_projection.with_result_next_action(
        {"status": "completed", "agent_message": "続行できない区分: owner_input"}, label
    )
    if label.endswith("-exec"):
        assert result["next_action"] == result_projection._LANE_RECEIPT_ACTION
        assert result["read_requirements"] == [result_projection._LANE_RECEIPT_DOCUMENT]
    else:
        assert "実測と判断の検収" not in result.get("next_action", "")
        if label.endswith("-review"):
            assert "レビュー結果を受領しました" in result["next_action"]

    held = result_projection.with_result_next_action({"status": "completed", "error": {"heldResultFinalized": True}}, label)
    assert "実測と判断の検収" not in held["next_action"]


def test_progress_excerpt_normalizes_newline_and_keeps_tail() -> None:
    assert result_projection.progress_excerpt("a\r\nb\rc\nd") == "a b c d"
    value = result_projection.progress_excerpt("x" * 100)
    assert value == "…" + "x" * 80


def test_activity_projection_decides_stall_by_activity_time() -> None:
    text_silent = result_projection.activity_projection(
        updated_at="2099-01-01T00:00:00+00:00",
        output_updated_at="2000-01-01T00:00:00+00:00",
        started_at="2000-01-01T00:00:00+00:00",
    )
    inactive = result_projection.activity_projection(
        updated_at="2000-01-01T00:00:00+00:00",
        output_updated_at="2099-01-01T00:00:00+00:00",
        started_at="2000-01-01T00:00:00+00:00",
    )
    unreadable = result_projection.activity_projection(
        updated_at=None, output_updated_at=None, started_at="2026-09-15T00:00:00"
    )

    assert {"updated_at", "output_updated_at", "seconds_since_output"}.isdisjoint(text_silent)
    assert text_silent["seconds_since_activity"] == 0
    assert text_silent["seconds_since_activity"] < state.STALL_NOTICE_SECONDS
    assert inactive["seconds_since_activity"] >= state.STALL_NOTICE_SECONDS
    assert not unreadable


@pytest.mark.parametrize(
    ("message", "guided"),
    [
        ("状態: completed\n結果: 実装済み\n続行できない区分: context_handoff\n続行できない理由: 再開情報は/a", True),
        ("  - 続行できない区分: context_handoff\n    続行できない理由: 再開情報は/a", True),
        ("```text\n続行できない区分: context_handoff\n```\n状態: completed", False),
        ("状態: completed\n結果: context_handoffの説明を書いた", False),
    ],
)
def test_context_handoff_result_guides_handoff_instead_of_continuation(message: str, guided: bool) -> None:
    result = result_projection.with_result_next_action({"status": "completed", "agent_message": message}, None)
    assert ("handoff_from" in result.get("next_action", "")) is guided
    failed = result_projection.with_result_next_action({"status": "failed", "agent_message": message}, None)
    assert "handoff_from" not in failed.get("next_action", "")
