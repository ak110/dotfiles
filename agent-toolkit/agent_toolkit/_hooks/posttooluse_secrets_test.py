import json

import pytest

from agent_toolkit._atk import secret_values
from agent_toolkit._hooks import output_budget
from agent_toolkit._hooks.notice_text import SECRET_VALUES_REDACTED
from agent_toolkit._testing.hook_output_contract import validate_hook_output
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process

_VALUE = "fx-corp-31"
_MARKER = secret_values.marker("MYCORP_API_KEY")


def _run(tool_name: str, response: object, *, host: dict | None = None) -> dict:
    payload = {
        "session_id": "secret-values",
        "hook_event_name": "PostToolUse",
        "tool_name": tool_name,
        "tool_input": {"command": "env"},
        "tool_response": response,
        **({"turn_id": "turn"} if host is None else host),
    }
    result = _run_hook_in_process("posttooluse", payload, {"MYCORP_API_KEY": _VALUE})
    assert result.returncode == 0 and not result.stderr
    output = json.loads(result.stdout or "{}")
    assert validate_hook_output("PostToolUse", output, host="codex") == []
    return output


@pytest.mark.parametrize("exit_code", [0, 1])
def test_codex_shell_result_is_replaced_and_marked_as_executed(exit_code):
    output = _run("Bash", f"Exit code: {exit_code}\nMYCORP_API_KEY={_VALUE}\n")
    assert output["decision"] == "block"
    assert output["reason"] == f"{SECRET_VALUES_REDACTED}\nExit code: {exit_code}\nMYCORP_API_KEY={_MARKER}\n"


def test_codex_checks_nested_values_at_the_minimum_length(monkeypatch):
    monkeypatch.setenv("MYCORP_EDGE_KEY", "fx-12345")
    output = _run("mcp__docs__search", {"content": [{"text": "fx-12345"}]})
    assert secret_values.marker("MYCORP_EDGE_KEY") in output["reason"]


def test_codex_mcp_result_keeps_its_structure():
    output = _run("mcp__docs__search", {"content": [{"type": "text", "text": f"key {_VALUE}"}], "isError": False})
    body = output["reason"].removeprefix(f"{SECRET_VALUES_REDACTED}\n")
    assert json.loads(body) == {"content": [{"type": "text", "text": f"key {_MARKER}"}], "isError": False}


def test_long_codex_result_is_not_cut_to_the_notice_limit():
    tail = "終" * (output_budget.HOOK_CONTEXT_CHARS * 2)
    assert _run("Bash", f"{_VALUE}\n{tail}")["reason"].endswith(f"{_MARKER}\n{tail}")


@pytest.mark.parametrize("response", ["ordinary output\n", {"content": [{"type": "text", "text": "ordinary"}]}, None])
def test_codex_result_without_a_value_gets_no_decision(response):
    assert "decision" not in _run("Bash", response)


def test_claude_code_result_is_left_to_the_mod():
    assert "decision" not in _run("Bash", {"stdout": _VALUE, "stderr": ""}, host={})
