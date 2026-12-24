from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk import place
from agent_toolkit._atk.loop import message_box, periodic, supervisor_drain
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_records import Launch, Remains
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps, _ids, _started
from agent_toolkit._atk.loop_state import drain
from agent_toolkit._common import quota_failure
from agent_toolkit._testing.message_box_support import boxed, put

_BUSY = Remains(1, ("動いている担当: レーン",), ("処理中のWI: a.md",))
_IDLE = Remains(0)


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


def _draining(tmp_path: pathlib.Path, ops: FakeOps, remains: Remains = _BUSY) -> tuple[sv.Supervisor, str]:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.remains = remains
    assert drain.request(supervisor.directory, NOW + 1, {"a.md"})
    return supervisor, orchestrator


def test_drain_finishes_the_running_work_and_then_stops(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _draining(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    assert supervisor.step(NOW + 10, "gen-1") == "continue"
    (told,) = ops.sent
    assert "終了待ちにした" in told[1] and "未着手のWIに着手しない" in told[1]
    assert "## 終了待ち" in (supervisor.directory / "contract.md").read_text(encoding="utf-8")

    ops.status[orchestrator] = "completed"
    ops.end("worker")
    ops.remains = _IDLE
    assert supervisor.step(NOW + 100, "gen-1") == "continue", "担当の結果を届けてから止まる"
    assert "worker" in ops.sent[-1][1] and len(ops.sent) == 2
    assert supervisor.step(NOW + 200, "gen-1") == "continue", "turnの途中では止まらない"

    ops.status[orchestrator] = "completed"
    assert supervisor.step(NOW + 300, "gen-1") == "stop"
    assert ops.disabled == [[]], "サービスの無効化は、オーケストレーターを止める前に行う"
    assert ops.stopped == [orchestrator]
    assert drain.read(supervisor.directory) is None
    assert supervisor.state.orchestrator is None and supervisor.state.drain is None
    assert "## 終了待ち" not in (supervisor.directory / "contract.md").read_text(encoding="utf-8")

    resumed = sv.Supervisor(supervisor.directory, ops)
    resumed.step(NOW + 400, "gen-1")
    assert resumed.state.orchestrator not in (None, orchestrator), "次の起動は通常の巡回を始める"
    assert "## 終了待ち" not in ops.contracts[-1]


def test_drain_does_not_stop_while_the_remaining_work_is_unknown(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _draining(tmp_path, ops, Remains(None, ("担当を照会できない（終了1）",)))
    for at in (10, 100, 5000):
        ops.status[orchestrator] = "completed"
        assert supervisor.step(NOW + at, "gen-1") == "continue"
    assert supervisor.state.drain is not None and supervisor.state.drain["working"] == ["担当を照会できない（終了1）"]
    assert not any("妨げる" in text for _, text in ops.sent), "オーケストレーターの判断が要る残りがなければ起こさない"


def test_work_that_appears_at_the_last_check_keeps_the_place_running(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _draining(tmp_path, ops, _IDLE)
    supervisor.step(NOW + 10, "gen-1")
    ops.status[orchestrator] = "completed"
    ops.remains = _BUSY
    assert supervisor.step(NOW + 40, "gen-1") == "continue", "止まる直前に照会し直す"
    assert drain.read(supervisor.directory) is not None and not ops.disabled


def test_end_that_arrives_during_the_last_check_is_ingested_first(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator = _draining(tmp_path, ops, _IDLE)
    ops.status[orchestrator] = "completed"

    def remains() -> Remains:
        ops.end("late")
        monkeypatch.undo()
        return _IDLE

    monkeypatch.setattr(ops, "drain_remains", remains)
    assert supervisor.step(NOW + 10, "gen-1") == "continue"
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert any("late" in text for _, text in ops.sent)


def test_drain_starts_no_new_work(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _draining(tmp_path, ops)
    before = list(ops.launches)
    for hour in range(1, 26):
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + hour * 3600, "gen-1")
    new = {job.key for job in periodic.JOBS if job.new_work}
    ran = {key for key, _ in ops.commands}
    assert ran == {job.key for job in periodic.JOBS if job.command} - new
    assert ops.launches == before, "監査役も起動しない"
    assert not any("効率の点検" in text for _, text in ops.sent)


def test_unconfirmed_audit_is_settled_without_a_new_launch(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _draining(tmp_path, ops, _IDLE)
    supervisor.state.audit_launching = True
    supervisor.state.audit_started_at = NOW
    supervisor.state.audit_abandoned = {"audit:9": NOW}
    supervisor.state.abandoned = {"orchestrator:9": NOW}
    before = list(ops.launches)
    ops.status[orchestrator] = "completed"
    assert supervisor.step(NOW + 10, "gen-1") == "stop", "受付に記録のない起動は、待たずに失敗とする"
    assert ops.launches == before


def test_audit_refused_as_full_is_not_a_failure_of_the_drain(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    supervisor.state.audit_launching = True
    supervisor.state.audit_started_at = NOW
    supervisor._save()
    with monkeypatch.context() as patch:
        patch.setattr(ops, "start", lambda _key, _arguments: Launch("full"))
        supervisor.step(NOW + 10, "gen-1")
    assert supervisor.state.audit_launching, "満員の間は、次の点検で頼み直す"
    supervisor = sv.Supervisor(supervisor.directory, ops)
    ops.remains = _IDLE
    assert drain.request(supervisor.directory, NOW + 11, set())
    ops.status[orchestrator] = "completed"
    capsys.readouterr()
    assert supervisor.step(NOW + 20, "gen-1") == "stop"
    assert supervisor.state.audit_failure_count == 0 and "WARNING" not in capsys.readouterr().out


def test_audit_accepted_after_a_full_refusal_is_not_forgotten_by_the_drain(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, _ = _started(tmp_path, ops)
    supervisor.state.audit_launching = True
    supervisor.state.audit_started_at = NOW

    def lost(_key: str, _arguments: object) -> Launch:
        raise ValueError("起動の記録を照会できない")

    with monkeypatch.context() as patch:
        patch.setattr(ops, "start", lambda _key, _arguments: Launch("full"))
        supervisor.step(NOW + 10, "gen-1")
        patch.setattr(ops, "start", lost)
        supervisor.step(NOW + 20, "gen-1")
    supervisor = sv.Supervisor(supervisor.directory, ops)
    monkeypatch.setattr(ops, "launch_status", lambda _key: Launch("started", "audit-accepted"))
    assert drain.request(supervisor.directory, NOW + 21, set())
    supervisor.step(NOW + 30, "gen-1")
    assert supervisor.state.audit_session == "audit-accepted"


def test_items_left_without_a_worker_wake_the_orchestrator_hourly(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _draining(tmp_path, ops, Remains(0, (), ("処理中のWI: a.md",)))
    reminders = []
    for step in range(1, 260):
        ops.status[orchestrator] = "completed"
        sent = len(ops.sent)
        supervisor.step(NOW + step * 30, "gen-1")
        reminders += [step * 30 for _, text in ops.sent[sent:] if "処理中のWI: a.md" in text]
    assert reminders == [570, 4170, 7770]


def test_resume_returns_to_the_normal_round(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _draining(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert drain.resume(supervisor.directory, running=True) is drain.Resumed.DONE
    ops.status[orchestrator] = "completed"
    ops.remains = _IDLE
    assert supervisor.step(NOW + 20, "gen-1") == "continue"
    assert "終了待ちが解除された" in ops.sent[-1][1]
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 7200, "gen-1")
    assert "queue" in {key for key, _ in ops.commands}


def test_undelivered_drain_is_withdrawn_by_the_resume(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _ = _draining(tmp_path, ops)
    supervisor.step(NOW + 10, "gen-1")
    drain.resume(supervisor.directory, running=True)
    supervisor.step(NOW + 20, "gen-1")
    assert not supervisor.state.pending, "伝えていない終了待ちは、解除も伝えない"


def test_restart_and_rotation_keep_the_drain(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _draining(tmp_path, ops)
    supervisor.step(NOW + 10, "gen-1")
    restarted = sv.Supervisor(supervisor.directory, ops)
    ops.status[orchestrator] = "failed"
    restarted.step(NOW + 20, "gen-1")
    assert restarted.state.orchestrator != orchestrator
    assert "## 終了待ち" in ops.contracts[-1], "後任も終了待ちを引き継ぐ"
    assert restarted.state.drain is not None


@pytest.mark.parametrize("busy", [False, True])
def test_orchestrator_that_cannot_run_does_not_hold_an_empty_place(tmp_path: pathlib.Path, ops: FakeOps, busy: bool) -> None:
    supervisor, orchestrator = _draining(tmp_path, ops, _BUSY if busy else _IDLE)
    ops.status[orchestrator] = "failed"
    ops.quota[orchestrator] = quota_failure.Failure(quota_failure.USAGE_LIMIT, waits=True, engine="claude")
    before = list(ops.launches)
    assert supervisor.step(NOW + 10, "gen-1") == ("continue" if busy else "stop")
    assert ops.launches == before


def test_failure_to_disable_the_service_keeps_the_place_draining(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _draining(tmp_path, ops, _IDLE)
    ops.disable_failure = "終了1: 接続できない"
    ops.status[orchestrator] = "completed"
    assert supervisor.step(NOW + 10, "gen-1") == "continue"
    record = drain.read(supervisor.directory)
    assert record is not None and not record.stopping and not ops.stopped
    assert supervisor.state.drain is not None and "サービスを無効にできない" in supervisor.state.drain["working"][0]

    ops.disable_failure = None
    ops.status[orchestrator] = "completed"
    assert supervisor.step(NOW + 10 + supervisor_drain.CHECK_SECONDS, "gen-1") == "stop"


def test_plain_stop_ends_the_drain_at_once(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _draining(tmp_path, ops)
    supervisor.step(NOW + 10, "gen-1")
    (supervisor.directory / "stop.json").write_text("{}", encoding="utf-8")
    ops.status[orchestrator] = "completed"
    assert supervisor.step(NOW + 20, "gen-1") == "stop"
    assert drain.read(supervisor.directory) is None and not ops.disabled, "次の起動がすぐに終わらない"


def test_open_messages_stay_for_other_places(tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor, _, notes = boxed(tmp_path, ops, monkeypatch)
    drain.request(supervisor.directory, NOW + 1, ())
    ops.remains = _BUSY
    once = put(notes, "どこかで行う")
    here = str(place.current())
    kept = message_box.ident_of(message_box.post(notes, {"text": "続けて守る", "keep": True, "at": NOW}).stem, {})
    addressed = message_box.ident_of(message_box.post(notes, {"text": "この場所で行う", "to": here, "at": NOW}).stem, {})

    def queued() -> set[str]:
        return {item["id"] for item in supervisor.state.pending if "text" in item}

    supervisor.step(NOW + 100, "gen-1")
    assert queued() == {kept, addressed}
    assert not message_box.status(notes, once).delivered, "続けて動く場所が受け取れるよう、印を付けない"

    drain.resume(supervisor.directory, running=True)
    supervisor.step(NOW + 200, "gen-1")
    assert once in queued() | set(_ids(" ".join(text for _, text in ops.sent)))


def test_a_stopping_place_leaves_open_messages_for_other_places(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator, notes = boxed(tmp_path, ops, monkeypatch)
    ops.status[orchestrator] = "running"
    (supervisor.directory / "stop.json").write_text("{}", encoding="utf-8")
    message = put(notes, "どこかで行う")

    assert supervisor.step(NOW + 100, "gen-1") == "continue", "turnの途中では止まらない"
    assert not message_box.status(notes, message).delivered
    ops.status[orchestrator] = "completed"
    assert supervisor.step(NOW + 200, "gen-1") == "stop"
    assert not message_box.status(notes, message).delivered

    sv.Supervisor(supervisor.directory, ops, box=notes).step(NOW + 300, "gen-1")
    assert message in _ids(" ".join(text for _, text in ops.sent)), "動く場所がなければ、次の起動で届く"


def test_replacement_of_a_received_message_still_arrives(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, _, notes = boxed(tmp_path, ops, monkeypatch)
    first = put(notes, "前の指示")
    supervisor.step(NOW + 10, "gen-1")
    drain.request(supervisor.directory, NOW + 11, ())
    ops.remains = _BUSY
    message_box.post(notes, {"text": "直した指示", "replaces": first, "at": NOW}, target=first)
    supervisor.step(NOW + 100, "gen-1")
    assert [item["text"] for item in supervisor.state.pending if "text" in item] == ["直した指示"]
