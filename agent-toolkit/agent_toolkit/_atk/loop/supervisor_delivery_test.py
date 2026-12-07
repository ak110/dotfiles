"""スーパーバイザーが伝言の配送の失敗、利用上限、kill -9、負荷の告知を扱う振る舞い。  pyfltr: allow-comment

外部（agents_server）は`supervisor_test`の偽物の操作で置き換える。
"""

from __future__ import annotations

import datetime
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_inbox, supervisor_records
from agent_toolkit._atk.loop.supervisor_test import NOW, Crash, FakeOps, _ids, _started
from agent_toolkit._common import service_load


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


def test_usage_limit_failure_waits_for_the_reset_instead_of_rotating(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    resets = NOW + 3 * 3600
    ops.status[orchestrator] = "failed"
    ops.limits[orchestrator] = resets
    ops.end("worker-a")
    for offset in (10, 600, 3 * 3600 - 1):
        assert supervisor.step(NOW + offset, "gen-1") == "continue"
    assert ops.started == ["orchestrator:0"] and not ops.stopped, "解除まで後任を起動しない"
    assert not supervisor.state.failures, "利用上限の失敗は停止の回数に数えない"

    assert supervisor.step(resets, "gen-1") == "continue"
    successor = supervisor.state.orchestrator
    assert ops.stopped == [orchestrator] and successor not in (None, orchestrator)
    assert supervisor.state.orchestrators[-1]["reason"] == "利用上限の解除を待った後の再開"
    ops.status[successor] = "completed"
    supervisor.step(resets + 10, "gen-1")
    assert ops.sent[-1][0] == successor and "worker-a" in ops.sent[-1][1], "待つ間の項目は後任へ届く"


def test_usage_limit_without_a_reset_time_waits_the_default_interval_and_never_stops(
    tmp_path: pathlib.Path, ops: FakeOps
) -> None:
    supervisor, _ = _started(tmp_path, ops)
    now = NOW
    for _ in range(sv.FAILURE_LIMIT + 1):
        current = supervisor.state.orchestrator
        assert current is not None
        ops.status[current] = "failed"
        ops.limits[current] = None
        now += 10
        assert supervisor.step(now, "gen-1") == "continue"
        assert supervisor.state.orchestrator == current
        now += sv.USAGE_LIMIT_WAIT_SECONDS
        assert supervisor.step(now, "gen-1") == "continue"
        assert supervisor.state.orchestrator != current
    assert not ops.notified and not (tmp_path / "supervisor" / "stopped.json").exists()


def test_stop_request_is_honored_while_waiting_for_the_usage_limit(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "failed"
    ops.limits[orchestrator] = None
    supervisor.step(NOW + 10, "gen-1")
    (tmp_path / "supervisor" / "stop.json").write_text("{}", encoding="utf-8")
    assert supervisor.step(NOW + 20, "gen-1") == "stop"
    assert ops.started == ["orchestrator:0"]


_RESET = datetime.datetime(2027, 1, 15, 8, tzinfo=datetime.UTC).timestamp()


@pytest.mark.parametrize(
    ("shown", "expected"),
    [
        pytest.param(
            {
                "status": "failed",
                "error": {
                    "message": "Claude usage limit reached",
                    "apiErrorStatus": 429,
                    "usageLimit": {"type": "seven_day", "resetsAt": "2027-01-15T08:00:00+00:00"},
                },
            },
            (True, _RESET),
            id="claude-weekly",
        ),
        pytest.param({"status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded"}}, (True, None), id="codex"),
        pytest.param(
            {"status": "failed", "api_error": {"type": "usage_limit", "resets_at": "2027-01-15T08:00:00+00:00"}},
            (True, _RESET),
            id="api-error",
        ),
        pytest.param({"status": "failed", "error": {"message": "process exited 1"}}, (False, None), id="other"),
        pytest.param({"status": "failed"}, (False, None), id="no-error"),
    ],
)
def test_usage_limit_is_read_from_the_shown_session(shown: dict[str, Any], expected: tuple[bool, float | None]) -> None:
    assert supervisor_records.usage_limit(shown) == expected


def _restarted(tmp_path: pathlib.Path, ops: FakeOps, now: float) -> sv.Supervisor:
    """kill -9の後の起動し直し。状態はファイルから読み直す。  pyfltr: allow-comment"""
    again = sv.Supervisor(tmp_path / "supervisor", ops)
    again.step(now, "gen-1")
    return again


@pytest.mark.parametrize("reply", ["reply_handoff_required", "reply_ambiguous"])
def test_an_undeliverable_message_goes_to_the_successor(tmp_path: pathlib.Path, ops: FakeOps, reply: str) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    inbox = tmp_path / "supervisor" / "inbox"
    inbox.mkdir()
    (inbox / "1.json").write_text(json.dumps({"text": "lane-02を止めて"}), encoding="utf-8")
    ops.status[orchestrator] = "completed"
    ops.replies = [reply]
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent and ops.stopped == [orchestrator], "届かないオーケストレーターは交代させる"

    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator)
    ops.status[successor] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert [session for session, _ in ops.sent] == [successor]
    assert "worker-a" in ops.sent[0][1] and "lane-02を止めて" in ops.sent[0][1]


