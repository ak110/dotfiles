import json
import pathlib

from agent_toolkit._hooks.notice_text import SUBAGENT_MONITOR_LAUNCHED
from agent_toolkit._testing.posttooluse_support import _run

_MONITOR_INPUT = {
    "command": 'until grep -qE "[0-9]+ (passed|failed)" /tmp/out.txt; do sleep 10; done',
    "timeout_ms": 900000,
}


def _payload(session_id: str, tool_name: str, tool_use_id: str, *, agent_id: str | None) -> dict:
    payload: dict = {
        "session_id": session_id,
        "hook_event_name": "PostToolUse",
        "tool_name": tool_name,
        "tool_use_id": tool_use_id,
        "tool_input": _MONITOR_INPUT if tool_name == "Monitor" else {"command": "ls"},
        "tool_response": {"taskId": "monitor-task-1"},
    }
    if agent_id is not None:
        payload["agent_id"] = agent_id
    return payload


def _context(stdout: str) -> str:
    if not stdout.strip():
        return ""
    return json.loads(stdout).get("hookSpecificOutput", {}).get("additionalContext", "")


# test-copy-contract: 契約は案内を届ける相手（委譲先のMonitorだけ、委譲先ごとに1回）で、本文は定型文の定義から引いて照合する
def test_subagent_monitor_receives_stop_guidance(tmp_path: pathlib.Path) -> None:
    result = _run(_payload("monitor-sub", "Monitor", "toolu_1", agent_id="agent-1"), state_dir=tmp_path)
    assert result.returncode == 0, result.stderr
    context = _context(result.stdout)
    assert SUBAGENT_MONITOR_LAUNCHED.body in context
    assert "`TaskStop`で止めるか完了を回収してください" in context


# test-copy-contract: 契約は案内を届ける相手（委譲先のMonitorだけ、委譲先ごとに1回）で、本文は定型文の定義から引いて照合する
def test_guidance_is_once_per_subagent(tmp_path: pathlib.Path) -> None:
    first = _run(_payload("monitor-twice", "Monitor", "toolu_1", agent_id="agent-1"), state_dir=tmp_path)
    repeated = _run(_payload("monitor-twice", "Monitor", "toolu_2", agent_id="agent-1"), state_dir=tmp_path)
    other = _run(_payload("monitor-twice", "Monitor", "toolu_3", agent_id="agent-2"), state_dir=tmp_path)
    assert SUBAGENT_MONITOR_LAUNCHED.body in _context(first.stdout)
    assert SUBAGENT_MONITOR_LAUNCHED.body not in _context(repeated.stdout)
    assert SUBAGENT_MONITOR_LAUNCHED.body in _context(other.stdout)


# test-copy-contract: 契約は案内を届ける相手（委譲先のMonitorだけ、委譲先ごとに1回）で、本文は定型文の定義から引いて照合する
def test_main_monitor_is_not_guided(tmp_path: pathlib.Path) -> None:
    result = _run(_payload("monitor-main", "Monitor", "toolu_1", agent_id=None), state_dir=tmp_path)
    assert result.returncode == 0, result.stderr
    assert SUBAGENT_MONITOR_LAUNCHED.body not in _context(result.stdout)


# test-copy-contract: 契約は案内を届ける相手（委譲先のMonitorだけ、委譲先ごとに1回）で、本文は定型文の定義から引いて照合する
def test_subagent_other_tool_is_not_guided(tmp_path: pathlib.Path) -> None:
    result = _run(_payload("monitor-other", "Bash", "toolu_1", agent_id="agent-1"), state_dir=tmp_path)
    assert result.returncode == 0, result.stderr
    assert SUBAGENT_MONITOR_LAUNCHED.body not in _context(result.stdout)
