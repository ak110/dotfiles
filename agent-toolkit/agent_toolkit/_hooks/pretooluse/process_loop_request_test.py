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
    ],
)
def test_http_send_to_the_request_path_is_denied(command: str) -> None:
    reason = _denial_reason(_run({"tool_name": "Bash", "tool_input": {"command": command}}))

    assert "/api/process-loop/requests" in reason
    assert "統括の画面から送って" in reason


@pytest.mark.parametrize(
    "command",
    [
        "rg -n '/api/process-loop/requests' agent-toolkit",
        "curl -s http://127.0.0.1:8000/api/process-loop/reports",
    ],
)
def test_search_and_reading_reports_pass(command: str) -> None:
    result = _run({"tool_name": "Bash", "tool_input": {"command": command}})

    assert result.returncode == 0
    decision = json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision")
    assert decision != "deny"
