"""`_hook_agent_id`モジュールのテスト。"""

import pytest

from agent_toolkit._hooks import agent_id as _hook_agent_id


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"agent_id": "abc123"}, "abc123"),
        ({"session_id": "s1"}, "main"),
        ({"transcript_path": "/path/to/agent-abc123.jsonl"}, "main"),
        ({"agent_id": ""}, "main"),
        ({"agent_id": 123}, "main"),
        (None, "main"),
        ("payload", "main"),
    ],
)
def test_resolve_hook_agent_id(payload: object, expected: str) -> None:
    assert _hook_agent_id.resolve_hook_agent_id(payload) == expected


@pytest.mark.parametrize(
    ("payload", "environment", "expected"),
    [
        ({"session_id": "s1"}, {}, True),
        ({"agent_id": "abc123"}, {}, False),
        ({"session_id": "s1"}, {"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, False),
        ({"session_id": "s1"}, {"AGENT_TOOLKIT_OWNER_SESSION": "owner-1"}, False),
    ],
)
def test_is_main_agent_context(payload: dict, environment: dict, expected: bool) -> None:
    assert _hook_agent_id.is_main_agent_context(payload, environment) is expected
