from __future__ import annotations

from typing import Any

import pytest

from agent_toolkit._agents_server import result_projection, wait_output
from agent_toolkit._common import agents_db
from agent_toolkit._testing.runner_support import add_child, add_failed_start

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_PARENT = "a2-parent"


def _received(result: dict[str, Any]) -> dict[str, Any]:
    guided = wait_output.with_result_next_action(
        {"session_id": _PARENT, "status": "completed", "agent_message": "結果"} | result
    )
    assert result_projection.public_result(guided).get("next_action") == guided.get("next_action"), "出力の直前に案内が変わる"
    return guided


def test_only_children_left_in_the_database_are_handed_to_the_upstream() -> None:
    add_child(_PARENT, None, status="completed", label="親", received=True)
    add_child("a2-received", _PARENT, status="completed", label="受領済み", received=True)
    add_child("a2-discarded", _PARENT, status="completed", label="破棄済み")
    with agents_db.connect() as connection:
        agents_db.update(connection, "a2-discarded", state="closed")
    tracked = {"error": {"unobservedSessions": ["a2-received"]}}
    assert _received(tracked) == {"session_id": _PARENT, "status": "completed", "agent_message": "結果"}

    add_child("a2-failed", _PARENT, status="failed", label="失敗")
    add_child("a2-running", _PARENT, status="running", label="動作中")
    add_child("a2-other", "a2-other-parent", status="failed", label="他の親")
    guided = _received(tracked)
    assert (
        "失敗（a2-failed、failed）、動作中（a2-running、running）。`atk agents send-message`で元の委譲先に"
        in guided["next_action"]
    )
    assert "--predecessor-session-id a2-parent" in guided["next_action"]
    assert not {"a2-received", "a2-other"} & set(guided["next_action"].replace("（", "、").split("、"))
    assert "error" not in guided


def test_a_failed_start_is_handed_to_the_upstream_until_its_notice_is_read() -> None:
    add_failed_start("a2-refused", _PARENT, label="始まらなかった担当")
    assert "始まらなかった担当（a2-refused、failed）" in _received({})["next_action"]
    with agents_db.connect() as connection:
        agents_db.consume(connection, [row["id"] for row in agents_db.pending_reports(connection, ["a2-refused"])])
    assert "a2-refused" not in _received({}).get("next_action", "")


def test_children_of_a_replaced_conversation_are_left_to_the_successor() -> None:
    add_child("a2-running", _PARENT, status="running", label="動作中")
    guided = _received({"agent_message": "続行できない区分: context_handoff\n続行できない理由: 容量"})
    assert "a2-running" not in guided["next_action"]


def test_an_error_keeps_what_the_database_does_not_hold() -> None:
    error = {"message": "失敗", "unobservedSessions": ["a2-received", "codex-thread"]}
    assert _received({"error": error})["error"] == {"message": "失敗", "unobservedSessions": ["codex-thread"]}


def test_a_failed_completion_delivery_names_the_children_without_another_operation() -> None:
    add_child("a2-failed", _PARENT, status="failed", label="失敗")
    error = {"type": "claude_child_completion_delivery", "nextAction": "再開を確かめる", "unobservedSessions": ["a2-failed"]}
    guided = _received({"status": "failed", "error": error})
    assert guided["next_action"] == "再開を確かめる\nこの委譲先が起動した担当が残っている: 失敗（a2-failed、failed）"
    assert "unobservedSessions" not in guided["error"]


def test_a_refused_turn_still_names_the_children() -> None:
    add_child("a2-failed", _PARENT, status="failed", label="失敗")
    guided = _received({"status": "failed", "error": {"type": "claude_refusal", "message": "拒否"}})
    assert "失敗（a2-failed、failed）" in guided["next_action"]
