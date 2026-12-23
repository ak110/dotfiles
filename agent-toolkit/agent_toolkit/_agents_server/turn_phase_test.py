"""turnの区分（`TurnPhase`）と、区分ごとの扱いを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import typing

import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import agents_wait, turn_state
from agent_toolkit._agents_server.session_state import SessionState
from agent_toolkit._agents_server.turn_state import TurnPhase
from agent_toolkit._common import session_registry
from agent_toolkit._testing.agents_wait_support import _write_own_status


def _session(tmp_path: pathlib.Path, phase: TurnPhase) -> SessionState:
    session = SessionState("child", str(tmp_path), engine="claude")
    session.status = "running" if phase is TurnPhase.RUNNING else "completed"
    if phase is TurnPhase.AUTO_RESUMING:
        session.hold = turn_state.BackgroundWait({}, None)
    elif phase is TurnPhase.START_UNCONFIRMED:
        session.turn_start = turn_state.TurnStart.AMBIGUOUS
    elif phase is TurnPhase.EFFORT_RESUMING:
        session.reserve_effort_resume(session.turn_seq)
    if phase is not TurnPhase.UNCLOSED:
        session.turn_end = turn_state.TurnEnd.COMPLETED
    assert session.phase is phase
    return session


@pytest.mark.parametrize("phase", TurnPhase)
def test_only_an_ended_turn_has_an_available_result(tmp_path: pathlib.Path, phase: TurnPhase) -> None:
    assert _session(tmp_path, phase).result_available is (phase is TurnPhase.ENDED)


@pytest.mark.parametrize(
    ("changes", "absent"),
    [
        ({"state": session_registry.Resolution.RUNNING}, False),
        ({"state": session_registry.Resolution.RUNNING, "resume_pending": True}, False),
        ({"state": session_registry.Resolution.TERMINAL}, True),
        ({"state": session_registry.Resolution.TERMINAL, "inferred_terminal": True}, True),
        ({"state": session_registry.Resolution.RELEASED, "released_reason": "retention_expired"}, False),
        ({"state": session_registry.Resolution.RELEASED, "released_reason": "stopped"}, False),
        ({"state": session_registry.Resolution.MISSING}, False),
        ({"state": session_registry.Resolution.UNREADABLE}, False),
    ],
)
def test_wait_confirms_missing_targets_only_after_the_registry_shows_the_end(
    wait_environment: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, typing.Any],
    absent: bool,
) -> None:
    _write_own_status(wait_environment, [{"session_id": "session-3"}])
    ticks: list[float] = []

    class Waiting(Exception):
        pass

    def sleep(seconds: float) -> None:
        ticks.append(seconds)
        if len(ticks) > 1:
            raise Waiting
        _write_own_status(wait_environment, [])
        monkeypatch.setattr(session_registry, "resolve", lambda *_a, **_kw: session_registry.SessionResolution(**changes))

    monkeypatch.setattr(agents_wait.time, "sleep", sleep)
    monkeypatch.setattr(agents_wait, "get_cli_wait_timeout", lambda _: 30)
    with pytest.raises(SystemExit if absent else Waiting):
        atk.main(["agents", "wait"])
