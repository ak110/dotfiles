from __future__ import annotations

import asyncio
import json
import os
import pathlib
import stat
import sys
import threading
import time
from typing import Any

import pytest

from agent_toolkit import hook
from agent_toolkit._agents_server import runner
from agent_toolkit._agents_server.runner_test import _AGENT, _create
from agent_toolkit._common import agents_db, storage_locations
from agent_toolkit._testing import fixed_responses

_CREATE_PROCESS = asyncio.create_subprocess_exec

_FAKE_AGY = """#!{python}
import json, os, pathlib, subprocess, sys, time

conversation = "conv-followups"
logs = pathlib.Path({home!r}) / ".gemini/antigravity-cli/brain" / conversation / ".system_generated/logs"
logs.mkdir(parents=True, exist_ok=True)
transcript = logs / "transcript_full.jsonl"
payload = {{"conversationId": conversation, "workspacePaths": [os.getcwd()], "transcriptPath": str(transcript)}}

def emit(**fields):
    print(json.dumps({{"jsonrpc": "2.0", **fields}}), flush=True)

def record(kind, source, content, status="DONE"):
    with transcript.open("a", encoding="utf-8") as stream:
        entry = {{"type": kind, "source": source, "status": status, "content": content, "step_index": stream.tell()}}
        stream.write(json.dumps(entry, ensure_ascii=False) + "\\n")

def call_model(seen):
    command = [sys.executable, {hook!r}, "antigravity", "PreInvocation"]
    output = subprocess.run(command, input=json.dumps(payload), capture_output=True, text=True, check=True).stdout
    for step in json.loads(output).get("injectSteps", []):
        if "userMessage" in step:
            record("USER_INPUT", "SYSTEM_SDK", step["userMessage"])
            seen += [word for word in ("保留", "再開") if word in step["userMessage"]]

for line in sys.stdin:
    message = json.loads(line)
    match message["method"]:
        case "initialize":
            emit(id=message["id"], result={{"protocolVersion": 1, "agentCapabilities": {{"loadSession": True}}}})
        case "session/new":
            emit(id=message["id"], result={{"sessionId": conversation}})
        case "session/prompt":
            record("USER_INPUT", "USER_EXPLICIT", message["params"]["prompt"][0]["text"])
            seen = []
            for work in ("作業1", "作業2"):
                call_model(seen)
                seen.append(work)
                record("PLANNER_RESPONSE", "MODEL", work)
                pathlib.Path({home!r}, work).touch()
                while work == "作業1" and not pathlib.Path({home!r}, "次へ").exists():
                    time.sleep(0.01)
            update = {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "状態: completed\\n結果: " + "→".join(seen)}}}}
            emit(method="session/update", params={{"sessionId": conversation, "update": update}})
            emit(id=message["id"], result={{"stopReason": "end_turn"}})
        case _:
            emit(id=message["id"], result={{}})
"""


@pytest.mark.cpu_limit(1.5, reason="偽のagyと、モデルを呼ぶ前ごとのフックを、別のプロセスで動かす")
@pytest.mark.skipif(
    os.name == "nt", reason="偽のagyをシバンで起動する。フックの引き取りはrunner_followups_test.pyがWindowsでも確かめる"
)
@pytest.mark.usefixtures("agents_server_isolation")
def test_sends_during_one_long_turn_are_read_before_the_next_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed_responses.hosts(monkeypatch, ())
    fake = tmp_path / "agy"
    fake.write_text(_FAKE_AGY.format(python=sys.executable, home=str(tmp_path), hook=hook.__file__), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(storage_locations, "process_home", lambda: tmp_path)
    monkeypatch.setattr(runner, "stop_leftovers", lambda _run_id: [])

    async def only_the_fake(*command: Any, **options: Any) -> asyncio.subprocess.Process:
        assert command[0] == str(fake)
        return await _CREATE_PROCESS(*command, **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", only_the_fake)
    _create(tmp_path, model_type="agy:gemini-4-neon/medium")
    thread = threading.Thread(target=runner.run, args=(_AGENT,))
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "作業1").exists() and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        with agents_db.connect() as connection:
            for prompt in ("作業2を保留する", "作業2を再開する"):
                agents_db.post(connection, _AGENT, "send", {"prompt": prompt})
            while agents_db.message(connection, 1)["consumed_at"] is None and time.monotonic() < deadline:
                time.sleep(0.01)
    finally:
        (tmp_path / "次へ").touch()
        thread.join(30)
    with agents_db.connect() as connection:
        messages = connection.execute("SELECT * FROM messages ORDER BY id").fetchall()
    (result,) = [json.loads(row["body"]) for row in messages if row["kind"] == "result"]
    assert result["agent_message"].endswith("結果: 作業1→保留→再開→作業2")
    assert [json.loads(row["response"])["delivery"] for row in messages if row["kind"] == "send"] == ["steered", "steered"]
    assert all(row["consumed_at"] is not None for row in messages if row["kind"] == "send")
