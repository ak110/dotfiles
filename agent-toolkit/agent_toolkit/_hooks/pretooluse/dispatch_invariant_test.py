import json
import pathlib
import re

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[3]


def test_pretooluse_matcher_covers_the_tools_that_deliver_to_the_user() -> None:
    claude_matcher = json.loads((_PLUGIN_ROOT / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0][
        "matcher"
    ]
    codex_matcher = json.loads((_PLUGIN_ROOT / "hooks/hooks.codex.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0][
        "matcher"
    ]
    assert claude_matcher == "*"
    for operation in ("send_to_user", "send_to_user_preflight"):
        assert re.fullmatch(codex_matcher, f"mcp__agents_server__{operation}"), operation


def test_codex_posttooluse_receives_every_tool_result_to_hide_secrets() -> None:
    hooks = json.loads((_PLUGIN_ROOT / "hooks/hooks.codex.json").read_text(encoding="utf-8"))["hooks"]
    assert [group["matcher"] for group in hooks["PostToolUse"]] == ["*"]


def test_codex_does_not_check_question_tools_before_use() -> None:
    hooks = json.loads((_PLUGIN_ROOT / "hooks/hooks.codex.json").read_text(encoding="utf-8"))["hooks"]
    assert not any(re.search(group["matcher"], "request_user_input") for group in hooks["PreToolUse"])
    assert not any(re.search(group["matcher"], "request_user_input_async") for group in hooks["PreToolUse"])
