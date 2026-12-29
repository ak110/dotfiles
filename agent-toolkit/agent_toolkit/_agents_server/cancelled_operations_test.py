from __future__ import annotations

import asyncio
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import mcp_tools, runner, runner_client, runner_receipt_test, runner_wait, steward
from agent_toolkit._atk import child_atk
from agent_toolkit._common import agents_db, process_tree
from agent_toolkit._testing.delegation_flow_support import _REQUEST
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")
_AGENT = runner_receipt_test._ID


def _run(command: str, arguments: dict[str, Any]) -> int | str | None:
    with pytest.raises(SystemExit) as ended:
        atk.main(["agents", command, "--arguments", json.dumps(arguments)])
    return ended.value.code


def _terminated_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """依頼を保存した後、応答を待ち始めるまでに必ず呼ばれる所で、自身を止める。 pyfltr: allow-comment(判断の理由)"""
    sent = threading.Event()

    def ensure() -> None:
        if not sent.is_set():
            sent.set()
            os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(steward, "ensure", ensure)


@pytest.mark.skipif(sys.platform == "win32", reason="Windowsのプロセスは、外から止められた時に後始末をできない")
def test_a_terminated_start_leaves_no_agent(caller: pathlib.Path, place: Place, monkeypatch: pytest.MonkeyPatch) -> None:
    place.takes = False
    monkeypatch.setattr(runner_client, "_spawn_runner", lambda *_arguments: None)
    _terminated_once(monkeypatch)
    arguments = {"prompt": _REQUEST, "role": "explore", "model_override": "user_instruction", "step": HAIKU, "cwd": str(caller)}
    assert _run("start", arguments) == 128 + signal.SIGTERM
    (row,) = agents_db.rows()
    assert runner.run(row["session_id"]) == 0
    assert agents_db.rows() == [] and place.prompts == []


@pytest.mark.skipif(sys.platform == "win32", reason="Windowsのプロセスは、外から止められた時に後始末をできない")
@pytest.mark.usefixtures("caller")
@pytest.mark.parametrize("taken", [False, True])
def test_a_terminated_send_is_taken_back_unless_it_was_taken(monkeypatch: pytest.MonkeyPatch, taken: bool) -> None:
    runner_receipt_test._ended_agent()
    monkeypatch.setattr(runner_client, "_spawn_runner", lambda *_arguments: None)
    take_back = agents_db.take_back

    def after_taking(connection: Any, message_id: int, error: Any) -> bool:
        if taken:
            agents_db.take(connection, message_id, "run")
        return take_back(connection, message_id, error)

    monkeypatch.setattr(agents_db, "take_back", after_taking)
    _terminated_once(monkeypatch)
    arguments = {"session_id": _AGENT, "prompt": "続けて"}
    assert _run("send-message", arguments) == 128 + signal.SIGTERM
    with agents_db.connect() as connection:
        assert len(agents_db.open_requests(connection, _AGENT)) == int(taken)
        assert agents_db.pending_reports(connection, [_AGENT]) == []
    assert _run("send-message", {**arguments, "timeout": 0.01}) == 0
    with agents_db.connect() as connection:
        [request] = agents_db.open_requests(connection, _AGENT)
        total = connection.execute("SELECT count(*) FROM messages WHERE kind='send'").fetchone()[0]
    assert (request["taken_by"], total) == (("run", 1) if taken else (None, 2)), "同じ本文の再送を、二重に渡すか捨てた"


def test_a_message_taken_back_is_not_taken() -> None:
    runner_receipt_test._ended_agent()
    with agents_db.connect() as connection:
        message_id = agents_db.post(connection, _AGENT, "send", {"prompt": "続けて"})
        assert message_id is not None
        assert agents_db.take_back(connection, message_id, {"message": "m"})
        assert not agents_db.take(connection, message_id, "run")
        assert not agents_db.take_back(connection, message_id, {"message": "m"})


@pytest.mark.asyncio
@pytest.mark.usefixtures("caller")
async def test_a_result_read_by_a_cancelled_call_is_returned_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner_receipt_test._ended_agent()
    end = {"turn_seq": 1, "status": "completed", "label": "l", "finalized_at": "t"}
    with agents_db.connect() as connection:
        agents_db.add_result(connection, _AGENT, 1, {**end, "agent_message": "調べた結果"})
    finished, returned = threading.Event(), threading.Event()

    def run(command: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
        try:
            code = _wait_for_result(command)
        finally:
            finished.set()
        returned.wait()
        return subprocess.CompletedProcess(command, code, "出力", "")

    def _wait_for_result(command: list[str]) -> int:
        with pytest.raises(SystemExit) as ended:
            atk.main(command)
        assert isinstance(ended.value.code, int)
        return ended.value.code

    monkeypatch.setattr(child_atk, "argv", list)
    monkeypatch.setattr(process_tree, "run_with_timeout", run)
    call = asyncio.create_task(mcp_tools.atk_agents(["wait"], str(tmp_path)))
    await asyncio.to_thread(finished.wait)
    try:
        assert not call.done(), call
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    finally:
        returned.set()
    assert runner_wait.targets("root-session", "root.json", None) == [_AGENT], "読まれなかった結果を受領した"
    assert (await mcp_tools.atk_agents(["wait", "--", _AGENT], str(tmp_path)))["exit_code"] == 0
    assert runner_wait.targets("root-session", "root.json", None) == []
