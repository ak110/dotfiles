from __future__ import annotations

import datetime
import json
import sys
from pathlib import Path

import pytest

from agent_toolkit._atk.run_script import registered_script_path
from agent_toolkit._common import state_paths
from agent_toolkit._testing import session_evidence_support as support

sys.path.insert(0, str(registered_script_path("session-review-prepare").parent))
import session_review_prepare as prepare_script  # noqa: E402  # pylint: disable=wrong-import-position,wrong-import-order,import-error

ROLE_PATH = "/plugin/share/reader-fit-review.subagent.md"
NOW = datetime.datetime(2026, 10, 21, tzinfo=datetime.UTC)


def read_call(route: str, *, result: bool = True) -> list[dict]:
    if route == "McpToolCall":
        return [
            support.codex_item(
                "2026-10-21T00:00:02Z",
                {
                    "type": "item_completed",
                    "item": {
                        "id": "read",
                        "type": "McpToolCall",
                        "server": "filesystem",
                        "tool": "read_file",
                        "arguments": {"path": ROLE_PATH},
                        "result": {"content": [{"type": "text", "text": "# 定義本文"}]},
                    },
                },
            )
        ]
    if route in {"Read", "Bash"}:
        inputs = {"file_path": ROLE_PATH} if route == "Read" else {"command": f"cat -- {ROLE_PATH}"}
        rows = [support.claude_call("2026-10-21T00:00:02Z", "read", route, inputs)]
        if result:
            rows.append(support.claude_result("2026-10-21T00:00:03Z", "read", "# 定義本文\n入力と手順"))
        return rows
    payload = (
        {
            "type": "function_call",
            "name": "exec_command",
            "call_id": "read",
            "arguments": json.dumps({"cmd": f"cat -- {ROLE_PATH}"}),
        }
        if route == "exec_command"
        else {
            "type": "custom_tool_call",
            "name": "functions.exec",
            "call_id": "read",
            "input": f'text(await tools.exec_command({{cmd: "cat -- {ROLE_PATH}"}}));',
        }
    )
    rows = [support.codex_item("2026-10-21T00:00:02Z", payload)]
    if result:
        rows.append(
            support.codex_item(
                "2026-10-21T00:00:03Z",
                {
                    "type": "function_call_output" if route == "exec_command" else "custom_tool_call_output",
                    "call_id": "read",
                    "output": "# 定義本文\n入力と手順",
                },
            )
        )
    return rows


def prepare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entries: list[dict],
    *,
    child_entries: list[dict] | None = None,
    kind: str | None = "definition-body-read",
) -> tuple[dict, list[dict]]:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path / "state")
    transcript = tmp_path / "record.jsonl"
    support.write_jsonl(transcript, entries)
    if child_entries is not None:
        support.write_subagent(transcript.with_suffix("") / "subagents", "agent-reviewer", child_entries)
    work = tmp_path / "prepared"
    work.mkdir()
    assert prepare_script.main(["--transcript", str(transcript), "--work-dir", str(work)], now=NOW) == 0
    output = json.loads(capsys.readouterr().out)
    candidates = [json.loads(line) for line in (work / "bundle/candidates.jsonl").read_text(encoding="utf-8").splitlines()]
    return output, [
        row for row in candidates if row.get("kind") == "candidate" and (kind is None or row.get("candidate_kind") == kind)
    ]


def codex_execution(timestamp: str, command: str, item_id: str, turn_id: str) -> dict:
    return support.codex_item(
        timestamp,
        {
            "type": "item_completed",
            "turn_id": turn_id,
            "item": {
                "type": "CommandExecution",
                "id": item_id,
                "command": ["bash", "-lc", command],
                "result": {"exit_code": 0},
            },
        },
    )


def codex_outer_result(timestamp: str, call_id: str, turn_id: str) -> dict:
    return support.codex_item(
        timestamp, {"type": "custom_tool_call_output", "call_id": call_id, "turn_id": turn_id, "output": "完了"}
    )


def codex_outer_call(
    timestamp: str, call_id: str, code: str, turn_id: str | None = None, *, name: str = "functions.exec"
) -> dict:
    """Codexの外側のexecセル（`custom_tool_call`）を返す。`turn_id`を省いた記録は持たない。"""
    item = {"type": "custom_tool_call", "name": name, "call_id": call_id, "input": code}
    if turn_id is not None:
        item["turn_id"] = turn_id
    return support.codex_item(timestamp, item)


def codex_yielded_result(timestamp: str, call_id: str, turn_id: str) -> dict:
    """セルが実行を保持したまま戻った結果（`session_id`付き）を返す。"""
    return support.codex_item(
        timestamp,
        {
            "type": "custom_tool_call_output",
            "call_id": call_id,
            "turn_id": turn_id,
            "output": '{"session_id": 123, "output": "", "wall_time_seconds": 1.0}',
        },
    )
