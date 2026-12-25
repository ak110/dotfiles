import pytest

from agent_toolkit._common import record_operations

_CLAUDE = [
    {"message": {"content": [{"type": "tool_use", "id": "c", "name": "Bash", "input": {"command": "ls"}}]}},
    {"message": {"content": [{"type": "tool_result", "tool_use_id": "c", "content": "a", "is_error": True}]}},
]
_JSON_CALL = [
    {"payload": {"type": "function_call", "call_id": "c", "name": "Bash", "arguments": '{"command": "ls"}'}},
    {"payload": {"type": "function_call_output", "call_id": "c", "output": "a"}},
]
_FREE_CALL = [
    {"payload": {"type": "custom_tool_call", "call_id": "c", "name": "Bash", "input": "ls"}},
    {"payload": {"type": "custom_tool_call_output", "call_id": "c", "output": "a"}},
]


@pytest.mark.parametrize(
    ("entries", "sent", "failed"),
    [(_CLAUDE, {"command": "ls"}, True), (_JSON_CALL, {"command": "ls"}, None), (_FREE_CALL, "ls", None)],
    ids=["claude", "codex-json", "codex-free"],
)
def test_calls_and_results_have_one_shape_for_every_engine(entries: list[dict], sent: object, failed: object) -> None:
    [call] = [call for entry in entries for call in record_operations.tool_calls(entry)]
    [result] = [result for entry in entries for result in record_operations.tool_results(entry)]
    assert (call.identifier, call.name, call.decoded_input) == ("c", "Bash", sent)
    assert result == ("c", "a", failed)


def test_unreadable_arguments_stay_as_recorded() -> None:
    [call] = record_operations.tool_calls({"payload": {"type": "function_call", "call_id": 1, "arguments": "{"}})
    assert call.decoded_input == "{" and call.identifier is None


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ({"type": "token_count", "info": {"last_token_usage": {"a": 1}}, "rate_limits": "r"}, (True, {"a": 1}, None, "r")),
        ({"type": "token_count", "info": None}, (False, None, None, None)),
        ({"type": "task_started"}, None),
        (None, None),
    ],
)
def test_token_count_keeps_whether_usage_was_recorded(event: object, expected: object) -> None:
    assert record_operations.token_count(event) == expected
