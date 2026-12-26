import json

import pytest

from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_TRUNCATED = "Warning: truncated output (original token count: 9000)\n先頭\n…\n末尾\n"
_RECOVERY_CONTRACT_POINTS = (
    "状態を変えるコマンドは再実行せず",
    "欠けた範囲だけを取り直して",
    "`agent-toolkit:host-codex/SKILL.md`「出力の上限と省略時の取り直し」",
)


@pytest.mark.parametrize(
    ("codex", "response", "notified"),
    [(True, _TRUNCATED, True), (True, "全文の出力\n", False), (False, {"stdout": _TRUNCATED, "stderr": ""}, False)],
)
@pytest.mark.parametrize(
    ("tool_name", "field"), [("Bash", "command"), ("exec_command", "cmd"), ("functions.exec_command", "cmd")]
)
def test_truncated_codex_output_gets_recovery_notice(
    tmp_path, codex: bool, response: object, notified: bool, tool_name: str, field: str
) -> None:
    payload = {
        "session_id": "codex-truncation",
        "cwd": str(tmp_path),
        "hook_event_name": "PostToolUse",
        "tool_use_id": "call-1",
        "tool_name": tool_name,
        "tool_input": {field: "cat large.log"},
        "tool_response": response,
        **({"turn_id": "turn"} if codex else {}),
    }
    result = _run_hook_in_process("posttooluse", payload)
    assert result.returncode == 0
    context = json.loads(result.stdout).get("hookSpecificOutput", {}).get("additionalContext", "") if result.stdout else ""
    assert ("観測した元の出力量は9000トークン。" in context) is notified
    for point in _RECOVERY_CONTRACT_POINTS:
        assert (point in context) is notified, point
