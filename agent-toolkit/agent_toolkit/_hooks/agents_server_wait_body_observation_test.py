from __future__ import annotations

import json
import os
import pathlib

from agent_toolkit._agents_server import agents_wait, wait_body_observation, wait_journal
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import session_registry, session_state
from agent_toolkit._hooks import agents_server_observations, agents_server_session_advisor
from agent_toolkit._testing.agents_wait_support import _wait_environment as _wait_environment
from agent_toolkit._testing.agents_wait_support import _write_own_status

_OWNER = "wait-body-owner"
_CHILD = "wait-body-child"


def test_saved_wait_resolves_stop_warning_without_command_recognition(wait_environment, capsys):
    results = wait_environment
    results.mkdir(parents=True)
    recipient, child = "root-session", "session-1"
    session_state.update_state(
        recipient, lambda _: {"agents_server_sessions": {child: {"owner_agent_id": "main", "pending_observation": True}}}
    )
    assert agents_server_session_advisor.outstanding_before_completion(recipient, "main")
    _write_own_status(results, [{"session_id": child}])
    state_root = results.parents[2]
    session_registry.publish(
        child,
        state=session_registry.PublicationState.RESULT_COMPLETED,
        turn_seq=1,
        state_root=state_root,
    )
    (results / f"{child}.json").write_text(
        json.dumps(
            {
                "session": {"session_id": child},
                "status": "completed",
                "agent_message": "返却 1",
                "turn_seq": 1,
                "finalized_at": "2026-11-28T09:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    assert agents_wait.wait_for_result(environment={"CLAUDE_CODE_SESSION_ID": recipient}, state_root=state_root) == 0
    observed = capsys.readouterr()
    assert not observed.err
    row = json.loads(observed.out)
    assert row["agent_message"] == "返却 1"
    assert agents_server_session_advisor.outstanding_before_completion(recipient, "main") is None
    pathlib.Path(row["agent_message_path"]).unlink()
    assert agents_server_session_advisor.outstanding_before_completion(recipient, "main")


def test_pending_observation_requires_delivered_unchanged_body(wait_environment, capsys, monkeypatch):
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _bucket: 0)
    results = wait_environment
    results.mkdir(parents=True)
    state_root = results.parents[2]
    recipient, turn = "root-session", 2
    session_state.update_state(
        recipient, lambda _: {"agents_server_sessions": {_CHILD: {"owner_agent_id": "main", "pending_observation": True}}}
    )
    _write_own_status(results, [{"session_id": _CHILD}])
    session_registry.publish(
        _CHILD, state=session_registry.PublicationState.RESULT_COMPLETED, turn_seq=turn, state_root=state_root
    )

    def pending() -> list[str]:
        return agents_server_observations.pending_session_ids(
            session_state.read_state(recipient), "main", conversation_id=recipient
        )

    environment = {"CLAUDE_CODE_SESSION_ID": recipient}
    assert pending() == [_CHILD]
    assert agents_wait.wait_for_result(environment=environment, state_root=state_root) == 3
    capsys.readouterr()
    assert pending() == [_CHILD]

    (results / f"{_CHILD}.json").write_text(
        json.dumps({"status": "completed", "agent_message": "内容", "turn_seq": turn, "finalized_at": "2026-11-28T09:00:00Z"}),
        encoding="utf-8",
    )
    assert agents_wait.wait_for_result(environment=environment, state_root=state_root) == 0
    body_path = pathlib.Path(json.loads(capsys.readouterr().out)["agent_message_path"])
    assert body_path.parent == managed_temp.resolve_session_temp(recipient) / wait_body_observation.BODY_DIRECTORY
    assert pending() == []

    stamp = (1_000_000_000, 1_000_000_000)
    body_path.write_text("別物", encoding="utf-8")
    os.utime(body_path, ns=stamp)
    assert pending() == [_CHILD]
    body_path.write_text("内容", encoding="utf-8")
    assert pending() == []
    body_path.unlink()
    assert pending() == [_CHILD]
    body_path.write_text("内容", encoding="utf-8")
    assert pending() == []

    journal = wait_journal.journal_path(recipient, "root.json", state_root)
    before = journal.read_bytes()
    journal.unlink()
    assert pending() == [_CHILD]
    journal.write_bytes(before)
    assert pending() == []
    session_registry.publish(
        _CHILD, state=session_registry.PublicationState.RESULT_COMPLETED, turn_seq=turn + 1, state_root=state_root
    )
    assert pending() == [_CHILD]
