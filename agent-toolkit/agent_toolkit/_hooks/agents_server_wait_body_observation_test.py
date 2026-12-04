from __future__ import annotations

import json
import os
import pathlib
from collections.abc import Mapping
from contextlib import nullcontext
from typing import Any

import pytest

from agent_toolkit._agents_server import agents_wait, wait_body_observation, wait_delivery, wait_run
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import session_registry, session_state
from agent_toolkit._hooks import agents_server_observations, agents_server_session_advisor
from agent_toolkit._testing.agents_wait_support import _wait_environment as _wait_environment
from agent_toolkit._testing.agents_wait_support import _write_own_status

_OWNER = "wait-body-owner"
_CHILD = "wait-body-child"


def _write_run(path: pathlib.Path, value: Mapping[str, Any]) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def _rows(output: str, *_args, **_kwargs) -> list[dict]:
    rows = [json.loads(line) for line in output.splitlines()]
    assert all(wait_run.SAVED_BODY_RECEIPT_KEY not in row for row in rows)
    return rows


class _DeliveryFailure(Exception):
    pass


def _refuse_output(*_args, **_kwargs) -> list[dict]:
    raise _DeliveryFailure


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


@pytest.mark.parametrize(
    ("delivery", "interrupt_at"),
    [
        ("foreground", None),
        ("recovered", None),
        ("not-delivered", None),
        ("withheld", None),
        ("other-owner", None),
        ("foreground", "foreground-delivered"),
        ("recovered", "consumed"),
    ],
)
def test_pending_observation_requires_committed_delivery(tmp_path, monkeypatch, delivery, interrupt_at):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _OWNER)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    session_state.update_state(
        _OWNER, lambda _: {"agents_server_sessions": {_CHILD: {"owner_agent_id": "main", "pending_observation": True}}}
    )
    run_path = tmp_path / "run.json"
    _write_run(run_path, wait_run.RunningRun(run_id="result-run", targets=[_CHILD]).model_dump())
    body_path = wait_delivery.BodyFileWriter().write(_CHILD, {"agent_message": "内容"})
    assert body_path.parent == managed_temp.resolve_session_temp(_OWNER) / wait_body_observation.BODY_DIRECTORY
    os.utime(body_path, ns=(1_000_000_000, 1_000_000_000))
    output = json.dumps(
        {"session_id": _CHILD, "status": "completed", "agent_message_path": str(body_path), "agent_message": "内容"}
    )
    turn = 2
    session_registry.publish(_CHILD, state=session_registry.PublicationState.RESULT_COMPLETED, turn_seq=turn, cwd=str(tmp_path))

    def pending() -> list[str]:
        return agents_server_observations.pending_session_ids(session_state.read_state(_OWNER), "main", conversation_id=_OWNER)

    def write_record(path: pathlib.Path, value: Mapping[str, Any]) -> None:
        _write_run(path, value)
        if value["status"] == interrupt_at:
            raise _DeliveryFailure

    assert pending() == [_CHILD]
    if delivery == "foreground":
        with pytest.raises(_DeliveryFailure) if interrupt_at else nullcontext():
            assert (
                wait_delivery.publish(
                    run_path,
                    output,
                    0,
                    write_record=write_record,
                    print_output=_rows,
                    result_turns={_CHILD: turn},
                    recipient_session_id=_OWNER,
                )
                == 0
            )
    else:
        with pytest.raises(_DeliveryFailure):
            wait_delivery.publish(
                run_path,
                output,
                0,
                write_record=_write_run,
                print_output=_refuse_output,
                result_turns={_CHILD: turn},
                recipient_session_id=_OWNER,
            )
        assert pending() == [_CHILD]
        if delivery != "not-delivered":
            with pytest.raises(_DeliveryFailure) if interrupt_at else nullcontext():
                assert (
                    wait_delivery.consume(
                        run_path,
                        write_record=write_record,
                        print_output=_rows,
                        recipient_session_id="other-collector" if delivery == "other-owner" else _OWNER,
                        may_collect=lambda _: delivery != "withheld",
                    )
                    == 0
                )
    if delivery not in {"foreground", "recovered"}:
        assert pending() == [_CHILD]
        return
    assert pending() == []
    if interrupt_at:

        def lose_reference(state: dict) -> dict:
            state["agents_server_sessions"][_CHILD].pop("wait_result_run")
            return state

        session_state.update_state(_OWNER, lose_reference)
        assert pending() == [_CHILD]
        assert wait_delivery.consume(run_path, write_record=_write_run, print_output=_rows, recipient_session_id=_OWNER) == 8
        assert pending() == []
    body_path.write_text("別物", encoding="utf-8")
    os.utime(body_path, ns=(1_000_000_000, 1_000_000_000))
    assert pending() == [_CHILD]
    body_path.write_text("内容", encoding="utf-8")
    os.utime(body_path, ns=(1_000_000_000, 1_000_000_000))
    assert pending() == []
    body_path.unlink()
    assert pending() == [_CHILD]
    body_path.write_text("内容", encoding="utf-8")
    assert pending() == []
    before = run_path.read_bytes()
    run_path.unlink()
    assert pending() == [_CHILD]
    run_path.write_bytes(before)
    session_registry.publish(
        _CHILD, state=session_registry.PublicationState.RESULT_COMPLETED, turn_seq=turn + 1, cwd=str(tmp_path)
    )
    assert pending() == [_CHILD]
