from __future__ import annotations

import datetime
import pathlib

import pytest

from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._atk.managed_temp import finished_sessions
from agent_toolkit._atk.wi import lease
from agent_toolkit._common import agents_db_storage, session_activity, session_launchers, session_registry, work_holder
from agent_toolkit._common.session_registry import Resolution, SessionResolution
from agent_toolkit._common.work_holder import State

_RUNNING = SessionResolution(Resolution.RUNNING)
_ENDED = SessionResolution(Resolution.TERMINAL)
_EXPIRED = SessionResolution(Resolution.RELEASED, released_reason="retention_expired")
_STOPPED = SessionResolution(Resolution.RELEASED, released_reason="stopped")
_MISSING = SessionResolution(Resolution.MISSING)
_UNREADABLE = SessionResolution(Resolution.UNREADABLE)
_NOW = datetime.datetime(2026, 12, 25, tzinfo=datetime.UTC)
_LOOP = ("loop", True)
_NO_LOOP = (None, False)


class _Root:
    def __init__(self, alive: bool) -> None:
        self.alive = alive

    def exists(self) -> bool:
        return self.alive


@pytest.mark.parametrize(
    ("launchers", "states", "supervisor", "roots", "state", "holder", "area_kept"),
    [
        pytest.param({"w": "root"}, {"w": _RUNNING}, _NO_LOOP, {"root": False}, State.CONTINUES, "w", False, id="running"),
        pytest.param({"w": "lane"}, {"w": _ENDED, "lane": _RUNNING}, _NO_LOOP, {}, State.CONTINUES, "lane", True, id="ended"),
        pytest.param({"w": "root"}, {"w": _ENDED}, _NO_LOOP, {"root": True}, State.CONTINUES, "root", True, id="conversation"),
        pytest.param(
            {"w": "root"}, {"w": _ENDED}, _NO_LOOP, {"root": False}, State.ENDED, None, False, id="conversation-ended"
        ),
        pytest.param({"w": "root"}, {"w": _EXPIRED}, _NO_LOOP, {"root": False}, State.ENDED, None, False, id="expired-ended"),
        pytest.param({"w": "root"}, {"w": _EXPIRED}, _NO_LOOP, {}, State.UNKNOWN, None, True, id="conversation-unrecorded"),
        pytest.param({}, {"w": _EXPIRED}, _NO_LOOP, {}, State.UNKNOWN, None, True, id="launcher-unrecorded"),
        pytest.param({"w": "root"}, {"w": _STOPPED}, _NO_LOOP, {"root": True}, State.ENDED, "root", True, id="stopped"),
        pytest.param({"w": "loop"}, {"w": _STOPPED}, _LOOP, {}, State.ENDED, "loop", False, id="stopped-by-loop"),
        pytest.param({"w": "root"}, {"w": _MISSING}, _NO_LOOP, {"root": True}, State.ENDED, None, False, id="unregistered"),
        pytest.param({"w": "root"}, {"w": _UNREADABLE}, _NO_LOOP, {"root": False}, State.UNKNOWN, None, True, id="unreadable"),
        pytest.param(
            {"w": "lane"}, {"w": _ENDED, "lane": _UNREADABLE}, _NO_LOOP, {}, State.UNKNOWN, None, True, id="unreadable-launcher"
        ),
        pytest.param({"w": "loop"}, {"w": _EXPIRED}, _LOOP, {}, State.CONTINUES, "loop", False, id="loop"),
        pytest.param({"w": "loop"}, {"w": _ENDED}, ("loop", False), {}, State.UNKNOWN, None, True, id="loop-restarting"),
        pytest.param(
            {"w": "old", "old": "loop"}, {"w": _ENDED, "old": _STOPPED}, _LOOP, {}, State.CONTINUES, "loop", False, id="rotated"
        ),
        pytest.param(
            {"w": "old", "old": "loop"},
            {"w": _EXPIRED, "old": _STOPPED},
            ("new-loop", True),
            {},
            State.ENDED,
            None,
            False,
            id="another-loop",
        ),
        pytest.param(
            {"w": "lane", "lane": "root"},
            {"w": _ENDED, "lane": _STOPPED, "root": _RUNNING},
            _NO_LOOP,
            {},
            State.ENDED,
            "root",
            True,
            id="stopped-launcher",
        ),
        pytest.param(
            {"w": "lane", "lane": "root"},
            {"w": _ENDED, "lane": _EXPIRED},
            _NO_LOOP,
            {"root": True},
            State.CONTINUES,
            "root",
            True,
            id="through-ended-launcher",
        ),
        pytest.param({"w": "a", "a": "w"}, {"w": _ENDED, "a": _ENDED}, _NO_LOOP, {}, State.UNKNOWN, None, True, id="cycle"),
    ],
)
def test_every_reader_uses_the_same_answer(  # noqa: PLR0913
    monkeypatch: pytest.MonkeyPatch,
    launchers: dict[str, str],
    states: dict[str, SessionResolution],
    supervisor: tuple[str | None, bool],
    roots: dict[str, bool],
    state: State,
    holder: str | None,
    area_kept: bool,
) -> None:
    monkeypatch.setattr(session_launchers, "launcher_of", launchers.get)
    monkeypatch.setattr(session_registry, "resolve_conversation", lambda session, **_options: states.get(session, _MISSING))
    monkeypatch.setattr(session_activity, "recorded_root_process", lambda s: _Root(roots[s]) if s in roots else None)
    monkeypatch.setattr(orchestrator_identity, "supervisor_state", lambda: supervisor)
    answer = work_holder.trace("w", supervisor)
    assert (answer.state, answer.holder) == (state, holder)

    owner = lease.Owner("a" * 32, lease.host_name(), lease.Kind.DELEGATE, "w", None, _NOW)
    verdict = lease.judge(owner, now=_NOW, observer=lease.observer({}))
    assert (verdict.action is lease.Action.RELEASE) == (state is State.ENDED)
    assert finished_sessions._handed_on("w", supervisor) == area_kept
    inherited = state is State.CONTINUES and holder != "w"
    assert lease.inherited(owner, (holder or "nobody",)) == inherited


def test_unreadable_agent_records_leave_the_work_undecided(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    database = agents_db_storage.database_path(tmp_path)
    database.parent.mkdir(parents=True, exist_ok=True)
    database.write_bytes(b"broken" * 1000)
    monkeypatch.setattr(session_registry._state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(session_launchers.state_paths, "state_dir", lambda: tmp_path)
    assert work_holder.trace("a2-00000000-0000-4000-8000-000000000000", _LOOP).state is State.UNKNOWN
