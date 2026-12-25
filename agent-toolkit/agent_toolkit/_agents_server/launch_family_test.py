"""起動した担当が会話の家族に入ることを、実際の起動経路が作るDBと返答で確かめる。
担当のIDと会話の対応の形が変わると、費用と振り返りから子が静かに抜けるため、DBの行を試験で作らない。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import agent_operations
from agent_toolkit._common import agents_db, session_family
from agent_toolkit._testing.delegation_flow_support import _REQUEST
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place, conversation, ended
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _write(directory: pathlib.Path, session_id: str, calls: list[tuple[str, dict[str, Any], dict[str, Any]]]) -> pathlib.Path:
    timestamp = "2026-10-06T00:00:00Z"
    entries: list[dict[str, Any]] = [{"type": "user", "timestamp": timestamp, "message": {"content": "依頼"}}]
    for index, (name, arguments, result) in enumerate(calls):
        block = {"type": "tool_use", "id": f"call-{index}", "name": name, "input": arguments}
        entries.append({"type": "assistant", "timestamp": timestamp, "message": {"content": [block]}})
        entries.append({"type": "user", "timestamp": timestamp, **result})
        entries[-1]["message"] = {"content": [{"type": "tool_result", "tool_use_id": f"call-{index}", **result["message"]}]}
    path = directory / f"{session_id}.jsonl"
    path.write_text("".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries), encoding="utf-8")
    return path


def _family(records: pathlib.Path, parent: pathlib.Path) -> tuple[set[str], list[str]]:
    loaded = session_family._load_records_checked(str(parent)).records
    assert loaded is not None

    def resolve(session_id: str) -> tuple[pathlib.Path, Any] | None:
        path = records / f"{session_id}.jsonl"
        return (path, "claude") if path.is_file() else None

    family, unresolved = session_family._collect_records(str(parent), loaded, session_resolver=resolve)
    return {item.path.stem for item in family}, [item.kind for item in unresolved]


@pytest.mark.cpu_limit(3.0, reason="MCPとCLIの実際の起動の処理を1回ずつ通す")
@pytest.mark.asyncio
async def test_family_includes_agents_started_by_mcp_and_cli(
    caller: pathlib.Path,
    place: Place,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    place.release.set()
    records = tmp_path / "records"
    records.mkdir()
    async with conversation(tmp_path, monkeypatch):
        by_mcp = await agent_operations.start(str(caller), prompt=_REQUEST, mode="explore", model_type=HAIKU)
        await ended(by_mcp["session_id"])
    capsys.readouterr()
    arguments = {"cwd": str(caller), "prompt": _REQUEST, "mode": "explore", "model_type": HAIKU}
    code = await asyncio.to_thread(_run, ["agents", "start", "--arguments", json.dumps(arguments, ensure_ascii=False)])
    printed = capsys.readouterr().out
    assert code == 0, printed
    by_cli = json.loads(printed)
    await ended(by_cli["session_id"])
    with agents_db.connect() as connection:
        children = [agents_db.conversations(connection, row["session_id"])[0] for row in (by_mcp, by_cli)]
    for child in children:
        _write(records, child, [])
    parent = _write(
        records,
        "root-session",
        [
            ("mcp__plugin_agent-toolkit_agents_server__start", {}, {"toolUseResult": dict(by_mcp), "message": {"content": ""}}),
            ("Bash", {"command": "atk agents start --arguments-file /a.json"}, {"message": {"content": printed}}),
        ],
    )
    assert _family(records, parent) == ({"root-session", *children}, [])

    agents_db.database_path().unlink()
    assert _family(records, parent) == ({"root-session"}, ["unresolved-record", "unresolved-record"])


def _run(arguments: list[str]) -> Any:
    try:
        return atk.main(arguments)
    except SystemExit as ended_with:
        return ended_with.code
