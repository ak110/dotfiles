from __future__ import annotations

import errno
import itertools
import pathlib
from collections.abc import Callable
from typing import Any, NoReturn

import pytest

from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _started
from agent_toolkit._common import quota_failure
from agent_toolkit._common.next_action import ActionableError

_HOUR = 3600
_ENGINES = ("claude", "codex", "agy")
_QUOTA = supervisor_records.Launch(
    "failed", failure={"kind": "quota_exhausted", "excluded": [{"engine": "codex", "reason": "usage_limit"}]}
)


class _Ops(FakeOps):
    def __init__(self, tmp_path: pathlib.Path) -> None:
        super().__init__(tmp_path)
        self.closed: list[str] = []

    def close_failure(self, proposal: str, name: str | None) -> bool:
        if name is not None:
            self.closed.append(name)
        return True


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> _Ops:
    return _Ops(tmp_path)


def _run(supervisor: sv.Supervisor, start: float, seconds: float, every: float = 60) -> float:
    at = start
    while at <= start + seconds:
        supervisor.step(at, "gen-1")
        at += every
    return at


def _raise(make: Callable[[], Exception]) -> Callable[..., NoReturn]:
    def broken(*_args: object, **_kwargs: object) -> NoReturn:
        raise make()

    return broken


def _fail_launches(ops: _Ops, *launches: supervisor_records.Launch) -> None:
    answers: dict[str, supervisor_records.Launch] = {}
    order = itertools.cycle(launches)

    def start(key: str, _arguments: supervisor_records.LaunchArguments) -> supervisor_records.Launch:
        return answers[key] if key in answers else answers.setdefault(key, next(order))

    ops.server_start = start


def _failed(reason: str) -> supervisor_records.Launch:
    failure = {"kind": "unavailable", "excluded": [{"engine": "claude", "reason": reason}]}
    return supervisor_records.Launch("failed", detail=reason, failure=failure)


@pytest.mark.parametrize("broken", ["info", "send", "read", "save"])
def test_a_loop_that_cannot_deliver_tells_the_user_and_closes_after_recovery(
    tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    with monkeypatch.context() as patch:
        if broken == "info":
            patch.setattr(ops, "info", lambda _session: sv.SessionInfo(sv.UNREACHABLE))
        elif broken == "send":
            ops.replies = ["refused"] * 1000
        elif broken == "save":
            patch.setattr(sv, "atomic_write", _raise(lambda: OSError(errno.ENOSPC, "No space left on device")))
        else:
            patch.setattr(sv, "load", _raise(lambda: OSError(errno.EIO, "Input/output error")))
            with patch.context() as once:
                once.setattr(ops, "journal", _raise(lambda: ValueError("一度だけの失敗")))
                supervisor.step(NOW + 30, "gen-1")
        at = _run(supervisor, NOW + 60, 2 * _HOUR)
        assert len(ops.notified) == 1 and not ops.closed and not ops.sent
    ops.replies = []
    _run(supervisor, at, 300)
    assert "worker-a" in ops.sent[0][1]
    assert ops.closed == ["question-1.md"] and len(ops.notified) == 1


@pytest.mark.parametrize(
    "launches",
    [(_failed("通信できない"), _failed("設定を読めない")), (_failed("通信できない"), _QUOTA)],
    ids=["other-reason", "quota"],
)
def test_launch_failures_mixed_with_other_reasons_are_told_once(
    tmp_path: pathlib.Path, ops: _Ops, launches: tuple[supervisor_records.Launch, ...]
) -> None:
    _fail_launches(ops, *launches)
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    at = _run(supervisor, NOW, 12 * _HOUR, 300)
    assert len(ops.notified) == 1 and not ops.closed
    ops.server_start = None
    _run(supervisor, at, _HOUR)
    assert supervisor.state.orchestrator is not None and ops.closed == ["question-1.md"]


def test_a_launch_question_stays_open_while_waiting_for_quota(tmp_path: pathlib.Path, ops: _Ops) -> None:
    _fail_launches(ops, _failed("通信できない"))
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    at = _run(supervisor, NOW, 2 * _HOUR)
    for engine, connection in itertools.product(_ENGINES, ("subscription", "payg")):
        ops.reject(engine, at + 8 * _HOUR, connection, at=at)
    before = len(ops.launches)
    at = _run(supervisor, at, 5 * _HOUR)
    assert len(ops.launches) == before and len(ops.notified) == 1 and not ops.closed
    ops.stops.clear()
    ops.server_start = None
    _run(supervisor, at, _HOUR)
    assert supervisor.state.orchestrator is not None and ops.closed == ["question-1.md"]


def test_only_quota_refusals_are_not_told(tmp_path: pathlib.Path, ops: _Ops) -> None:
    _fail_launches(ops, _QUOTA)
    _run(sv.Supervisor(tmp_path / "supervisor", ops), NOW, 12 * _HOUR, 300)
    assert not ops.notified


def test_a_quota_stop_between_repeated_stops_is_not_a_recovery(tmp_path: pathlib.Path, ops: _Ops) -> None:
    supervisor, _ = _started(tmp_path, ops)
    at = NOW + 30
    limit = quota_failure.Failure(quota_failure.USAGE_LIMIT, waits=True, engine="claude")
    for _round in range(3):
        for _stop in range(sv.FAILURE_LIMIT):
            ops.status[str(supervisor.state.orchestrator)] = "failed"
            supervisor.step(at, "gen-1")
            at += 60
        assert supervisor.state.failure_pause_until is not None
        at = supervisor.state.failure_pause_until + 1
        supervisor.step(at, "gen-1")
        orchestrator = str(supervisor.state.orchestrator)
        ops.status[orchestrator], ops.quota[orchestrator] = "failed", limit
        at = _run(supervisor, at + 60, _HOUR)
    assert len(ops.notified) == 1 and not ops.closed
    at = _run(supervisor, at, 4 * _HOUR)
    assert ops.closed == ["question-1.md"], "止まらずに動き続ければ閉じる"


def test_a_withdrawal_that_keeps_failing_is_told(tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch) -> None:
    ops.launch_results["orchestrator:0"] = "pending"
    monkeypatch.setattr(ops, "withdraw", _raise(lambda: OSError("担当のDBへ書き込めない")))
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    _run(supervisor, NOW, 2 * _HOUR)
    assert len(ops.notified) == 1 and set(ops.launches) == {"orchestrator:0"}
    assert supervisor.retries_at_check_interval()


def test_an_undelivered_audit_note_does_not_hide_a_launch_failure(tmp_path: pathlib.Path, ops: _Ops) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)

    def start(key: str, _arguments: supervisor_records.LaunchArguments) -> supervisor_records.Launch:
        if key.startswith("audit:"):
            raise OSError("監査役の受付を照会できない")
        return _failed("起動できない")

    ops.server_start = start
    at = _run(supervisor, NOW + 30, supervisor_records.AUDIT_INTERVAL_SECONDS + supervisor_records.FAILURE_NOTICE_SECONDS + 60)
    assert not ops.notified and "audit_query" in supervisor.state.failure_streaks
    ops.status[orchestrator] = "failed"
    _run(supervisor, at, 2 * _HOUR)
    assert any("オーケストレーターの起動に失敗" in title for title in ops.notified)


