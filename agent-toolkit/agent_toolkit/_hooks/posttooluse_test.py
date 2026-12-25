import json

import pytest

from agent_toolkit._agents_server import (
    result_projection,
)
from agent_toolkit._common.session_state import update_state
from agent_toolkit._hooks.review_receipt import forget_reads
from agent_toolkit._testing.posttooluse_support import _load_posttooluse_module

_POSTTOOLUSE_MODULE = _load_posttooluse_module()


@pytest.mark.parametrize(
    ("event", "response"),
    [
        ("PostToolUseFailure", {}),
        ("PostToolUse", {"exit_code": 1}),
        (
            "PostToolUse",
            [
                {"type": "input_text", "text": "Script failed\nWall time 0.9 seconds\nOutput:\n"},
                {"type": "input_text", "text": "Script error:\nテスト用の失敗"},
            ],
        ),
    ],
)
def test_stalled_operations_are_reported_before_success_or_user_input(capsys, event, response):
    def observe(target):
        payload = {
            "hook_event_name": event,
            "session_id": "stalled-tool-session",
            "tool_name": "functions.exec",
            "tool_input": {"input": target},
            "tool_response": response,
        }
        assert _POSTTOOLUSE_MODULE.main(json.dumps(payload)) == 0
        return capsys.readouterr().out

    assert "実行失敗」が続いた" not in observe("first")
    shown = observe("second")
    assert "実行失敗」が続いた" in shown
    assert "個別の入力" in shown and "共通の依存先" in shown
    assert "実行失敗」が続いた" not in observe("second")


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("via", ["terminal", "jsonl"])
def test_receipt_shortens_only_guidance_already_read_and_received_by_recipient(tmp_path, via) -> None:
    recipient = "6e52e871-44ac-4011-a502-97e16b3a7b0b"
    item = {"status": "completed", "agent_message": "指摘1件", "next_action": "個別のエラーを確かめてください。"}
    first = result_projection.with_result_next_action(item, "example-review")
    unread_recipient = "3f74bbd3-197f-4df8-85d1-a4b9c258d840"
    assert result_projection.concise_review_receipt(first, unread_recipient) == first
    update_state(
        recipient,
        lambda state: {
            **state,
            "exec_review_receipt_sources": {"main": {"read": {"SKILL.md": True, "reviewee-standards": True}}},
        },
    )
    assert result_projection.concise_review_receipt(first, recipient) == first
    assert result_projection.concise_review_receipt(first, recipient) == first
    action = result_projection.REVIEW_RESULT_NEXT_ACTION
    response = (
        "終了行: session_id=review status=completed "
        f"next_action={action} read_requirements={json.dumps(first['read_requirements'], ensure_ascii=False)}"
        if via == "terminal"
        else json.dumps(first, ensure_ascii=False)
    )
    payload = {
        "session_id": recipient,
        "hook_event_name": "PostToolUse",
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": "atk agents wait"},
        "tool_response": response,
    }
    failure = {**payload, "hook_event_name": "PostToolUseFailure"}
    assert _POSTTOOLUSE_MODULE.main(json.dumps(failure)) == 0
    assert result_projection.concise_review_receipt(first, recipient) == first
    assert _POSTTOOLUSE_MODULE.main(json.dumps(payload)) == 0
    short = result_projection.concise_review_receipt(first, recipient)
    assert short["agent_message"] == item["agent_message"]
    assert "reviewee-standards" not in short["next_action"]
    assert item["next_action"] in short["next_action"]
    assert short["read_requirements"] == first["read_requirements"]
    assert result_projection.concise_review_receipt(first, None) == first
    changed = result_projection.with_result_next_action(item, "reader-fit-review")
    assert result_projection.concise_review_receipt(changed, recipient) == changed
    forget_reads(recipient, "main", retain_requirements=True)
    assert result_projection.concise_review_receipt(first, recipient) == first
