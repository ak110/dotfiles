from __future__ import annotations

import json
import pathlib
import subprocess
import typing
from collections.abc import Callable

import pytest

from agent_toolkit._atk.loop import children, launches, supervisor_records
from agent_toolkit._common import agents_db

_OWNER, _KEY = "supervisor", "orchestrator:0"
_AGENT = launches.session_id(_OWNER, _KEY)


@pytest.fixture(autouse=True)
def _state(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOME", "USERPROFILE", "XDG_STATE_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path / "home"))


def _create() -> None:
    with agents_db.connect() as connection:
        agents_db.create(
            connection,
            agent_id=_AGENT,
            owner_root=_OWNER,
            owner_writer="root.json",
            launcher=_OWNER,
            parent_id=None,
            cwd="/",
            caller={},
            plugin_root="/",
            launch={},
            row={"turn_seq": 1},
        )


def _answer(response: dict[str, typing.Any]) -> None:
    with agents_db.connect() as connection:
        assert agents_db.begin_run(connection, _AGENT, "run") is not None
        agents_db.answer(connection, agents_db.opening_request(connection, _AGENT) or 0, response)


class _Submissions:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.count = 0
        self.act: Callable[[], None] = _create
        self.reply: dict[str, typing.Any] = {"request_status": "pending"}
        self.returncode = 0
        monkeypatch.setattr(children, "atk", self._atk)

    def _atk(self, args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args[1] == "start-submit"
        self.count += 1
        self.act()
        return subprocess.CompletedProcess(args, self.returncode, json.dumps(self.reply), "")


@pytest.fixture(name="submissions")
def _submissions(monkeypatch: pytest.MonkeyPatch) -> _Submissions:
    return _Submissions(monkeypatch)


def _ensure(tmp_path: pathlib.Path) -> supervisor_records.Launch:
    arguments = typing.cast("supervisor_records.LaunchArguments", {})
    return launches.ensure(_OWNER, _KEY, lambda _replaced: arguments, tmp_path / "launch")


def test_a_lost_reply_is_recovered_from_the_same_row(tmp_path: pathlib.Path, submissions: _Submissions) -> None:
    def lose() -> None:
        _create()
        raise subprocess.TimeoutExpired("atk", 60)

    submissions.act = lose
    with pytest.raises(subprocess.TimeoutExpired):
        _ensure(tmp_path)
    assert _ensure(tmp_path).state == "pending"
    _answer({"session_id": _AGENT})
    assert _ensure(tmp_path) == supervisor_records.Launch("started", _AGENT)
    assert submissions.count == 1


def test_a_refused_submission_is_final_and_keeps_its_reason(tmp_path: pathlib.Path, submissions: _Submissions) -> None:
    submissions.act = lambda: None
    failure = {"kind": "no_candidates", "excluded": []}
    submissions.reply = {"request_status": "failed", "start_failure": failure}
    first = _ensure(tmp_path)
    assert (first.state, first.failure) == ("failed", failure)
    assert _ensure(tmp_path) == first and submissions.count == 1


def test_a_launch_refused_while_full_starts_later_with_the_same_request(
    tmp_path: pathlib.Path, submissions: _Submissions
) -> None:
    submissions.act = lambda: None
    submissions.reply, submissions.returncode = {"request_status": "full"}, 1
    assert _ensure(tmp_path).state == "full"
    submissions.act, submissions.reply, submissions.returncode = _create, {"request_status": "pending"}, 0
    assert _ensure(tmp_path).state == "pending"
    _answer({"session_id": _AGENT})
    assert _ensure(tmp_path) == supervisor_records.Launch("started", _AGENT)


def test_a_submission_still_running_is_waited_for(tmp_path: pathlib.Path, submissions: _Submissions) -> None:
    submissions.act = lambda: None
    assert _ensure(tmp_path).state == "pending"
    _create()
    _answer({"session_id": _AGENT})
    assert _ensure(tmp_path).state == "started"


@pytest.mark.parametrize("settle", ["withdraw", "settled"])
def test_a_withdrawn_launch_can_never_start_later(tmp_path: pathlib.Path, submissions: _Submissions, settle: str) -> None:
    if settle == "withdraw":
        assert launches.withdraw(_OWNER, _KEY, "期限")
    else:
        assert launches.settled(_OWNER, _KEY).state == "failed"
    with pytest.raises(agents_db.sqlite3.IntegrityError):
        _create()
    assert _ensure(tmp_path).state == "failed" and not submissions.count
    assert agents_db.rows() == []


@pytest.mark.parametrize("taken", [False, True])
def test_the_runner_and_the_withdrawal_never_both_win(taken: bool) -> None:
    _create()
    if taken:
        with agents_db.connect() as connection:
            assert agents_db.begin_run(connection, _AGENT, "run") is not None
    assert launches.withdraw(_OWNER, _KEY, "期限") is not taken
    if not taken:
        with agents_db.connect() as connection:
            assert agents_db.begin_run(connection, _AGENT, "run") is None
    assert launches.settled(_OWNER, _KEY).state == ("pending" if taken else "failed")


def test_an_unreadable_database_is_an_error_not_a_failure(tmp_path: pathlib.Path, submissions: _Submissions) -> None:
    path = agents_db.database_path()
    path.parent.mkdir(parents=True)
    path.write_text("壊れたDB" * 1000, encoding="utf-8")
    with pytest.raises(OSError, match="担当のDBを読み書きできない"):
        _ensure(tmp_path)
    assert not submissions.count
