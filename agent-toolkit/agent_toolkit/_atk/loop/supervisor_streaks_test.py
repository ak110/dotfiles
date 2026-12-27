from __future__ import annotations

import itertools
import json
import pathlib

import pytest

from agent_toolkit._atk import operations
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_inbox, supervisor_records, supervisor_streaks
from agent_toolkit._atk.loop.supervisor_test import NOW, FakeOps

LIMIT = supervisor_records.FAILURE_NOTICE_SECONDS


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


class _FailingAudits(FakeOps):
    def __init__(self, tmp_path: pathlib.Path) -> None:
        super().__init__(tmp_path)
        self.error: Exception | None = None

    def start(
        self, key: str, arguments: supervisor_records.LaunchArguments, replaces: str | None = None
    ) -> supervisor_records.Launch:
        if key.startswith("audit:") and self.error is not None:
            raise self.error
        return super().start(key, arguments, replaces)


def _started(tmp_path: pathlib.Path, ops: FakeOps) -> tuple[sv.Supervisor, str]:
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW, "gen-1")
    orchestrator = supervisor.state.orchestrator
    assert orchestrator is not None
    return supervisor, orchestrator


def _messages(supervisor: sv.Supervisor, ops: FakeOps) -> list[str]:
    pending = [str(item["note"]) for item in supervisor.state.pending if str(item["id"]).startswith("failure-")]
    sent = [line.split("）: ", 1)[-1] for _, body in ops.sent for line in body.splitlines() if "[failure-" in line]
    return [note.split("。", 1)[0] for note in sent + pending] + ops.notified


def _gone() -> Exception:
    return FileNotFoundError("発見記録の管理サービス世代が終了しました")


