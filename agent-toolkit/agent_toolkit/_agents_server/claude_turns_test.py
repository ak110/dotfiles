from __future__ import annotations

import pathlib

import pytest
from claude_agent_sdk import ResultMessage

from agent_toolkit._agents_server import result_projection, wait_output
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._agents_server.claude_turns import ClaudeTurns


def _message(*, result: str | None, stop_reason: str | None, terminal_reason: str | None = None) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="claude-1",
        stop_reason=stop_reason,
        result=result,
        terminal_reason=terminal_reason,
    )


def _session() -> shared_state.SessionState:
    return shared_state.SessionState(session_id="conv-1", cwd=".", engine="claude")


@pytest.mark.parametrize("body", ["お手伝いできません。", None])
def test_refusal_is_failed_with_refusal_error(body: str | None) -> None:
    values = ClaudeTurns._result_values(_session(), _message(result=body, stop_reason="refusal"))  # noqa: SLF001
    assert values["status"] == "failed"
    assert isinstance(values["error"], dict)
    assert values["error"]["type"] == result_projection.CLAUDE_REFUSAL_ERROR
    assert values["error"]["stopReason"] == "refusal"
    assert "message" in values["error"]
    if body is not None:
        assert values["agent_message"] == body


def test_interruption_takes_precedence_over_refusal() -> None:
    values = ClaudeTurns._result_values(  # noqa: SLF001
        _session(), _message(result="途中", stop_reason="refusal", terminal_reason="aborted_streaming")
    )
    assert values["status"] == "interrupted"
    assert values["error"] is None


@pytest.mark.parametrize(
    ("body", "stop_reason", "expected_status"),
    [
        ("完了しました", "end_turn", "completed"),
        ("完了しました", None, "completed"),
        (None, "end_turn", "failed"),
    ],
)
def test_other_stop_reasons_keep_existing_status(body: str | None, stop_reason: str | None, expected_status: str) -> None:
    values = ClaudeTurns._result_values(_session(), _message(result=body, stop_reason=stop_reason))  # noqa: SLF001
    assert values["status"] == expected_status
    if values["error"] is not None:
        assert isinstance(values["error"], dict)
        assert values["error"].get("type") != result_projection.CLAUDE_REFUSAL_ERROR


def test_refusal_result_guides_delegator_not_to_resend(tmp_path: pathlib.Path) -> None:
    values = ClaudeTurns._result_values(_session(), _message(result="できません", stop_reason="refusal"))  # noqa: SLF001
    result = {"session_id": "conv-1", "engine": "claude", **values}
    projected = result_projection.public_result(result)
    assert projected["next_action"] == result_projection.CLAUDE_REFUSAL_NEXT_ACTION
    waited = wait_output.with_result_next_action(dict(result), tmp_path)
    assert waited["next_action"] == result_projection.CLAUDE_REFUSAL_NEXT_ACTION
