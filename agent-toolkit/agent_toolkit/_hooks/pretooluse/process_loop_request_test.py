"""統括の画面の受付へのエージェントのHTTP送信を遮断し、パスの検索は通すことを確かめる。  pyfltr: allow-comment"""

import json

import pytest

from agent_toolkit._testing.pretooluse_support import _run
from agent_toolkit._testing.shell_checks_support import _denial_reason


@pytest.mark.parametrize(
    "command",
    [
        "curl -X POST -H 'Sec-Fetch-Site: same-origin' http://127.0.0.1:8000/api/process-loop/requests -d '{}'",
        "python3 -c \"import urllib.request; urllib.request.urlopen('http://localhost/api/process-loop/requests', b'{}')\"",
        "wget --post-data='{}' http://localhost/api/process-loop/requests",
        "python3 - <<'EOF'\nimport requests\nrequests.post('http://localhost/api/process-loop/requests', json={})\nEOF",
        "echo '{}' > ~/.local/state/agent-toolkit/process-loop/inbox/u-1.json",
        'cp /tmp/r.json "$XDG_STATE_HOME/agent-toolkit/process-loop/inbox/"',
        "python3 -c \"open('/home/u/.local/state/agent-toolkit/process-loop/inbox/u-1.json','w').write('{}')\"",
    ],
)
def test_http_send_to_the_request_path_is_denied(command: str) -> None:
    reason = _denial_reason(_run({"tool_name": "Bash", "tool_input": {"command": command}}))

    assert "/api/process-loop/requests" in reason
    assert "統括の画面から送って" in reason


def test_edit_tool_write_to_the_inbox_is_denied() -> None:
    path = "/home/u/.local/state/agent-toolkit/process-loop/inbox/u-1.json"
    reason = _denial_reason(_run({"tool_name": "Write", "tool_input": {"file_path": path, "content": "{}"}}))

    assert "process-loop/inbox/" in reason


@pytest.mark.parametrize(
    "command",
    [
        "rg -n '/api/process-loop/requests' agent-toolkit",
        "curl -s http://127.0.0.1:8000/api/process-loop/reports",
        "ls -la ~/.local/state/agent-toolkit/process-loop/inbox/",
        "cat ~/.local/state/agent-toolkit/process-loop/inbox/u-1.json",
    ],
)
def test_search_and_reading_reports_pass(command: str) -> None:
    result = _run({"tool_name": "Bash", "tool_input": {"command": command}})

    assert result.returncode == 0
    decision = json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision")
    assert decision != "deny"
