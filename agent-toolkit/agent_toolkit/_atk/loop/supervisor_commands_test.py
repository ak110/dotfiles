"""定期の仕事のコマンドを、スーパーバイザーが動かし、記録し、判断が要る時だけ渡すことの試験。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk.loop import drain, glatasks_request, periodic, supervisor_commands
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_records import (
    CommandResult,
    CommandState,
    Delivery,
    PendingItem,
)
from agent_toolkit._atk.loop.supervisor_test import NOW, Crash, FakeOps, _ops, _started  # noqa: F401

_COMMANDS = [job for job in periodic.JOBS if job.command]
_DUE = NOW + periodic.INTERVAL_SECONDS
_TIMEOUT = supervisor_commands.COMMAND_TIMEOUT_SECONDS


def _done(tmp_path: pathlib.Path) -> dict[str, float]:
    return periodic.read(tmp_path / "supervisor")


def _started_keys(ops: FakeOps, key: str) -> list[float]:
    return [since for started, since in ops.commands if started == key]


@pytest.mark.parametrize("job", _COMMANDS, ids=lambda job: job.key)
def test_a_command_without_anything_to_judge_never_wakes_the_orchestrator(
    tmp_path: pathlib.Path, ops: FakeOps, job: periodic.Job
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    due = NOW + job.interval
    supervisor.step(due - 1, "gen-1")
    ops.commands.clear()
    periodic.record(tmp_path / "supervisor", orchestrator, ["efficiency"], at=due)
    periodic.record_command(tmp_path / "supervisor", job.key, NOW)
    supervisor.step(due, "gen-1")
    assert _started_keys(ops, job.key) == [NOW], "期日に1回だけ動かし、前回の実施の時刻を渡す"
    supervisor.step(due + 30, "gen-1")
    assert _done(tmp_path)[job.key] == due, "動かし始めた時刻で実施を記録する"
    supervisor.step(due + 30 + sv.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert not supervisor.state.pending
    assert all("定期: " not in text for _, text in ops.sent)


@pytest.mark.parametrize("job", _COMMANDS, ids=lambda job: job.key)
def test_a_command_result_to_judge_is_delivered_once_with_its_output(
    tmp_path: pathlib.Path, ops: FakeOps, job: periodic.Job
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    periodic.record(tmp_path / "supervisor", orchestrator, list(periodic.KEYS), at=NOW + job.interval)
    periodic.record_command(tmp_path / "supervisor", job.key, NOW)
    supervisor.state.last_wake_at = due = NOW + job.interval
    ops.results[job.key] = CommandResult(True, f"{job.key}の出力")
    supervisor.step(due, "gen-1")
    supervisor.step(due + 30, "gen-1")
    ops.status[orchestrator] = "completed"
    supervisor.step(due + 60, "gen-1")
    assert not ops.sent, "急がない結果は、期限まで他の契機を待つ"
    supervisor.step(due + 30 + sv.DELIVERY_DEADLINE_SECONDS, "gen-1")
    ((_, text),) = ops.sent
    assert text.count("定期: ") == 1 and f"{job.key}の出力" in text and "periodic-done" not in text
    ops.status[orchestrator] = "completed"
    supervisor.step(due + 60 + sv.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert len(ops.sent) == 1


def _round(supervisor: sv.Supervisor, ops: FakeOps, orchestrator: str, at: float) -> int:
    """公開待ちの点検を期日どおりに1回行い、オーケストレーターへ渡した数を返す。  pyfltr: allow-comment"""
    ops.status[orchestrator] = "completed"
    before = len(ops.sent)
    periodic.record(supervisor.directory, orchestrator, list(periodic.KEYS), at=at)
    periodic.record_command(supervisor.directory, "publication", at - periodic.INTERVAL_SECONDS)
    supervisor.step(at, "gen-1")
    supervisor.step(at + 30, "gen-1")
    ops.status[orchestrator] = "completed"
    supervisor.step(at + 30 + sv.DELIVERY_DEADLINE_SECONDS, "gen-1")
    return sum("公開待ちと放置されたレーンの点検" in text for _, text in ops.sent[before:])


def test_an_unchanged_publication_check_is_handed_over_once_until_it_changes_or_a_day_passes(
    tmp_path: pathlib.Path, ops: FakeOps
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    interval = periodic.INTERVAL_SECONDS
    first, second = CommandResult(True, "理由", subject="A"), CommandResult(True, "理由", subject="B")
    ops.results["publication"] = first
    assert _round(supervisor, ops, orchestrator, NOW + interval) == 1
    ops.results["publication"] = CommandResult(True, "判断を書き足した本文", subject="A")
    assert _round(supervisor, ops, orchestrator, NOW + 2 * interval) == 0
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    assert _round(supervisor, ops, orchestrator, NOW + 3 * interval) == 0, "再起動で渡し直した"
    ops.results["publication"] = second
    assert _round(supervisor, ops, orchestrator, NOW + 4 * interval) == 1, "変わった対象を渡さない"
    ops.results["publication"] = CommandResult(True, "照会の失敗")
    assert _round(supervisor, ops, orchestrator, NOW + 5 * interval) == 1, "失敗を渡さない"
    ops.results["publication"] = second
    assert _round(supervisor, ops, orchestrator, NOW + 6 * interval) == 0
    ops.results["publication"] = CommandResult(False, "")
    assert _round(supervisor, ops, orchestrator, NOW + 7 * interval) == 0
    ops.results["publication"] = second
    assert _round(supervisor, ops, orchestrator, NOW + 8 * interval) == 1, "いったん片付いた後の再発を渡さない"
    day = NOW + 8 * interval + supervisor_commands.REVIEW_SECONDS
    assert _round(supervisor, ops, orchestrator, day - interval) == 0
    assert _round(supervisor, ops, orchestrator, day) == 1, "見直しの期限に渡さない"


def test_a_registered_ci_failure_wakes_at_the_next_turn_boundary(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.results["alerts"] = CommandResult(True, "CI失敗のAWIを1件登録した", urgent=True)
    supervisor.step(_DUE, "gen-1")
    ops.status[orchestrator] = "completed"
    supervisor.step(_DUE + 30, "gen-1")
    assert len(ops.sent) == 1 and "CI失敗のAWIを1件登録した" in ops.sent[0][1]


def test_a_running_command_does_not_hold_the_other_items(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """コマンドが動いている間も点検は進み、上限を過ぎたら止めて失敗として1回渡す。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.results["queue"] = CommandState.RUNNING
    supervisor.step(_DUE, "gen-1")
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    supervisor.step(_DUE + _TIMEOUT - 1, "gen-1")
    assert len(ops.sent) == 1 and "worker-a" in ops.sent[0][1] and "キューの再判定" not in ops.sent[0][1]
    assert not ops.stopped_commands and len(_started_keys(ops, "queue")) == 1

    supervisor.step(_DUE + _TIMEOUT, "gen-1")
    assert len(ops.stopped_commands) == 1 and "queue" not in supervisor.state.periodic_runs
    (item,) = supervisor.state.pending
    assert item["body"] is not None
    assert item["periodic"] == "queue" and "打ち切った" in pathlib.Path(item["body"]).read_text(encoding="utf-8")


