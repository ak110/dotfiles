import pytest

from agent_toolkit._common.delegated_session import (
    is_delegated,
    parse_prompt_handoff_path,
    resolve_conversation_session_id,
    resolve_owner_session_id,
)


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("作業", (False, None)),
        ("引き継ぎ記録先:\n/next.md", (True, None)),
        ("引き継ぎ記録先: relative.md\n引き継ぎ記録先: /valid.md", (True, None)),
        ("引き継ぎ記録先： /record.md（新規）", (True, "/record.md")),
        ("引き継ぎ記録先: /record.md(継続)", (True, "/record.md")),
    ],
)
def test_parse_prompt_handoff_path(prompt: str, expected: tuple[bool, str | None]) -> None:
    assert parse_prompt_handoff_path(prompt) == expected


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, True),
        ({"AGENT_TOOLKIT_OWNER_SESSION": "owner"}, True),
        ({}, False),
        ({"AGENT_TOOLKIT_DELEGATED_SESSION": "0"}, False),
    ],
)
def test_is_delegated(environ: dict[str, str], expected: bool) -> None:
    assert is_delegated(environ) is expected


@pytest.mark.parametrize(
    ("environ", "owner", "conversation"),
    [
        ({}, None, None),
        ({"CODEX_THREAD_ID": "codex"}, "codex", "codex"),
        ({"CLAUDE_CODE_SESSION_ID": "claude"}, "claude", "claude"),
        ({"AGENT_TOOLKIT_OWNER_SESSION": "", "CLAUDE_CODE_SESSION_ID": "own"}, "own", "own"),
        ({"AGENT_TOOLKIT_OWNER_SESSION": "owner", "CLAUDE_CODE_SESSION_ID": "delegate"}, "owner", "owner"),
        ({"AGENT_TOOLKIT_OWNER_SESSION": "owner", "CODEX_THREAD_ID": "delegate"}, "owner", "owner"),
        ({"AGENT_TOOLKIT_OWNER_SESSION": "mcp-0123", "CODEX_THREAD_ID": "delegate"}, "mcp-0123", None),
    ],
)
def test_owner_session_is_the_launching_conversation(
    monkeypatch: pytest.MonkeyPatch, environ: dict[str, str], owner: str | None, conversation: str | None
) -> None:
    for name in ("AGENT_TOOLKIT_OWNER_SESSION", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    assert resolve_owner_session_id() == owner
    assert resolve_conversation_session_id() == conversation
