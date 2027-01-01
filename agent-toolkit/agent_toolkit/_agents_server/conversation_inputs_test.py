from __future__ import annotations

import contextlib
import json
import pathlib
import sqlite3
import uuid

import pytest

from agent_toolkit._agents_server import conversation_inputs
from agent_toolkit._common import message_format, opencode_records, session_record_paths

_ASKED = f"依頼\n{message_format.request_marker(12)}"


def _lines(engine: str, text: str) -> list[object]:
    if engine == "claude":
        return [
            {"type": "user", "message": {"content": "案内"}},
            {"type": "user", "message": {"content": text}},
            {"type": "assistant", "message": {"content": "atk m13 "}},
        ]
    if engine == "codex":

        def message(role: str, body: str) -> object:
            content = [{"type": "input_text", "text": body}]
            return {"type": "response_item", "payload": {"type": "message", "role": role, "content": content}}

        return [message("user", "# AGENTS.md instructions"), message("user", text), message("assistant", "atk m13 ")]
    return [
        {"type": "USER_INPUT", "content": "案内"},
        {"type": "USER_INPUT", "content": text},
        {"type": "PLANNER_RESPONSE", "content": "atk m13 "},
    ]


@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
def test_only_the_recorded_input_counts(engine: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "record.jsonl"
    path.write_text("".join(f"{json.dumps(line, ensure_ascii=False)}\n" for line in _lines(engine, _ASKED)), encoding="utf-8")
    earlier = tmp_path / "earlier.jsonl"
    earlier.touch()
    monkeypatch.setattr(session_record_paths, "find_claude_records", lambda _id: (earlier, path))
    monkeypatch.setattr(session_record_paths, "find_codex_records", lambda _id: (earlier, path))
    monkeypatch.setattr(session_record_paths, "antigravity_record", lambda _id: path)
    assert [conversation_inputs.recorded(engine, "c", number) for number in (12, 1, 13)] == [True, False, False]
    assert conversation_inputs.read(engine, "c", 12)
    assert conversation_inputs.recorded("unknown", "c", 12) is None


def test_claude_followup_is_read_only_when_the_model_answered_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "record.jsonl"
    monkeypatch.setattr(session_record_paths, "find_claude_records", lambda _id: (path,))
    lines = [
        {"type": "assistant", "message": {"content": "前の応答"}},
        {"type": "queue-operation", "operation": "enqueue", "content": _ASKED},
        {"type": "attachment", "attachment": {"type": "queued_command", "prompt": _ASKED}},
        {"type": "assistant", "message": {"content": "応答"}},
    ]
    seen = []
    for count in range(1, len(lines) + 1):
        path.write_text("".join(f"{json.dumps(line, ensure_ascii=False)}\n" for line in lines[:count]), encoding="utf-8")
        seen.append((conversation_inputs.recorded("claude", "c", 12), conversation_inputs.read("claude", "c", 12)))
    assert seen == [(False, False), (False, False), (True, False), (True, True)]


def test_antigravity_followup_is_not_read_by_a_cancelled_answer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "record.jsonl"
    monkeypatch.setattr(session_record_paths, "antigravity_record", lambda _id: path)
    lines = [
        {"type": "USER_INPUT", "source": "SYSTEM_SDK", "status": "DONE", "content": _ASKED},
        {"type": "PLANNER_RESPONSE", "status": "CANCELED", "tool_calls": []},
        {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "応答"},
    ]
    seen = []
    for count in range(1, len(lines) + 1):
        path.write_text("".join(f"{json.dumps(line, ensure_ascii=False)}\n" for line in lines[:count]), encoding="utf-8")
        seen.append((conversation_inputs.recorded("agy", "c", 12), conversation_inputs.read("agy", "c", 12)))
    assert seen == [(True, False), (True, False), (True, True)]


@pytest.mark.parametrize("engine", ["claude", "codex", "agy", "opencode"])
def test_missing_record_is_unknown(engine: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opencode_records, "database_path", lambda _environment: tmp_path / "none.db")
    assert conversation_inputs.recorded(engine, str(uuid.uuid4()), 12) is None


def test_opencode_reads_its_database(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "opencode.db"
    with contextlib.closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("CREATE TABLE message(id TEXT, session_id TEXT, data TEXT)")
        connection.execute("CREATE TABLE part(id TEXT, message_id TEXT, session_id TEXT, data TEXT)")
        for index, (role, text) in enumerate((("user", _ASKED), ("assistant", "atk m13 "))):
            connection.execute("INSERT INTO message VALUES(?,?,?)", (f"m{index}", "ses_1", json.dumps({"role": role})))
            body = json.dumps({"type": "text", "text": text}, ensure_ascii=False)
            connection.execute("INSERT INTO part VALUES(?,?,?,?)", (f"p{index}", f"m{index}", "ses_1", body))
    monkeypatch.setattr(opencode_records, "database_path", lambda _environment: path)
    assert [conversation_inputs.recorded("opencode", "ses_1", number) for number in (12, 1, 13)] == [True, False, False]
    assert conversation_inputs.recorded("opencode", "ses_2", 12) is False
