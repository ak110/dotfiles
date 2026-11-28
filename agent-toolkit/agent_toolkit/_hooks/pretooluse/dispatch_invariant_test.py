"""両ホストのhook登録とagents_serverツール名の整合を検証する。"""

import json
import pathlib
import re

from agent_toolkit._hooks.pretooluse import agent_checks

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]


def test_pretooluse_matcher_covers_agents_server_tool_names() -> None:
    claude_matcher = json.loads((_PLUGIN_ROOT / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0][
        "matcher"
    ]
    codex_matcher = json.loads((_PLUGIN_ROOT / "hooks/hooks.codex.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0][
        "matcher"
    ]
    assert claude_matcher == "*"
    for tool_name in agent_checks.AGENTS_SERVER_HOOK_TOOL_NAMES:
        if tool_name.startswith("mcp__agents_server__"):
            assert codex_matcher == "*" or re.fullmatch(codex_matcher, tool_name), tool_name


def test_codex_pretooluse_matcher_covers_verification_mcp_tool() -> None:
    """Codexのpyfltrのチェック実行MCPツールの呼び出しへ、検証実行の取得を求めるPreToolUseが届く。"""
    codex_matcher = json.loads((_PLUGIN_ROOT / "hooks/hooks.codex.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0][
        "matcher"
    ]
    assert re.fullmatch(codex_matcher, "mcp__pyfltr__run")
    assert not re.fullmatch(codex_matcher, "mcp__pyfltr__show_run")


def test_codex_posttooluse_matcher_covers_send_to_user() -> None:
    hooks = json.loads((_PLUGIN_ROOT / "hooks/hooks.codex.json").read_text(encoding="utf-8"))["hooks"]
    assert any(re.fullmatch(group["matcher"], "mcp__agents_server__send_to_user") for group in hooks["PostToolUse"])


def test_codex_question_matcher_covers_only_sync_pretooluse() -> None:
    hooks = json.loads((_PLUGIN_ROOT / "hooks/hooks.codex.json").read_text(encoding="utf-8"))["hooks"]
    assert any(re.search(group["matcher"], "request_user_input") for group in hooks["PreToolUse"])
    assert not any(re.search(group["matcher"], "request_user_input_async") for group in hooks["PreToolUse"])
    assert not any(re.search(group["matcher"], "request_user_input") for group in hooks["PostToolUse"])