def test_audit_query_failing_for_the_same_reason_notifies_once_and_again_after_recovery(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ops = _FailingAudits(tmp_path)
    supervisor, _ = _started(tmp_path, ops)
    ops.error = _gone()
    first = NOW + supervisor_records.AUDIT_INTERVAL_SECONDS
    for offset in range(0, LIMIT, 30):
        supervisor.step(first + offset, "gen-1")
    assert not _messages(supervisor, ops), "上限の前は知らせない"
    capsys.readouterr()

    supervisor.step(first + LIMIT, "gen-1")
    assert _messages(supervisor, ops) == ["process-loopの監査役の起動照会が30分失敗し続けている"], (
        "例外の型名などの内部の識別子を題名に出さない"
    )
    assert "失敗し続けている" in capsys.readouterr().out, "ジャーナルにも残す"
    for offset in (30, 600, 3 * LIMIT):
        supervisor.step(first + LIMIT + offset, "gen-1")
    assert len(_messages(supervisor, ops)) == 1, "続く間は1回だけ"

    ops.error = None
    recovered = first + 4 * LIMIT + 30
    supervisor.step(recovered, "gen-1")
    assert not supervisor.state.failure_streaks, "照会できたら数え直す"

    ops.error = _gone()
    supervisor.state.audit_session = None
    supervisor.state.audit_launching = True
    for offset in (10, 10 + LIMIT):
        supervisor.step(recovered + offset, "gen-1")
    assert len(_messages(supervisor, ops)) == 2, "止まった後にまた続けば再び通知する"


@pytest.mark.parametrize("stage", ["journal", "_check_budget_wait", "_reconcile_failure_questions"])
def test_step_failure_opens_one_uwi_even_with_a_running_orchestrator(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    closed: list[str | None] = []

    def close(proposal: str, name: str | None) -> bool:
        closed.append(name)
        return True

    monkeypatch.setattr(ops, "close_failure", close)
    errors = itertools.cycle((OSError, ValueError))

    def broken(*_args: object) -> None:
        raise next(errors)("点検失敗")

    for index in range(2):
        first = NOW + 30 + index * 1900
        with monkeypatch.context() as patch:
            patch.setattr(ops if stage == "journal" else sv.Supervisor, stage, broken)
            for offset in (0, 1799):
                supervisor.step(first + offset, "gen-1")
            assert len(ops.notified) == index
            supervisor = sv.Supervisor(supervisor.directory, ops)
            supervisor.step(first + 1800, "gen-1")
            assert supervisor.state.orchestrator == orchestrator and len(ops.notified) == index + 1
            supervisor = sv.Supervisor(supervisor.directory, ops)
            supervisor.step(first + 1830, "gen-1")
            assert len(ops.notified) == index + 1 and not supervisor.state.pending
            assert len(closed) == index
        supervisor.step(first + 1860, "gen-1")
        assert len(closed) == index + 1


def test_a_different_reason_restarts_the_count(tmp_path: pathlib.Path) -> None:
    ops = _FailingAudits(tmp_path)
    supervisor, _ = _started(tmp_path, ops)
    first = NOW + supervisor_records.AUDIT_INTERVAL_SECONDS
    ops.error = _gone()
    supervisor.step(first, "gen-1")
    ops.error = ValueError("起動の記録を照会できない")
    supervisor.step(first + LIMIT - 30, "gen-1")
    supervisor.step(first + LIMIT, "gen-1")
    assert not _messages(supervisor, ops), "理由が変われば、変わった時から数える"
    supervisor.step(first + 2 * LIMIT - 30, "gen-1")
    assert len(_messages(supervisor, ops)) == 1


def test_an_unsaved_message_notifies_once_and_again_after_a_delivery(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    supervisor.step(NOW + 10, "gen-1")
    start = NOW + 10 + supervisor_records.DELIVERY_DEADLINE_SECONDS
    ops.replies = ["refused"] * 1000
    at = start
    while at <= start + LIMIT:
        supervisor.step(at, "gen-1")
        at += 60
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped
    assert len(_messages(supervisor, ops)) == 1 and "オーケストレーターへの送信" in _messages(supervisor, ops)[0]
    assert "OSError" not in _messages(supervisor, ops)[0], "照合用の内部の識別子を題名に出さない"
    for _ in range(5):
        supervisor.step(at, "gen-1")
        at += 60
    assert len(_messages(supervisor, ops)) == 1

    ops.replies = []
    supervisor.step(at, "gen-1")
    assert "send" not in supervisor.state.failure_streaks, "届いたら数え直す"

    ops.end("worker-b")
    supervisor.step(at + 1, "gen-1")
    ops.replies = ["refused"] * 1000
    again = at + 1 + supervisor_records.DELIVERY_DEADLINE_SECONDS
    end = again + LIMIT + 60
    while again <= end:
        supervisor.step(again, "gen-1")
        again += 60
    assert len(_messages(supervisor, ops)) == 2


def test_failures_of_other_operations_are_not_notified_while_one_is_notified(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    supervisor, _ = _started(tmp_path, FakeOps(tmp_path))
    ops = supervisor.ops
    assert isinstance(ops, FakeOps)
    operations = (("audit_query", "監査役の起動照会"), ("send", "オーケストレーターへの送信"))
    for at in (NOW, NOW + LIMIT, NOW + LIMIT + 60):
        for key, label in operations:
            supervisor._failure_continues(at, key, label, "FileNotFoundError")
    assert len(_messages(supervisor, ops)) == 1 and "監査役の起動照会" in _messages(supervisor, ops)[0]
    assert capsys.readouterr().out.count("失敗し続けている") == 2, "ジャーナルには両方を1回ずつ書く"

    supervisor._failure_ended("audit_query")
    supervisor._failure_continues(NOW + LIMIT + 120, "send", "オーケストレーターへの送信", "FileNotFoundError")
    assert len(_messages(supervisor, ops)) == 2 and "オーケストレーターへの送信" in _messages(supervisor, ops)[1], (
        "通知済みの失敗が止んでも続けば通知する"
    )
    assert "失敗し続けている" not in capsys.readouterr().out, "ジャーナルには書き直さない"


def test_a_failure_that_stopped_without_a_success_neither_suppresses_others_nor_lingers(tmp_path: pathlib.Path) -> None:
    supervisor, _ = _started(tmp_path, FakeOps(tmp_path))
    ops = supervisor.ops
    assert isinstance(ops, FakeOps)
    for at in (NOW, NOW + LIMIT):
        supervisor._failure_continues(at, "send", "オーケストレーターへの送信", "send_failed", show_reason=False)
    assert _messages(supervisor, ops) == ["process-loopのオーケストレーターへの送信が30分失敗し続けている"]

    later = NOW + LIMIT + supervisor_streaks.FAILURE_STALE_SECONDS + 1
    for at in (later, later + LIMIT):
        supervisor._failure_continues(at, "launch", "オーケストレーターの起動", "agy: agy CLI failed")
    assert (
        len(_messages(supervisor, ops)) == 2
        and _messages(supervisor, ops)[1]
        == "process-loopのオーケストレーターの起動が30分失敗し続けている（agy: agy CLI failed）"
    )
    assert not supervisor_streaks.alive(supervisor.state.failure_streaks["send"], later + LIMIT), "画面にも出さない"


def test_a_continuing_failure_is_saved_only_at_the_save_interval(tmp_path: pathlib.Path) -> None:
    supervisor, _ = _started(tmp_path, FakeOps(tmp_path))
    saves = []
    supervisor._save = lambda: saves.append(supervisor.state.failure_streaks["send"]["last"])  # type: ignore[method-assign]
    for offset in range(0, 600, 30):
        supervisor._failure_continues(NOW + offset, "send", "オーケストレーターへの送信", "send_failed", show_reason=False)
    assert saves == [NOW + offset for offset in range(0, 600, supervisor_streaks.SAVE_INTERVAL_SECONDS)]


def test_failures_written_to_the_journal_are_found_by_the_service_check(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    supervisor, _ = _started(tmp_path, ops)

    def broken(*_args: object, **_kwargs: object) -> object:
        raise ValueError("合成の失敗")

    def candidates(step: int) -> list[str]:
        lines = capsys.readouterr().out.splitlines()
        rows = [
            {"MESSAGE": line, "PRIORITY": "6", "__REALTIME_TIMESTAMP": str((1 + step * index) * 1_000_000)}
            for index, line in enumerate(lines)
        ]
        monkeypatch.setattr(operations, "_run", lambda _argv: "\n".join(map(json.dumps, rows)))
        return [row["cause"] for row in operations._candidates(operations._events("process-loop", [], 0, 1e9))]  # noqa: SLF001

    monkeypatch.setattr(supervisor_inbox.message_box, "available", lambda _box: True)
    monkeypatch.setattr(supervisor_inbox.message_box, "claim", broken)
    supervisor.box = tmp_path / "box"
    capsys.readouterr()
    for attempts, expected in ((1, 0), (3, 1)):
        for _ in range(attempts):
            supervisor._box_polled_at = None  # noqa: SLF001
            supervisor._claim_messages(NOW)  # noqa: SLF001
        assert len(candidates(3600)) == expected

    for at in (NOW, NOW + LIMIT):
        supervisor._failure_continues(at, "probe", "点検の試験", "OSError")  # noqa: SLF001
    (streak,) = candidates(3600)
    assert "失敗し続けている" in streak

    monkeypatch.setattr(supervisor, "_step", broken)
    supervisor.step(NOW + LIMIT + 30, "gen-1")
    (crash,) = candidates(3600)
    assert "点検が例外で終わった: ValueError: 合成の失敗" in crash