def test_an_unreadable_setting_for_the_vacancy_does_not_block_messages(
    tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    monkeypatch.setattr(ops, "vacancy", _raise(lambda: ActionableError("設定を読めない", next_action="設定を直す")))
    for index in range(40):
        ops.end(f"worker-{index}")
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + 60 * (index + 1), "gen-1")
        assert f"worker-{index}" in ops.sent[-1][1]
    assert len(ops.notified) == 1 and "空き" in ops.notified[0]


@pytest.mark.parametrize("minutes", [45, 90])
def test_a_vacancy_question_stays_open_while_a_long_turn_defers_the_check(
    tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch, minutes: int
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    with monkeypatch.context() as patch:
        patch.setattr(ops, "vacancy", _raise(lambda: ActionableError("設定を読めない", next_action="設定を直す")))
        at = NOW + 60
        for status, length in (("completed", 40), ("running", minutes), ("completed", 40)):
            ops.status[orchestrator] = status
            at = _run(supervisor, at, length * 60)
        assert len(ops.notified) == 1 and not ops.closed
        ops.status[orchestrator] = "running"
        at = _run(supervisor, at, 60)
    at = _run(supervisor, at, minutes * 60)
    assert not ops.closed, "直ったかは、次に確かめるまで分からない"
    ops.status[orchestrator] = "completed"
    _run(supervisor, at, 300)
    assert ops.closed == ["question-1.md"] and len(ops.notified) == 1


def test_a_vacancy_question_does_not_hide_a_failure_that_stops_the_loop(
    tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    monkeypatch.setattr(ops, "vacancy", _raise(lambda: OSError("設定を読めない")))
    ops.status[orchestrator] = "completed"
    at = _run(supervisor, NOW + 60, 2000)
    assert len(ops.notified) == 1
    monkeypatch.setattr(ops, "info", lambda _session: sv.SessionInfo(sv.UNREACHABLE))
    _run(supervisor, at, supervisor_records.FAILURE_NOTICE_SECONDS)
    assert len(ops.notified) == 2 and "オーケストレーターの照会" in ops.notified[1]


def test_a_withdrawal_question_stays_open_while_only_the_query_fails(
    tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops.launch_results["orchestrator:0"] = "pending"
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    with monkeypatch.context() as patch:
        patch.setattr(ops, "withdraw", _raise(lambda: OSError("担当のDBへ書き込めない")))
        at = _run(supervisor, NOW, _HOUR)
        assert len(ops.notified) == 1
        patch.setattr(ops, "start", _raise(lambda: OSError("担当のDBを読めない")))
        at = _run(supervisor, at, 3 * _HOUR)
        assert not ops.closed
    _run(supervisor, at, 300)
    assert "question-1.md" in ops.closed and not supervisor.state.recovered_failures
    assert not {"launch_query", "launch_withdraw"} & supervisor.state.failure_streaks.keys()


def test_replacing_the_orchestrator_closes_the_questions_about_the_old_one(tmp_path: pathlib.Path, ops: _Ops) -> None:
    supervisor, _ = _started(tmp_path, ops)
    for key in ("info", "send"):
        for at in (NOW, NOW + supervisor_records.FAILURE_NOTICE_SECONDS):
            supervisor._failure_continues(at, key, "OSError", "担当のDBを読めない")
        supervisor.state.failure_streaks[key]["notified"] = False
    opened = [f"question-{index + 1}.md" for index in range(len(ops.notified))]
    supervisor.state.pending_handoff = {"predecessor": str(supervisor.state.orchestrator), "reason": "交代", "note": ""}
    supervisor.step(NOW + 2 * _HOUR, "gen-1")
    assert opened and sorted(map(str, ops.closed)) == opened and not supervisor.state.failure_streaks


def test_a_resumed_predecessor_closes_the_questions_about_the_replacement(tmp_path: pathlib.Path, ops: _Ops) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    for at in (NOW, NOW + supervisor_records.FAILURE_NOTICE_SECONDS):
        supervisor._failure_continues(at, "launch", "通信できない")
    supervisor.state.pending_handoff = {"predecessor": orchestrator, "reason": "利用上限", "note": "", "kind": sv.HANDOFF_USAGE}
    supervisor.step(NOW + 2 * _HOUR, "gen-1")
    assert supervisor.state.pending_handoff is None and supervisor.state.orchestrator == orchestrator
    assert ops.closed == ["question-1.md"]


def test_an_idle_check_is_not_a_proof_that_the_state_can_be_written(
    tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, _ = _started(tmp_path, ops)
    monkeypatch.setattr(sv, "atomic_write", _raise(lambda: OSError(errno.ENOSPC, "No space left on device")))
    monkeypatch.setattr(supervisor, "_step", lambda _now, _distribution: "continue")
    supervisor._outage_continues(NOW + 60, OSError("書けない"))
    _run(supervisor, NOW + 120, 2 * _HOUR)
    assert len(ops.notified) == 1 and "No space left" in ops.causes[0] and not ops.closed


@pytest.mark.parametrize("key", ["send", "state"])
def test_a_question_is_saved_again_with_the_same_text(
    tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    supervisor, _ = _started(tmp_path, ops)
    asked: list[tuple[str, str, Any]] = []

    def refuse(proposal: str, title: str, *, context: Any = None) -> str:
        asked.append((proposal, title, dict(context)))
        raise OSError("保存した後のコミットに失敗した")

    monkeypatch.setattr(ops, "open_failure", refuse)
    for index in range(4):
        at = NOW + index * supervisor_records.FAILURE_NOTICE_SECONDS
        if key == "state":
            supervisor._outage_continues(at, OSError(f"理由{index}"))
        else:
            supervisor._failure_continues(at, key, "OSError", f"理由{index}")
    assert len(asked) == 3 and asked[0] == asked[1] == asked[2]


def test_an_item_of_another_version_does_not_block_the_rest(tmp_path: pathlib.Path, ops: _Ops) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    item: Any = {"id": "periodic-old", "periodic": "removed-job", "body": "/tmp/result.md"}
    supervisor.state.pending.append(item)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 700, "gen-1")
    assert "worker-a" in ops.sent[0][1]
    assert "periodic-old" in ops.sent[0][1] and "/tmp/result.md" in ops.sent[0][1]


@pytest.mark.parametrize("limited", [False, True])
def test_a_crash_after_the_first_save_judges_the_same_stop_once(
    tmp_path: pathlib.Path, ops: _Ops, monkeypatch: pytest.MonkeyPatch, limited: bool
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "failed"
    if limited:
        limit = quota_failure.Failure(quota_failure.USAGE_LIMIT, waits=True, engine="claude")
        supervisor.state.quota_seen[orchestrator] = dict(limit.public())
        supervisor._save()
    save = supervisor._save

    def crash() -> NoReturn:
        save()
        raise SystemExit

    with monkeypatch.context() as patch, pytest.raises(SystemExit):
        patch.setattr(supervisor, "_save", crash)
        supervisor.step(NOW + 30, "gen-1")
    supervisor = sv.Supervisor(supervisor.directory, ops)
    supervisor.step(NOW + 60, "gen-1")
    assert len(supervisor.state.failures) == (0 if limited else 1)
