import json

import pytest

from agent_toolkit._atk import secret_values
from agent_toolkit._common.message_format import SECRET_MARKER_PREFIX
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process, denial_reason

_MARKER = secret_values.marker("MYCORP_API_KEY")
_PATCH = "*** Begin Patch\n*** Add File: memo.txt\n+key=%s\n*** End Patch"


def _run(tmp_path, tool_name: str, tool_input: dict, **host: str):
    path = str(tmp_path / "memo.txt")
    named = {key: path if value == "PATH" else value for key, value in tool_input.items()}
    payload = {"cwd": str(tmp_path), "session_id": "redacted-writes", "tool_name": tool_name, "tool_input": named, **host}
    result = _run_hook_in_process("pretooluse", payload, {"MYCORP_API_KEY": "fx-corp-31"})
    assert result.returncode == 0 and not result.stderr
    return result


@pytest.mark.parametrize(
    "tool_name, tool_input, host",
    [
        ("Write", {"file_path": "PATH", "content": f"key={_MARKER}"}, {}),
        ("Edit", {"file_path": "PATH", "old_string": "a", "new_string": f"key={_MARKER}"}, {}),
        ("NotebookEdit", {"notebook_path": "PATH", "new_source": f"key='{_MARKER}'"}, {}),
        ("apply_patch", {"command": _PATCH % _MARKER}, {"turn_id": "turn"}),
        ("Bash", {"command": f"printf '%s' 'key={_MARKER}' > memo.txt"}, {}),
        ("Bash", {"command": f"echo 'key={_MARKER}' | tee memo.txt"}, {}),
        ("Bash", {"command": f"sed -i 's/a/{_MARKER}/' memo.txt"}, {}),
        ("PowerShell", {"command": f"Set-Content memo.txt 'key={_MARKER}'"}, {}),
        ("PowerShell", {"command": f"Write-Output 'key={_MARKER}' >> memo.txt 2>&1"}, {}),
        ("PowerShell", {"command": f"Write-Error 'key={_MARKER}' 2> memo.txt"}, {}),
        ("Write", {"file_path": "PATH", "content": secret_values.marker("OpenAIのAPIキー")}, {}),
    ],
)
def test_writing_a_marker_back_is_stopped_before_the_file_changes(tmp_path, tool_name, tool_input, host):
    reason = denial_reason(_run(tmp_path, tool_name, tool_input, **host))
    assert SECRET_MARKER_PREFIX in reason and "値の元の場所" in reason


@pytest.mark.parametrize(
    "tool_name, tool_input",
    [
        ("Bash", {"command": f"rg -F '{_MARKER}' ."}),
        *(
            ("PowerShell", {"command": f"Select-String -SimpleMatch '{_MARKER}' memo.txt{end}"})
            for end in ("", " 2>$null", " 2>&1", " *> $null", " 2>> $null")
        ),
        ("Write", {"file_path": "PATH", "content": "印は`[伏せた秘匿値: <名前>]`と書く"}),
        ("Write", {"file_path": "PATH", "content": secret_values.marker("登録のない名前")}),
        ("Edit", {"file_path": "PATH", "old_string": f"key={_MARKER}", "new_string": "key=value"}),
    ],
)
def test_searching_and_describing_a_marker_pass(tmp_path, tool_name, tool_input):
    result = _run(tmp_path, tool_name, tool_input)
    assert json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision") != "deny"
