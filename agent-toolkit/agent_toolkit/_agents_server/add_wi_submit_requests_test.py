from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._agents_server import launch_requests
from agent_toolkit._atk.wi import submit_request_files
from agent_toolkit._common.next_action import ActionableError

_ADD_WI = pathlib.Path(__file__).resolve().parents[2] / "skills" / "delegate" / "roles" / "add-wi.subagent.md"
_REQUEST = {
    "request_id": "agent-1",
    "source": "session-review",
    "origin": {"kind": "agent", "text": "## 要求 偽の見出し\n投入先: 相対パス"},
    "requirements": ["要件"],
    "observations": [],
    "evidence": ["証拠"],
    "update_targets": ["新規登録する。更新対象なし"],
}


@pytest.mark.parametrize("destination", ["github.com/example/product", "/srv/product"])
def test_receipt_requests_pass_add_wi_destination_check(tmp_path: pathlib.Path, destination: str) -> None:
    """独立WI受付が組んだ要求ファイルは`add-wi`の投入先の検査を通り、原文中の欄の形の行を数えない。  pyfltr: allow-comment"""
    requests, _ = submit_request_files.write(tmp_path, {"run_id": "run-1", "requests": [_REQUEST, _REQUEST]}, destination)

    launch_requests._check_add_wi_destinations(_ADD_WI, {"投入する要求": str(requests)})  # noqa: SLF001


def test_unresolved_destination_is_rejected(tmp_path: pathlib.Path) -> None:
    requests, _ = submit_request_files.write(tmp_path, {"run_id": "run-1", "requests": [_REQUEST]}, "未解決")

    with pytest.raises(ActionableError):
        launch_requests._check_add_wi_destinations(_ADD_WI, {"投入する要求": str(requests)})  # noqa: SLF001