@pytest.mark.parametrize(("replies", "handoff_step"), [([None, None], 2), (["timeout", None], 2)])
def test_a_wake_whose_resume_never_starts_a_turn_goes_to_the_successor(
    tmp_path: pathlib.Path, ops: FakeOps, replies: list[str | None], handoff_step: int
) -> None:
    """再開が初期化で失敗すると、会話は前のturnの`completed`と開始時刻のまま残る。  pyfltr: allow-comment

    2026-12-07 14:08・14:15の再開の時間切れと同じ形。
    """
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.turn_started[orchestrator] = "turn-0"
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.replies = list(replies)
    now = NOW + 10
    supervisor.step(now, "gen-1")
    for _ in range(handoff_step - 1):
        assert supervisor.state.orchestrator == orchestrator, "1回目の未確定は同じ会話へ送り直す"
        now += 10
        supervisor.step(now, "gen-1")
    assert not ops.sent and supervisor.state.orchestrator == orchestrator and not ops.stopped
    assert supervisor.state.failures == []

    now += 10
    supervisor.step(now, "gen-1")
    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator) and ops.stopped == [orchestrator], "次の点検で後任を起動する"
    assert supervisor.state.failures == [now], "失敗に数える"
    assert supervisor.state.orchestrators[-1]["reason"].startswith("起こしの伝言で新しいturnが始まらなかった")

    ops.status[successor] = "completed"
    supervisor.step(now + 10, "gen-1")
    assert [session for session, _ in ops.sent] == [successor]
    assert "worker-a" in ops.sent[0][1], "未配送の伝言を後任へ届ける"


