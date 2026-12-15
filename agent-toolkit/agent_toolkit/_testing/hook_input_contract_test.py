from __future__ import annotations

import pytest

from agent_toolkit._hooks import antigravity, host
from agent_toolkit._testing.hook_input_contract import (
    ANTIGRAVITY_RAW_INPUT_SCHEMAS,
    HOOK_INPUT_SCHEMAS,
    build_hook_input,
    validate_hook_input,
)


@pytest.mark.parametrize("event_name", sorted(HOOK_INPUT_SCHEMAS))
def test_build_hook_input_satisfies_claude_code_contract(event_name: str) -> None:
    payload = build_hook_input(event_name, host="claude-code")
    assert validate_hook_input(event_name, payload, host="claude-code") == []
    assert not host.is_codex_payload(payload)
    assert not host.is_antigravity_payload(payload)


@pytest.mark.parametrize("event_name", ["SessionStart", "PreToolUse", "PostToolUse", "Stop", "UserPromptSubmit", "Interrupt"])
def test_build_hook_input_satisfies_codex_contract(event_name: str) -> None:
    payload = build_hook_input(event_name, host="codex")
    assert validate_hook_input(event_name, payload, host="codex") == []
    if event_name != "SessionStart":
        assert host.is_codex_payload(payload)


@pytest.mark.parametrize("event_name", sorted(ANTIGRAVITY_RAW_INPUT_SCHEMAS))
def test_build_hook_input_satisfies_antigravity_raw_and_normalized_contract(event_name: str) -> None:
    raw = build_hook_input(event_name, host="antigravity")
    assert validate_hook_input(event_name, raw, host="antigravity") == []
    if event_name in HOOK_INPUT_SCHEMAS:
        normalized = antigravity.normalize_payload(raw, event_name)
        assert validate_hook_input(event_name, normalized, host="antigravity-normalized") == []
        assert host.is_antigravity_payload(normalized)


@pytest.mark.parametrize(
    ("event_name", "host_name", "bad_payload"),
    [
        ("PreToolUse", "claude-code", {"hook_event_name": "PreToolUse", "tool_name": "Bash"}),
        ("PreToolUse", "claude-code", {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {}}),
        ("PreToolUse", "claude-code", {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": "not-dict"}),
        ("SessionStart", "claude-code", {"hook_event_name": "SessionStart", "source": "invalid"}),
        ("UserPromptSubmit", "claude-code", {"hook_event_name": "UserPromptSubmit"}),
        ("Stop", "claude-code", {"hook_event_name": "Stop", "stop_hook_active": "yes"}),
        ("PreToolUse", "codex", {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {}}),
        ("UserPromptSubmit", "codex", {"hook_event_name": "UserPromptSubmit", "prompt": "hi"}),
        ("PreToolUse", "antigravity", {"conversationId": "conv-1"}),
        ("SessionStart", "antigravity", {"workspacePaths": ["/repo"]}),
        ("PreToolUse", "antigravity-normalized", {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {}}),
    ],
)
def test_validate_hook_input_rejects_contract_violations(
    event_name: str, host_name: str, bad_payload: dict[str, object]
) -> None:
    errors = validate_hook_input(event_name, bad_payload, host=host_name)
    assert errors


def test_validate_hook_input_rejects_unknown_event_and_host() -> None:
    assert validate_hook_input("NoSuchEvent", {"hook_event_name": "NoSuchEvent"})
    assert validate_hook_input("Stop", {"hook_event_name": "Stop"}, host="unknown-host")
    with pytest.raises(ValueError, match="hook入力契約違反"):
        build_hook_input("PreToolUse", tool_input="bad")
