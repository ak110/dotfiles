"""process-loopが、runnerの担当の起動・起こし・終わりをDBと待機の記録から確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import uuid
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    runner_client,
    service_start_requests,
    session_errors,
    wait_journal,
)
from agent_toolkit._atk.loop import orchestrator_identity
from agent_toolkit._common import agents_db, delivery_class
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.delegation_flow_support import _wait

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
def test_receipt_of_a_wake(response: dict[str, Any] | None, mark: str) -> None:
    _ended_agent()
    message_id = runner_client._post(_ID, "send", {"prompt": "起こし"}, runner_client._delivery_key(_ID, "wake-1"))
    if response is not None:
        with agents_db.connect() as connection:
            agents_db.take(connection, message_id, "run")
            agents_db.answer(connection, message_id, response)
    assert runner_client.receipt(_ID, "wake-1")["mark"] == mark


def test_message_held_for_the_next_turn_is_not_reported_as_undelivered() -> None:
    _ended_agent()
    message_id = runner_client._post(_ID, "send", {"prompt": "追加"})
    with agents_db.connect() as connection:
        for settle in (agents_db.acknowledge, agents_db.answer):
            settle(connection, message_id, {"delivery": "queued"})
        assert agents_db.pending_reports(connection, [_ID]) == []


def test_wake_that_was_never_saved_cannot_arrive_after_the_receipt() -> None:
    _ended_agent()
    assert runner_client.receipt(_ID, "wake-1")["mark"] == "not_delivered"
    late = runner_client._post(_ID, "send", {"prompt": "遅れて届いた起こし"}, runner_client._delivery_key(_ID, "wake-1"))
    with agents_db.connect() as connection:
        assert agents_db.message(connection, late)["consumed_at"] is not None
        assert agents_db.open_requests(connection, _ID) == []


@pytest.mark.parametrize("failed", [False, True])
def test_start_whose_receiver_stopped_is_settled_from_the_database(tmp_path: pathlib.Path, failed: bool) -> None:
    request_id = str(uuid.uuid4())
    path = tmp_path / request_id
    pending: Any = {"owner": "root-session", "digest": "d", "process": "1:0", "state": "pending", "cwd": "/"}
    path.write_text(json.dumps(pending), encoding="utf-8")
    assert service_start_requests._settle_from_runner(path, pending)["state"] == "pending"
    agent_id = runner_client.submitted_agent_id(request_id)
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