def test_an_unconfirmed_wake_that_started_a_turn_keeps_the_orchestrator(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.turn_started[orchestrator] = "turn-0"
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.replies = ["timeout"]
    supervisor.step(NOW + 10, "gen-1")
    ops.turn_started[orchestrator] = "turn-late"  # 未確定のまま届いて新しいturnが始まり、終わった  # pyfltr: allow-comment
    ops.end("worker-b")
    ops.replies = [None]
    supervisor.step(NOW + 20, "gen-1")
    supervisor.step(NOW + 30, "gen-1")
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped, "turnが始まった会話は交代させない"
    assert len(ops.sent) == 1 and "worker-b" in ops.sent[0][1]
    assert supervisor.state.wake_unconfirmed is None


def test_unconfirmed_wake_survives_restart(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.turn_started[orchestrator] = "turn-0"
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.replies = [None, None]
    supervisor.step(NOW + 10, "gen-1")
    again = sv.Supervisor(tmp_path / "supervisor", ops)
    again.step(NOW + 20, "gen-1")
    assert again.state.orchestrator == orchestrator and not ops.stopped, "1回目の未確定は再起動の後も数えて送り直す"
    again.step(NOW + 30, "gen-1")
    assert again.state.orchestrator not in (None, orchestrator) and ops.stopped == [orchestrator]


def test_a_crash_after_delivery_repeats_items_with_the_same_ids(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    inbox = tmp_path / "supervisor" / "inbox"
    inbox.mkdir()
    (inbox / "1.json").write_text(json.dumps({"text": "lane-02を止めて"}), encoding="utf-8")
    ops.status[orchestrator] = "completed"
    ops.crash_after = "send"
    with pytest.raises(Crash):
        supervisor.step(NOW + 10, "gen-1")

    ops.status[orchestrator] = "completed"
    _restarted(tmp_path, ops, NOW + 20)
    first, second = (_ids(text) for _, text in ops.sent)
    assert first == second == ["end-1", "msg-1"], "失わず、重複は同じIDで届くのでオーケストレーターが無視できる"


def test_a_crash_before_moving_the_inbox_file_keeps_one_item(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    inbox = tmp_path / "supervisor" / "inbox"
    inbox.mkdir()
    for name in ("1", "2"):
        (inbox / f"{name}.json").write_text(json.dumps({"text": f"指示{name}"}), encoding="utf-8")
    moved: list[str] = []

    def move(source: pathlib.Path, target: pathlib.Path) -> None:
        if moved:
            raise Crash("移動の途中")
        moved.append(source.name)
        source.rename(target)

    monkeypatch.setattr(supervisor_inbox.shutil, "move", move)
    with pytest.raises(Crash):
        supervisor.step(NOW + 5, "gen-1")
    monkeypatch.undo()

    ops.status[orchestrator] = "completed"
    _restarted(tmp_path, ops, NOW + 10)
    assert [_ids(text) for _, text in ops.sent] == [["msg-1", "msg-2"]]
    assert not list(inbox.glob("*.json"))


def test_items_accepted_before_a_crash_reach_the_successor_with_the_same_ids(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.crash_after = "send"
    with pytest.raises(Crash):
        supervisor.step(NOW + 10, "gen-1")
    (tmp_path / "supervisor" / "handoff.json").write_text(json.dumps({"session_id": orchestrator}), encoding="utf-8")

    ops.status[orchestrator] = "completed"
    again = _restarted(tmp_path, ops, NOW + 20)
    successor = again.state.orchestrator
    assert successor not in (None, orchestrator)
    ops.status[successor] = "completed"
    again.step(NOW + 30, "gen-1")
    assert [(session, _ids(text)) for session, text in ops.sent] == [
        (orchestrator, ["end-1"]),
        (successor, ["end-1"]),
    ], "前任が処理済みでも同じIDで届き、後任は引き継ぎの処理済みIDで無視できる"


def test_an_unknown_launch_times_out_and_a_late_orchestrator_is_stopped(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    ops.launch_results["orchestrator:0"] = "unknown"
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW, "gen-1")
    again = _restarted(tmp_path, ops, NOW + sv.LAUNCH_TIMEOUT_SECONDS - 1)
    assert again.state.orchestrator is None, "期限までは同じ要求を照会する"

    again.step(NOW + sv.LAUNCH_TIMEOUT_SECONDS, "gen-1")
    again.step(NOW + sv.LAUNCH_TIMEOUT_SECONDS + 1, "gen-1")
    current = again.state.orchestrator
    assert current is not None and ops.launches[-1] == "orchestrator:1"

    ops.launch_results["orchestrator:0"] = "late-orchestrator"
    ops.status["late-orchestrator"] = "running"
    again.step(NOW + sv.LAUNCH_TIMEOUT_SECONDS + 10, "gen-1")
    assert ops.stopped == ["late-orchestrator"] and again.state.orchestrator == current
    assert not again.state.abandoned


def test_a_failed_launch_is_retried_with_a_new_request(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    ops.launch_results["orchestrator:0"] = "failed"
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    assert supervisor.step(NOW, "gen-1") == "continue"
    assert supervisor.state.orchestrator is None

    again = _restarted(tmp_path, ops, NOW + 10)
    assert again.state.orchestrator is not None, "失敗が確定した要求は新しい要求IDで起動し直す"
    assert ops.launches == ["orchestrator:0", "orchestrator:1"]


def test_a_crash_while_rotating_keeps_the_handoff_request(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    note = tmp_path / "supervisor" / "handoffs" / f"{orchestrator}.md"
    (tmp_path / "supervisor" / "handoff.json").write_text(
        json.dumps({"session_id": orchestrator, "note": str(note)}), encoding="utf-8"
    )
    ops.status[orchestrator] = "completed"
    ops.crash_after = "start"
    with pytest.raises(Crash):
        supervisor.step(NOW + 10, "gen-1")

    again = _restarted(tmp_path, ops, NOW + 20)
    successor = again.state.orchestrator
    assert successor not in (None, orchestrator) and ops.stopped == [orchestrator]
    ops.status[successor] = "completed"
    again.step(NOW + 30, "gen-1")
    assert str(note) in ops.sent[-1][1], "後任へ引き継ぎの所在が届く"
    assert not (tmp_path / "supervisor" / "handoff.json").exists()


def test_worker_ends_survive_journal_compaction_during_a_long_turn(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    supervisor.step(NOW + 5, "gen-1")
    ops.compact()
    ops.end("worker-b")

    again = _restarted(tmp_path, ops, NOW + 6)
    ops.status[orchestrator] = "completed"
    again.step(NOW + 10, "gen-1")
    text = ops.sent[-1][1]
    assert "worker-a" in text and "worker-b" in text
    kept = [line.rsplit("本文 ", 1)[1] for line in text.splitlines() if "worker-a" in line]
    assert pathlib.Path(kept[0]).read_text(encoding="utf-8") == "worker-aの報告", "畳まれた後も本文を読める"


def test_lines_compacted_before_ingestion_are_reported(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    supervisor.step(NOW + 5, "gen-1")
    ops.end("worker-b")
    ops.end("worker-c")
    ops.entries = ops.entries[-1:]
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    text = ops.sent[-1][1]
    assert "1件を読めなかった" in text and "worker-c" in text


def test_a_crash_right_after_adoption_keeps_the_generation_index(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-2")
    ops.status[orchestrator] = "completed"
    ops.crash_after = "stop"
    with pytest.raises(Crash):
        supervisor.step(NOW + 10 + sv.DISTRIBUTION_QUIET_SECONDS, "gen-2")

    again = sv.Supervisor(tmp_path / "supervisor", ops)
    state = json.loads((tmp_path / "supervisor" / "state.json").read_text(encoding="utf-8"))
    assert [record["session_id"] for record in state["orchestrators"]] == [orchestrator, again.state.orchestrator]
    assert state["orchestrators"][-1]["predecessor"] == orchestrator, "採用と世代の一覧は同じ1回の保存に入る"


def _window(sequence: int, *, events: int, cpu: float | None) -> service_load.Window:
    """5分の区間。稼働担当2で、CPUだけを変える（注意線はCPU 30+0.01×イベント数秒程度）。  pyfltr: allow-comment"""
    started = NOW - 3000 + 300 * sequence
    return service_load.Window(
        sequence=sequence,
        started_at=started,
        ended_at=started + 300,
        elapsed_seconds=300.0,
        cpu_seconds=cpu,
        io_source="linux_syscalls" if cpu is not None else None,
        read_count=None if cpu is None else 100,
        write_count=None if cpu is None else 10,
        read_bytes=None if cpu is None else 1024,
        write_bytes=None if cpu is None else 1024,
        active_agents_peak=2,
        events=events,
    )


def _snapshot(*windows: service_load.Window, process: str = "100:1") -> service_load.Snapshot:
    return service_load.Snapshot(schema_version=1, generation="gen-a", process=process, windows=list(windows))


def _load_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if "agents_serverの負荷" in line]


def test_excessive_service_load_rides_the_next_wake_once(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.load = _snapshot(
        _window(1, events=10, cpu=1.0),  # 正常  # pyfltr: allow-comment
        _window(2, events=0, cpu=0.5),  # 0イベントで正常  # pyfltr: allow-comment
        _window(3, events=0, cpu=200.0),  # 0イベントで過大  # pyfltr: allow-comment
        _window(4, events=10, cpu=None),  # 未計測  # pyfltr: allow-comment
        _window(5, events=100, cpu=300.0),  # 過大  # pyfltr: allow-comment
    )
    ops.status[orchestrator] = "completed"
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent, "負荷の告知だけではオーケストレーターを起こさない"
    assert ops.load_reads == 0, "起こさない点検では負荷を読まない"

    ops.end("worker-a")
    supervisor.step(NOW + 20, "gen-1")
    assert len(ops.sent) == 1
    lines = _load_lines(ops.sent[0][1])
    assert len(lines) == 1
    assert "区間が2件" in lines[0]
    assert "0イベントで過大" not in lines[0] and "区間5" in lines[0], "最新の過大区間を示す"
    assert "--first 3 --last 5" in lines[0]

    ops.status[orchestrator] = "completed"
    ops.end("worker-b")
    supervisor.step(NOW + 30, "gen-1")
    assert not _load_lines(ops.sent[1][1]), "同じ区間を二度知らせない"

    ops.load = _snapshot(_window(6, events=10, cpu=1.0), _window(7, events=10, cpu=None))
    ops.status[orchestrator] = "completed"
    ops.end("worker-c")
    supervisor.step(NOW + 40, "gen-1")
    assert not _load_lines(ops.sent[2][1]), "正常と未計測の区間は知らせない"


def test_service_load_notice_survives_failed_delivery_and_restart(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.load = _snapshot(_window(1, events=0, cpu=200.0))
    ops.status[orchestrator] = "completed"
    ops.end("worker-a")
    ops.replies = ["timeout"]
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent

    again = sv.Supervisor(tmp_path / "supervisor", ops)
    again.step(NOW + 20, "gen-1")
    assert len(_load_lines(ops.sent[0][1])) == 1, "配送が確定しなかった告知は送り直す"

    ops.load = _snapshot(_window(1, events=0, cpu=200.0), process="200:2")
    ops.status[orchestrator] = "completed"
    ops.end("worker-b")
    again.step(NOW + 30, "gen-1")
    assert len(_load_lines(ops.sent[1][1])) == 1, "サービスが起動し直した後の過大な区間は別の告知になる"

    ops.load = None
    ops.status[orchestrator] = "completed"
    ops.end("worker-c")
    again.step(NOW + 40, "gen-1")
    assert not _load_lines(ops.sent[2][1]), "負荷を読めない時は知らせない"


def test_items_reach_a_held_orchestrator_without_waiting_for_the_turn_boundary(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """結果の保留中（バックグラウンドの処理が残る間）は、turnの区切りと同じくすぐに送る。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.held.add(orchestrator)
    supervisor.step(NOW + 10, "gen-1")
    assert len(ops.sent) == 1 and "worker-a" in ops.sent[0][1]
    assert supervisor.state.orchestrator == orchestrator and not ops.stopped, "保留中は交代しない"


def test_items_reach_a_busy_orchestrator_only_after_the_deadline(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """モデルのturnの途中は、最古の項目が期限を超えるまで送らず、超えたら送る。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    supervisor.step(NOW + 10, "gen-1")
    ops.end("worker-b")
    supervisor.step(NOW + 10 + supervisor_records.DELIVERY_DEADLINE_SECONDS - 1, "gen-1")
    assert not ops.sent, "期限前はturnの途中へ割り込まない"
    ops.replies.append("steered")
    supervisor.step(NOW + 10 + supervisor_records.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert len(ops.sent) == 1 and "worker-a" in ops.sent[0][1] and "worker-b" in ops.sent[0][1]
    assert not supervisor.state.pending and supervisor.state.orchestrator == orchestrator


def test_a_quiet_audit_alone_does_not_interrupt_a_busy_orchestrator(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _ = _started(tmp_path, ops)
    supervisor.state.pending.append({"id": "audit-1", "audit": "伝言: なし", "quiet": True})
    supervisor.step(NOW + 10, "gen-1")
    supervisor.step(NOW + 10 + 2 * supervisor_records.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert not ops.sent


def test_a_failed_send_during_a_turn_waits_and_never_rotates(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    supervisor.step(NOW + 10, "gen-1")
    deadline = NOW + 10 + supervisor_records.DELIVERY_DEADLINE_SECONDS
    ops.replies.append(supervisor_records.SEND_FAILED)
    supervisor.step(deadline, "gen-1")
    supervisor.step(deadline + 1, "gen-1")
    assert not ops.sent and len(ops.replies) == 0 and not ops.stopped
    assert supervisor.state.orchestrator == orchestrator
    supervisor.step(deadline + supervisor_records.IN_TURN_RETRY_SECONDS, "gen-1")
    assert len(ops.sent) == 1 and "worker-a" in ops.sent[0][1]


def test_items_left_by_a_predecessor_reach_the_successor_by_the_deadline(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """交代の直後でも、前任の時から残る項目は後任の最初のturnの区切りを待たずに期限で送る。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    supervisor.step(NOW + 10, "gen-1")
    ops.status[orchestrator] = "failed"
    supervisor.step(NOW + 300, "gen-1")
    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator) and ops.status[successor] == "running"
    ops.replies.append("steered")
    supervisor.step(NOW + 10 + supervisor_records.DELIVERY_DEADLINE_SECONDS, "gen-1")
    assert ops.sent and ops.sent[-1][0] == successor and "worker-a" in ops.sent[-1][1]
