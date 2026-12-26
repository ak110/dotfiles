import json
import pathlib
import re

from agent_toolkit._hooks.pretooluse import dispatch

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]


def test_pretooluse_matcher_covers_the_tools_only_the_main_conversation_may_use() -> None:
    claude_matcher = json.loads((_PLUGIN_ROOT / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0][
        "matcher"
    ]
    codex_matcher = json.loads((_PLUGIN_ROOT / "hooks/hooks.codex.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0][
        "matcher"
    ]
    assert claude_matcher == "*"
    codex_tools = {name for name in dispatch._MAIN_ONLY_MCP_TOOLS if name.startswith("mcp__agents_server__")}  # noqa: SLF001
    assert "mcp__agents_server__send_to_user" in codex_tools
    assert not {name for name in codex_tools if not re.fullmatch(codex_matcher, name)}


def test_codex_posttooluse_receives_every_tool_result_to_hide_secrets() -> None:
    hooks = json.loads((_PLUGIN_ROOT / "hooks/hooks.codex.json").read_text(encoding="utf-8"))["hooks"]
    assert [group["matcher"] for group in hooks["PostToolUse"]] == ["*"]


def test_codex_does_not_check_question_tools_before_use() -> None:
    hooks = json.loads((_PLUGIN_ROOT / "hooks/hooks.codex.json").read_text(encoding="utf-8"))["hooks"]
    assert not any(re.search(group["matcher"], "request_user_input") for group in hooks["PreToolUse"])
    assert not any(re.search(group["matcher"], "request_user_input_async") for group in hooks["PreToolUse"])
