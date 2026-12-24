"""process-loopが、runnerの担当の起動・起こし・終わりをDBと待機の記録から確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import os
import pathlib
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import (
    admission,
    mcp_tools,
    runner_answers,
    runner_client,
    service_start_requests,
    service_transport,
    session_errors,
    steward,
    wait_journal,
)
from agent_toolkit._atk.loop import supervisor
from agent_toolkit._atk.loop.supervisor_records import Delivery
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps
from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._common import agents_db, delivery_class, runtime_environment, session_record_paths
from agent_toolkit._testing.delegation_flow_support import _REQUEST, _wait
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import HAIKU, Place, conversation, until
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_ID = "a2-orchestrator"


def _ended_agent(agent_id: str = _ID, conversation: str = "conversation-1") -> None:
    row = {"turn_seq": 1, "status": "completed", "label": "l", "finalized_at": "t", "prompt": "", "engine": "claude"}
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id=agent_id,
            owner_root="root-session",
            owner_writer="root.json",
            launcher="root-session",
            parent_id=None,
            cwd="/",
            caller={},
            plugin_root="/",
            launch={},
            row=row,
        )
        agents_db.answer(connection, agents_db.opening_request(connection, agent_id) or 0, {"session_id": agent_id})
        agents_db.update(connection, agent_id, state="done", conv_id=conversation)


def _deliver(text: str | None) -> str:
    caller = runtime_environment.CallerContext(dict(os.environ), pathlib.Path.cwd())
    return runner_client.deliver(_ID, "wake-1", text, caller)


@pytest.mark.parametrize(
    ("response", "mark"),
    [
        pytest.param(None, "reserved", id="waiting"),
        pytest.param({"delivery": "reply_started"}, "accepted", id="started"),
        pytest.param({"delivery": "queued"}, "accepted", id="next-turn"),
        pytest.param({"delivery": "reply_failed"}, "not_delivered", id="failed"),
        pytest.param({"delivery": "reply_ambiguous"}, "unconfirmed", id="ambiguous"),
        pytest.param({"error": {"type": "Closed", "message": "m"}}, "not_delivered", id="closed"),
        pytest.param(
            {"error": {"message": "m", "delivery_class": delivery_class.RESENDABLE}}, "not_delivered", id="resendable"
        ),
        pytest.param({"error": {"message": "m"}}, "unconfirmed", id="unknown-failure"),
    ],
)
def test_a_message_is_saved_once_and_its_state_is_read(response: dict[str, Any] | None, mark: str) -> None:
    _ended_agent()
    assert _deliver("起こし") == "reserved"
    with agents_db.connect() as connection:
        (request,) = agents_db.open_requests(connection, _ID)
        if response is not None:
            agents_db.take(connection, request["id"], "run")
            agents_db.answer(connection, request["id"], response)
    assert _deliver("起こし") == _deliver(None) == mark
    with agents_db.connect() as connection:
        assert connection.execute("SELECT count(*) FROM messages WHERE kind='send'").fetchone()[0] == 1
        assert agents_db.pending_reports(connection, [_ID]) == [], "行を読む側へ、失敗を待機でも知らせない"


@pytest.mark.parametrize("checked", [True, False])
def test_a_message_lost_after_it_was_steered_is_carried_only_by_the_notice(checked: bool) -> None:
    """結果を確かめる前に失われても、未配送と通知の両方で同じ項目を渡さない。  pyfltr: allow-comment"""
    _ended_agent()
    _deliver("起こし")
    with agents_db.connect() as connection:
        (request,) = agents_db.open_requests(connection, _ID)
        agents_db.take(connection, request["id"], "run")
        agents_db.acknowledge(connection, request["id"], {"delivery": "steered"})
    if checked:
        assert _deliver(None) == "accepted"
    with agents_db.connect() as connection:
        agents_db.answer(connection, request["id"], {"error": {"message": "m", "delivery_class": delivery_class.REJECTED}})
        (notice,) = agents_db.pending_reports(connection, [_ID])
    assert "起こし" in json.loads(notice["body"])["body"]
    assert _deliver(None) == "accepted"


@pytest.mark.usefixtures("caller")
@pytest.mark.parametrize("checked", [True, False])
@pytest.mark.parametrize("failed", [True, False])
def test_a_message_lost_unread_reaches_the_successor_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], checked: bool, failed: bool
) -> None:
    """失敗の結果と同じ行に載る知らせも、オーケストレーターの終わりと一緒に捨てない。  pyfltr: allow-comment"""
    monkeypatch.setattr(runner_client, "_spawn_runner", lambda *_args: None)
    monkeypatch.setattr(steward, "ensure", lambda: None)
    monkeypatch.setattr(steward, "ensure_for_open_agents", lambda: None)
    _ended_agent()
    ops = FakeOps(tmp_path)
    loop = supervisor.Supervisor(tmp_path / "supervisor", ops)
    loop.state.supervisor_id = "root-session"
    loop.state.orchestrator = _ID
    loop.state.orchestrators = [{"session_id": _ID, "reason": "", "at": NOW}]
    loop.state.last_wake_at = NOW
    ops.status[_ID] = "completed"
    caller = runtime_environment.CallerContext(dict(os.environ), pathlib.Path.cwd())
    monkeypatch.setattr(
        ops, "deliver", lambda session, ident, text: Delivery(runner_client.deliver(session, ident, text, caller))
    )
    loop.state.pending.append({"id": "end-9", "session": "worker", "status": "failed", "body": None, "queued_at": NOW})
    loop.step(NOW + 10, "gen-1")
    with agents_db.connect() as connection:
        (request,) = agents_db.open_requests(connection, _ID)
        agents_db.take(connection, request["id"], "run")
        agents_db.update(connection, _ID, state="active")
        agents_db.acknowledge(connection, request["id"], {"delivery": "steered"})
    ops.status[_ID] = "running"
    if checked:
        loop.step(NOW + 20, "gen-1")
        assert not loop.state.wake_attempts
    end = {"turn_seq": 2, "status": "failed", "label": "l", "finalized_at": "t2"}
    with agents_db.connect() as connection:
        agents_db.finish_turn(
            connection,
            _ID,
            turn_seq=2,
            row={**end, "prompt": "", "engine": "claude"},
            result={**end, "agent_message": "", "error": {"message": "m"}} if failed else None,
            answers={request["id"]: runner_answers.undelivered(_ID, runner_answers.FAILED)},
        )
    _wait(capsys)
    entries = wait_journal.entries(wait_journal.journal_path("root-session"))
    monkeypatch.setattr(ops, "journal", lambda: entries)
    ops.status[_ID] = "failed"
    for index in range(3, 8):
        loop.step(NOW + 10 * index, "gen-1")
        if loop.state.generation:
            ops.status[_ID] = "completed"
    assert loop.state.orchestrator == _ID and ops.replaced == [_ID]
    lost = json.loads(request["body"])["prompt"].splitlines()[-1]
    with agents_db.connect() as connection:
        sent = connection.execute("SELECT body FROM messages WHERE kind='send' AND id>?", (request["id"],)).fetchall()
    assert "".join(json.loads(row["body"])["prompt"] for row in sent).count(lost) == 1


@pytest.mark.parametrize(("record", "sent_again"), [("", True), ("atk m2 ", False), (None, False)])
def test_send_with_an_unknown_outcome_is_sent_again_only_when_it_was_not_recorded(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, record: str | None, sent_again: bool
) -> None:
    path = tmp_path / "record.jsonl"
    path.write_text(json.dumps({"type": "user", "message": {"content": record}}) + "\n", encoding="utf-8")
    monkeypatch.setattr(session_record_paths, "find_claude_records", lambda _id: () if record is None else (path,))
    _ended_agent()
    key = runner_client._delivery_key(_ID, "hook-1")
    first = runner_client._post(_ID, "send", {"prompt": "追加"}, key)
    assert first == 2
    with agents_db.connect() as connection:
        agents_db.take(connection, first, "run")
        agents_db.answer(connection, first, {"error": {"message": "m", "delivery_class": delivery_class.UNDETERMINED}})
    assert (runner_client._post(_ID, "send", {"prompt": "追加"}, key) != first) is sent_again


def test_message_held_for_the_next_turn_is_not_reported_as_undelivered() -> None:
    _ended_agent()
    message_id = runner_client._post(_ID, "send", {"prompt": "追加"})
    with agents_db.connect() as connection:
        for settle in (agents_db.acknowledge, agents_db.answer):
            settle(connection, message_id, {"delivery": "queued"})
        assert agents_db.pending_reports(connection, [_ID]) == []


def test_checking_a_message_that_was_never_saved_adds_nothing() -> None:
    _ended_agent()
    assert _deliver(None) == "not_delivered"
    with agents_db.connect() as connection:
        assert agents_db.open_requests(connection, _ID) == []


@pytest.mark.parametrize("known", [True, False])
def test_an_agent_that_cannot_continue_is_gone(known: bool) -> None:
    if known:
        _ended_agent()
        with agents_db.connect() as connection:
            agents_db.update(connection, _ID, state="closed")
    assert _deliver("起こし") == "gone"


def test_start_still_running_after_its_receiver_stopped_stays_pending(tmp_path: pathlib.Path) -> None:
    request_id = str(uuid.uuid4())
    lost: Any = {"owner": "root-session", "digest": "d", "process": "1:0", "state": "unknown", "cwd": "/"}
    assert service_start_requests._settle_from_runner(tmp_path / request_id, lost)["state"] == "unknown"
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id=agents_db.submitted_agent_id(request_id),
            owner_root="root-session",
            owner_writer="root.json",
            launcher=None,
            parent_id=None,
            cwd="/",
            caller={},
            plugin_root="/",
            launch={},
            row={"turn_seq": 1},
        )
    settled = service_start_requests._settle_from_runner(tmp_path / request_id, lost)
    response = service_start_requests._response(request_id, settled).structured_content
    assert response is not None and response["request_status"] == "pending"


@pytest.mark.asyncio
async def test_submission_is_answered_after_the_agent_is_saved(
    caller: pathlib.Path, place: Place, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """受付済みと答えた直後に受付のプロセスが終わっても、担当が1つだけ、待つ上限なしで動く。  pyfltr: allow-comment"""
    acquire = AsyncMock(wraps=admission.acquire)
    monkeypatch.setattr(admission, "acquire", acquire)
    request_id = str(uuid.uuid4())
    requests = service_start_requests.StartRequests(tmp_path, service_transport.process_identity(os.getpid()))
    arguments = {
        "cwd": str(caller),
        "prompt": _REQUEST,
        "mode": "delegate",
        "model_type": HAIKU,
        "model_override": "user_instruction",
    }
    submission = CallToolRequestParams(name="start_submit", arguments={"request_id": request_id, "arguments": arguments})

    async def start(params: CallToolRequestParams) -> Any:
        return CallToolResult(content=[], structured_content=dict(await mcp_tools.start(**(params.arguments or {}))))

    place.takes = False
    async with conversation(tmp_path, monkeypatch):
        receipt = await requests.call("root-session", submission, start)
        assert receipt.structured_content is not None and receipt.structured_content["request_status"] == "pending"
        agent_id = agents_db.submitted_agent_id(request_id)
        assert agents_db.read(agent_id) is not None, "担当を保存する前に受付済みと答えた"
        await requests.close()
        path = requests.directory / request_id
        path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "process": "1:0"}), encoding="utf-8")
        place.takes = True
        place.release.set()
        place.ensure()
        await until(lambda: (agents_db.read(agent_id) or {})["status"] == "completed")
        inquiry = CallToolRequestParams(name="start_status", arguments={"request_id": request_id})
        status = (await requests.call("root-session", inquiry, start)).structured_content
        assert status is not None and (status["request_status"], status["session_id"]) == ("started", agent_id)
    assert len(place.prompts) == 1
    assert [call.kwargs["wait_limit"] for call in acquire.await_args_list] == [None]


@pytest.mark.parametrize("failed", [False, True])
def test_start_whose_receiver_stopped_is_settled_from_the_database(tmp_path: pathlib.Path, failed: bool) -> None:
    request_id = str(uuid.uuid4())
    path = tmp_path / request_id
    pending: Any = {"owner": "root-session", "digest": "d", "process": "1:0", "state": "pending", "cwd": "/"}
    path.write_text(json.dumps(pending), encoding="utf-8")
    assert service_start_requests._settle_from_runner(path, pending)["state"] == "pending"
    agent_id = agents_db.submitted_agent_id(request_id)
    _ended_agent(agent_id)
    failure = {"kind": "candidates_exhausted", "excluded": []}
    if failed:
        with agents_db.connect() as connection:
            opening = agents_db.opening_request(connection, agent_id)
            assert opening is not None
            error = {"message": "候補が尽きた", session_errors.START_FAILURE_KEY: failure}
            agents_db.answer(connection, opening, {"error": error})
    settled = service_start_requests._settle_from_runner(path, pending)
    assert json.loads(path.read_text(encoding="utf-8")) == settled
    if failed:
        assert settled["state"] == "failed" and settled[session_errors.START_FAILURE_KEY] == failure
    else:
        assert settled["state"] == "started" and settled["result"]["session_id"] == agent_id


def test_wait_records_the_end_for_the_supervisor(caller: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    del caller
    _ended_agent()
    result = {
        "status": "completed",
        "agent_message": "状態: completed\n結果: 済み",
        "turn_seq": 1,
        "finalized_at": "t1",
        "label": "l",
    }
    with agents_db.connect() as connection:
        agents_db.add_result(connection, _ID, 1, result)
    code, out = _wait(capsys)
    assert code == 0 and "結果: 済み" in out
    entries = wait_journal.entries(wait_journal.journal_path("root-session"))
    assert [key for entry in entries for key in entry["keys"]] == [wait_journal.end_key(_ID, (1, "t1"))]


def test_known_sessions_include_every_conversation_of_the_orchestrator() -> None:
    _ended_agent()
    with agents_db.connect() as connection:
        agents_db.update(connection, _ID, conv_id="conversation-2")
    state = {"supervisor_id": "root-session", "orchestrator": _ID, "orchestrators": [{"session_id": "earlier"}]}
    expected = {"root-session", _ID, "conversation-1", "conversation-2", "earlier"}
    assert orchestrator_identity.known_sessions(state) == expected


def test_the_judgment_of_a_failed_conversation_is_shown() -> None:
    """process-loopのスーパーバイザーが、結果の回収と関係なく利用上限を読めるようにする。  pyfltr: allow-comment"""
    judgment = {"kind": "usage_limit", "waits": True, "engine": "claude"}
    with agents_db.connect() as connection:
        columns = dict.fromkeys(("owner_root", "owner_writer", "launcher", "cwd", "plugin_root"), "x")
        row = {"turn_seq": 1, "status": "failed", "quota_failure": judgment}
        agent_id = agents_db.adopt(connection, "conversation", caller={}, resume={}, row=row, **columns)
    assert runner_client.shown(agent_id, False, None)["quota_failure"] == judgment
