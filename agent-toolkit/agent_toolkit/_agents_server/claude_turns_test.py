from __future__ import annotations

import dataclasses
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


_UNCHECKED = (
    "Auto mode could not check some actions Claude tried, so they did not run: Bash. "
    "To run them, try again or use another permission mode. [auto_mode_unchecked]"
)


def _unchecked_message(body: str | None, **changes: object) -> ResultMessage:
    message = dataclasses.replace(
        _message(result=body, stop_reason="end_turn", terminal_reason="completed"), is_error=True, errors=[_UNCHECKED]
    )
    return dataclasses.replace(message, **changes)


def test_unchecked_actions_do_not_fail_a_delivered_result(tmp_path: pathlib.Path) -> None:
    """返却を出し終えた担当の結果を届け、実行されなかった呼び出しがあることも読める。  pyfltr: allow-comment"""
    body = "状態: completed\n結果: 完了した"
    values = ClaudeTurns._result_values(_session(), _unchecked_message(body))  # noqa: SLF001
    assert (values["status"], values["agent_message"]) == ("completed", body)
    result = {"session_id": "conv-1", "engine": "claude", **values}
    waited = wait_output.with_result_next_action(dict(result), tmp_path)
    assert waited["error"]["type"] == result_projection.CLAUDE_UNCHECKED_ERROR
    assert "did not run: Bash" in waited["error"]["message"]
    assert result_projection.CLAUDE_UNCHECKED_NEXT_ACTION in waited["next_action"]


@pytest.mark.parametrize(
    "message",
    [
        _unchecked_message(None),
        _unchecked_message(" \n"),
        _unchecked_message(_UNCHECKED, errors=None),
        _unchecked_message("本文", errors=[_UNCHECKED, "別のエラー"]),
        _unchecked_message("本文", errors=["別のエラー"]),
        _unchecked_message("API Error: 500", api_error_status=500),
        _unchecked_message("API Error: 接続の失敗", terminal_reason="api_error"),
        _unchecked_message("本文", stop_reason="refusal"),
    ],
    ids=["no-result", "blank-result", "notice-only", "mixed", "other", "api-status", "api-error", "refusal"],
)
def test_other_failures_with_unchecked_actions_stay_failed(message: ResultMessage) -> None:
    session = _session()
    # 途中の発話が残っていても、返却を出したとは扱わない。  # pyfltr: allow-comment
    session.agent_message = "途中の発話"
    assert ClaudeTurns._result_values(session, message)["status"] == "failed"  # noqa: SLF001


def test_interruption_takes_precedence_over_unchecked_actions() -> None:
    message = _unchecked_message("本文", terminal_reason="aborted_tools")
    assert ClaudeTurns._result_values(_session(), message)["status"] == "interrupted"  # noqa: SLF001