def test_a_lost_command_is_retried_once_and_then_reported(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _ = _started(tmp_path, ops)
    ops.results["queue"] = CommandState.LOST
    supervisor.step(_DUE, "gen-1")
    supervisor.step(_DUE + 30, "gen-1")
    assert len(_started_keys(ops, "queue")) == 2 and not supervisor.state.pending
    supervisor.step(_DUE + 60, "gen-1")
    assert [item["periodic"] for item in supervisor.state.pending] == ["queue"]
    assert len(_started_keys(ops, "queue")) == 2 and "queue" in _done(tmp_path)


def test_a_command_that_cannot_start_is_reported(tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor, _ = _started(tmp_path, ops)

    def refuse(_ident: str, _key: str, _since: float) -> None:
        raise OSError("起動できない")

    monkeypatch.setattr(ops, "start_command", refuse)
    supervisor.step(_DUE, "gen-1")
    half_hourly = [job.key for job in _COMMANDS if job.interval == periodic.INTERVAL_SECONDS]
    assert [item["periodic"] for item in supervisor.state.pending] == half_hourly
    assert supervisor.state.failure_streaks == {}, "点検は続く"


def test_a_restarted_supervisor_receives_the_running_command(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """起動の直後に落ちても、起動し直した後は同じ実行の結果を受け取り、重ねて動かさない。  pyfltr: allow-comment"""
    supervisor, _ = _started(tmp_path, ops)
    ops.crash_after = "command"
    with pytest.raises(Crash):
        supervisor.step(_DUE, "gen-1")
    (key,) = {key for key, _ in ops.commands}
    ops.results[key] = CommandResult(True, "再起動の後の結果")
    restarted = sv.Supervisor(tmp_path / "supervisor", ops)
    restarted.step(_DUE + 30, "gen-1")
    assert len(_started_keys(ops, key)) == 1
    assert [item["periodic"] for item in restarted.state.pending] == [key]


def test_a_command_waits_until_its_previous_result_is_delivered(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.results["queue"] = CommandResult(True, "候補がある")
    ops.replies = ["refused"] * 3
    supervisor.step(_DUE, "gen-1")
    supervisor.step(_DUE + 30, "gen-1")
    supervisor.step(_DUE + periodic.INTERVAL_SECONDS, "gen-1")
    supervisor.step(_DUE + periodic.INTERVAL_SECONDS + 30, "gen-1")
    assert len(_started_keys(ops, "queue")) == 1 and len(_started_keys(ops, "alerts")) == 2
    ops.replies = []
    ops.status[orchestrator] = "completed"
    supervisor.step(_DUE + periodic.INTERVAL_SECONDS + 60, "gen-1")
    supervisor.step(_DUE + periodic.INTERVAL_SECONDS + 90, "gen-1")
    assert len(_started_keys(ops, "queue")) == 2


@pytest.mark.parametrize("still_unassigned", [True, False])
def test_threshold_triggers_one_fresh_recheck_even_with_routine_queue_waiting(
    tmp_path: pathlib.Path, ops: FakeOps, still_unassigned: bool
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ready = {"20261217-090000-001.md": "merge/a"}
    ops.results["queue"] = CommandResult(False, merge_wait={"at": _DUE, "entries": ready})
    supervisor.step(_DUE, "gen-1")
    supervisor.step(_DUE + 1, "gen-1")
    assert not supervisor.state.pending
    assert supervisor.state.merge_wait is not None
    boundary = _DUE + periodic.INTERVAL_SECONDS
    ops.results["queue"] = CommandResult(True, "通常のキュー再判定", merge_wait={"at": boundary, "entries": ready})
    supervisor.step(boundary, "gen-1")
    assert len(_started_keys(ops, "queue")) == 2
    restarted = sv.Supervisor(tmp_path / "supervisor", ops)
    assert restarted.state.merge_wait == supervisor.state.merge_wait, "再起動しても観測の起点が残る"

    after = boundary + 1
    restarted.step(after, "gen-1")
    assert len(_started_keys(ops, "queue")) == 3
    assert not [item for item in restarted.state.pending if item.get("merge_wait")]
    assert _done(tmp_path)["queue"] == boundary
    ops.results["queue"] = CommandResult(
        True, "再確認の通常出力", merge_wait={"at": after, "entries": ready if still_unassigned else {}}
    )
    reconnected = sv.Supervisor(tmp_path / "supervisor", ops)
    ops.status[orchestrator] = "running"
    reconnected.step(after + 1, "gen-1")
    assert len(ops.wakes) == int(still_unassigned) and not ops.stopped and ops.status[orchestrator] == "running"
    waiting = [item for item in reconnected.state.pending if item.get("periodic") == "queue"]
    if still_unassigned:
        # 溜まっていた急がない知らせも、同じ伝言に添える。  # pyfltr: allow-comment
        ((_, text),) = ops.sent
        assert not reconnected.state.pending and "通常のキュー再判定" in text
        assert "取り込み待ちの判断:" in text and "キュー再確認の結果" in text and "30分1秒" in text and "担当 None" not in text
    else:
        (routine,) = waiting
        assert not routine.get("urgent") and not ops.sent
    ops.status[orchestrator] = "completed"
    reconnected.step(after + 2, "gen-1")
    reconnected.step(after + 3, "gen-1")
    assert len(_started_keys(ops, "queue")) == 3 and len(ops.sent) == int(still_unassigned)
    assert _done(tmp_path)["queue"] == boundary


def test_a_gap_keeps_the_wait_and_confirms_it_before_the_notice(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ready = {"20261217-090000-001.md": "merge/a"}
    ops.results["queue"] = CommandResult(False, merge_wait={"at": _DUE, "entries": ready})
    supervisor.step(_DUE, "gen-1")
    supervisor.step(_DUE + 1, "gen-1")
    after = _DUE + 2 * periodic.INTERVAL_SECONDS + 5
    periodic.record_command(tmp_path / "supervisor", "queue", after - 1)
    ops.results["queue"] = CommandResult(False, merge_wait={"at": after, "entries": ready})
    supervisor.step(after, "gen-1")
    assert len(_started_keys(ops, "queue")) == 2
    assert not any(item.get("merge_wait") for item in supervisor.state.pending), "今のキューを確かめる前には知らせない"
    supervisor.step(after + 1, "gen-1")
    assert supervisor.state.merge_wait is not None
    (row,) = supervisor.state.merge_wait["entries"].values()
    assert row["since"] == _DUE and row["notified"]
    assert ops.status[orchestrator] == "running"


def test_failed_queries_keep_the_wait_without_repeating_the_recheck(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _orchestrator = _started(tmp_path, ops)
    ready = {"20261217-090000-001.md": "merge/a"}
    ops.results["queue"] = CommandResult(False, merge_wait={"at": _DUE, "entries": ready})
    supervisor.step(_DUE, "gen-1")
    supervisor.step(_DUE + 1, "gen-1")
    ops.results["queue"] = CommandResult(False, "WIキューのロックで照会を見送った")
    boundary = _DUE + periodic.INTERVAL_SECONDS
    for second in range(0, 600, 30):
        supervisor.step(boundary + second, "gen-1")
    assert len(_started_keys(ops, "queue")) == 2, "失敗が続く間に照会を繰り返さない"
    recovered = boundary + periodic.INTERVAL_SECONDS
    ops.results["queue"] = CommandResult(False, merge_wait={"at": recovered, "entries": ready})
    supervisor.step(recovered, "gen-1")
    supervisor.step(recovered + 1, "gen-1")
    assert supervisor.state.merge_wait is not None
    (row,) = supervisor.state.merge_wait["entries"].values()
    assert row["since"] == _DUE and row["notified"]


def test_a_lost_merge_recheck_uses_the_normal_bounded_retry(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _orchestrator = _started(tmp_path, ops)
    ready = {"20261217-090000-001.md": "merge/a"}
    ops.results["queue"] = CommandResult(False, merge_wait={"at": _DUE, "entries": ready})
    supervisor.step(_DUE, "gen-1")
    supervisor.step(_DUE + 1, "gen-1")
    boundary = _DUE + periodic.INTERVAL_SECONDS
    ops.results["queue"] = CommandResult(True, "未配送の定期", merge_wait={"at": boundary, "entries": ready})
    supervisor.step(boundary, "gen-1")
    supervisor.step(boundary + 1, "gen-1")
    ops.results["queue"] = CommandState.LOST
    supervisor.step(boundary + 2, "gen-1")
    assert len(_started_keys(ops, "queue")) == 4
    supervisor.step(boundary + 3, "gen-1")
    supervisor.step(boundary + 4, "gen-1")
    assert len(_started_keys(ops, "queue")) == 4
    assert supervisor.state.merge_wait is not None and supervisor.state.merge_wait.get("stale")
    assert _done(tmp_path)["queue"] == boundary
    (item,) = [item for item in supervisor.state.pending if item.get("periodic") == "queue"]
    assert item["body"] is not None
    assert "未配送の定期" in pathlib.Path(item["body"]).read_text(encoding="utf-8")
    assert not any(item.get("merge_wait") for item in supervisor.state.pending)


def test_a_stop_request_takes_precedence_over_expedited_merge_recheck(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ready = {"20261217-090000-001.md": "merge/a"}
    ops.results["queue"] = CommandResult(False, merge_wait={"at": _DUE, "entries": ready})
    supervisor.step(_DUE, "gen-1")
    supervisor.step(_DUE + 1, "gen-1")
    boundary = _DUE + periodic.INTERVAL_SECONDS
    periodic.record_command(tmp_path / "supervisor", "queue", boundary)
    ops.status[orchestrator] = "completed"
    (tmp_path / "supervisor" / "stop.json").write_text("{}", encoding="utf-8")
    assert supervisor.step(boundary + 1, "gen-1") == "stop"
    assert len(_started_keys(ops, "queue")) == 1
    assert not any(item.get("merge_wait") for item in supervisor.state.pending)


@pytest.mark.parametrize("blocker", ["stop", "handoff"])
def test_in_turn_merge_notice_respects_the_existing_delivery_boundary(
    tmp_path: pathlib.Path, ops: FakeOps, blocker: str
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    directory = tmp_path / "supervisor"
    body = directory / "merge-notice.md"
    body.write_text("30分を超えた取り込み待ち", encoding="utf-8")
    supervisor.state.pending.append({"id": "merge-wait-test", "merge_wait": True, "body": str(body)})
    ops.status[orchestrator] = "running"
    if blocker == "stop":
        (directory / "stop.json").write_text("{}", encoding="utf-8")
    else:
        (directory / "handoff.json").write_text(f'{{"session_id": "{orchestrator}"}}', encoding="utf-8")

    supervisor.step(NOW + 1, "gen-1")
    assert not ops.wakes and not ops.stopped
    assert any(item.get("merge_wait") for item in supervisor.state.pending)


@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize("crashed_before_saving", [True, False])
def test_merge_notice_survives_a_crash_around_the_delivery(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, running: bool, crashed_before_saving: bool
) -> None:
    """伝言を担当のDBへ足す前と後のどちらで落ちても、溜まった知らせと一緒に1回だけ届く。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    directory = tmp_path / "supervisor"
    merge_body, ordinary_body = directory / "merge-notice.md", directory / "regular-notice.md"
    merge_body.write_text("最新の未割当マージ対象", encoding="utf-8")
    ordinary_body.write_text("従来の定期通知", encoding="utf-8")
    notices: list[PendingItem] = [
        {"id": "merge-wait-mixed", "merge_wait": True, "body": str(merge_body)},
        {"id": "periodic-old", "periodic": "queue", "body": str(ordinary_body), "queued_at": NOW},
    ]
    supervisor.state.pending.extend(notices)
    ops.status[orchestrator] = "running" if running else "completed"
    if crashed_before_saving:

        def crash(*_args: object) -> Delivery:
            raise Crash

        with monkeypatch.context() as patch, pytest.raises(Crash):
            patch.setattr(ops, "deliver", crash)
            supervisor.step(NOW + 1, "gen-1")
    else:
        ops.crash_after = "deliver"
        with pytest.raises(Crash):
            supervisor.step(NOW + 1, "gen-1")

    restarted = sv.Supervisor(directory, ops)
    ((ident, attempt),) = restarted.state.wake_attempts.items()
    assert attempt["items"] == ["merge-wait-mixed", "periodic-old"]
    restarted.step(NOW + 2, "gen-1")
    restarted.step(NOW + 3, "gen-1")
    ((session, sent_ident, text),) = ops.wakes
    assert (session, sent_ident, text) == (orchestrator, ident, attempt["text"])
    assert "取り込み待ちの判断:" in text and "従来の定期通知" in text
    assert not restarted.state.wake_attempts and not restarted.state.pending and not ops.stopped


def test_one_lost_command_recovers_after_restart(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _ = _started(tmp_path, ops)
    supervisor.step(_DUE, "gen-1")
    ops.results["queue"] = CommandState.LOST
    restarted = sv.Supervisor(tmp_path / "supervisor", ops)
    restarted.step(_DUE + 30, "gen-1")
    ops.results["queue"] = CommandResult(False, "再試行成功")
    restarted.step(_DUE + 60, "gen-1")
    assert len(_started_keys(ops, "queue")) == 2
    assert "queue" in _done(tmp_path) and not restarted.state.pending


def _request(tmp_path: pathlib.Path, at: float) -> pathlib.Path:
    directory = tmp_path / "supervisor"
    glatasks_request.write(directory, glatasks_request.Request(at, "未完了タスクが1件ある"))
    return directory / glatasks_request.FILE


def test_a_requested_glatasks_round_wakes_at_the_turn_boundary_and_moves_the_next_round(
    tmp_path: pathlib.Path, ops: FakeOps
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    at = NOW + 60
    path = _request(tmp_path, at)
    ops.status[orchestrator] = "completed"
    supervisor.step(at + 30, "gen-1")
    ((_, text),) = ops.sent
    assert "未完了タスクが1件ある" in text and not path.exists() and _done(tmp_path)["glatasks"] == at
    interval = next(job.interval for job in periodic.JOBS if job.key == "glatasks")
    supervisor.step(at + interval - 1, "gen-1")
    assert not _started_keys(ops, "glatasks")
    supervisor.step(at + interval, "gen-1")
    assert _started_keys(ops, "glatasks") == [at]


@pytest.mark.parametrize("found", [False, True])
def test_a_request_during_the_periodic_round_is_not_delivered_twice(tmp_path: pathlib.Path, ops: FakeOps, found: bool) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    periodic.record_command(tmp_path / "supervisor", "glatasks", NOW - 24 * 3600)
    ops.results["glatasks"] = CommandState.RUNNING
    supervisor.step(NOW + 60, "gen-1")
    path = _request(tmp_path, NOW + 70)
    supervisor.step(NOW + 90, "gen-1")
    assert path.exists() and not supervisor.state.pending
    ops.results["glatasks"] = CommandResult(found, "定期の結果")
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 120, "gen-1")
    supervisor.step(NOW + 150, "gen-1")
    ((_, text),) = ops.sent
    assert text.count("GLATasksのタスク取り込み") == 1 and not path.exists()


def test_a_request_survives_a_crash_without_being_repeated(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    path = _request(tmp_path, NOW + 10)

    def crash(_directory: pathlib.Path) -> None:
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(glatasks_request, "remove", crash)
        with pytest.raises(Crash):
            supervisor.step(NOW + 30, "gen-1")
    assert path.exists()
    restarted = sv.Supervisor(tmp_path / "supervisor", ops)
    ops.status[orchestrator] = "completed"
    restarted.step(NOW + 60, "gen-1")
    assert len(ops.sent) == 1 and not path.exists() and not restarted.state.pending


def test_a_draining_place_drops_the_request_without_recording_it(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _ = _started(tmp_path, ops)
    path = _request(tmp_path, NOW + 10)
    drain.request(tmp_path / "supervisor", NOW + 20, ())
    supervisor.step(NOW + 30, "gen-1")
    assert not path.exists() and "glatasks" not in _done(tmp_path)
    assert all(item.get("periodic") != "glatasks" for item in supervisor.state.pending)
