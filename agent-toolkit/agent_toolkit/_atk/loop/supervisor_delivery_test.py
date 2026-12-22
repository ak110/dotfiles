"""スーパーバイザーが伝言の配送の失敗、利用上限、kill -9、負荷の告知を扱う振る舞い。  pyfltr: allow-comment

外部（agents_server）は`supervisor_test`の偽物の操作で置き換える。
"""

from __future__ import annotations

import collections
import json
import pathlib
import re
from collections.abc import Callable
from typing import Any

import pytest

from agent_toolkit._atk.loop import message_box, periodic, runner, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.periodic_notices import NOTICES
from agent_toolkit._atk.loop.supervisor_test import NOW, Crash, FakeOps, _ids, _started
from agent_toolkit._atk.wi import provisional
from agent_toolkit._common import service_load
from agent_toolkit._testing import quota_failure_samples as samples
from agent_toolkit._testing.message_box_support import boxed, put

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.fixture(name="ops")
def _ops(tmp_path: pathlib.Path) -> FakeOps:
    return FakeOps(tmp_path)


_EFFICIENCY_SECONDS = next(job.interval for job in periodic.JOBS if job.key == "efficiency")


def test_usage_limit_failure_waits_for_the_reset_instead_of_rotating(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """待つ上限が残高不足と同居する失敗は、候補を変えずに解除を待つ（待てば回復する接続があるため）。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    resets = NOW + 3 * 3600
    ops.status[orchestrator] = "failed"
    ops.quota[orchestrator] = samples.waiting_quota(monkeypatch, tmp_path, resets_at=int(resets))
    ops.end("worker-a")
    for offset in (10, 600, 3 * 3600 - 1):
        assert supervisor.step(NOW + offset, "gen-1") == "continue"
    assert ops.started == ["orchestrator:0"] and not ops.stopped, "解除まで後任を起動しない"
    assert not supervisor.state.failures, "利用上限の失敗は停止の回数に数えない"

    assert supervisor.step(resets, "gen-1") == "continue"
    successor = supervisor.state.orchestrator
    assert ops.stopped == [orchestrator] and successor not in (None, orchestrator)
    assert "excluded_engines" not in ops.arguments[-1], "待つ上限では候補を変えない"
    assert supervisor.state.orchestrators[-1]["reason"] == "利用上限の解除を待った後の再開"
    ops.status[successor] = "completed"
    supervisor.step(resets + 10, "gen-1")
    assert ops.sent[-1][0] == successor and "worker-a" in ops.sent[-1][1], "待つ間の項目は後任へ届く"


def test_usage_limit_without_a_reset_time_waits_the_default_interval_and_never_stops(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, _ = _started(tmp_path, ops)
    now = NOW
    for _ in range(sv.FAILURE_LIMIT + 1):
        current = supervisor.state.orchestrator
        assert current is not None
        ops.status[current] = "failed"
        ops.quota[current] = samples.waiting_quota(monkeypatch, tmp_path, resets_at=None)
        now += 10
        assert supervisor.step(now, "gen-1") == "continue"
        assert supervisor.state.orchestrator == current
        now += sv.USAGE_LIMIT_WAIT_SECONDS
        assert supervisor.step(now, "gen-1") == "continue"
        assert supervisor.state.orchestrator != current
    assert not ops.notified and not (tmp_path / "supervisor" / "stopped.json").exists()


def test_stop_request_is_honored_while_waiting_for_the_usage_limit(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "failed"
    ops.quota[orchestrator] = samples.waiting_quota(monkeypatch, tmp_path, resets_at=None)
    supervisor.step(NOW + 10, "gen-1")
    (tmp_path / "supervisor" / "stop.json").write_text("{}", encoding="utf-8")
    assert supervisor.step(NOW + 20, "gen-1") == "stop"
    assert ops.started == ["orchestrator:0"]


def test_stop_ends_an_orchestrator_that_keeps_resuming_its_turn(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    """担当の終了のたびに同じturnが再開し、区切りが来なくても、停止を求めた後は伝言を足さずに止まる。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    supervisor.state.turn_items = [{"id": "msg-1", "inline": "- 途中の指示"}]
    ops.end("worker-a")
    (tmp_path / "supervisor" / "stop.json").write_text("{}", encoding="utf-8")
    late = NOW + 10 + 2 * supervisor_records.DELIVERY_DEADLINE_SECONDS
    assert supervisor.step(NOW + 10, "gen-1") == "continue"
    assert supervisor.step(late, "gen-1") == "continue"
    assert not ops.sent and not ops.stopped, "モデルのturnが進む間は、中断も伝言もしない"

    ops.held.add(orchestrator)
    assert supervisor.step(late + 10, "gen-1") == "stop"
    assert ops.stopped == [orchestrator] and not ops.sent, "残すと、担当の終了で自分から再開する"
    assert not (tmp_path / "supervisor" / "stop.json").exists() and ops.started == ["orchestrator:0"]

    again = _restarted(tmp_path, ops, late + 20)
    assert again.state.orchestrator not in (None, orchestrator)
    assert "途中の指示" in (again.state.rotation_notice or {}).get("delivered", "")
    assert any(item["id"] for item in again.state.pending), "終わった担当は次の起動へ残る"


def _restarted(tmp_path: pathlib.Path, ops: FakeOps, now: float, box: pathlib.Path | None = None) -> sv.Supervisor:
    """kill -9の後の起動し直し。状態はファイルから読み直す。  pyfltr: allow-comment"""
    again = sv.Supervisor(tmp_path / "supervisor", ops, box=box)
    again.step(now, "gen-1")
    return again


def test_policy_replacement_follows_delivery(tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch) -> None:
    supervisor, orchestrator, notes = boxed(tmp_path, ops, monkeypatch)
    policies = {"example.md": provisional.Policy("agent-toolkit", "背景", "新しい方針", "条件")}
    monkeypatch.setattr(provisional, "current", lambda *_, **__: policies)
    for index in range(3):
        if index == 2:
            policies.clear()
        put(notes, f"確認{index}")
        ops.status[orchestrator] = "completed"
        supervisor.step(NOW + (index + 1) * 10, "gen-1")
    first, unchanged, cleared = [message for _, message in ops.sent]
    assert "新しい方針" in first and "背景" not in first
    assert "先行適用" not in unchanged
    assert "前の一覧を置き換える）\nなし" in cleared


def test_an_undeliverable_message_goes_to_the_successor(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator, notes = boxed(tmp_path, ops, monkeypatch)
    ops.end("worker-a")
    put(notes, "lane-02を止めて")
    ops.status[orchestrator] = "completed"
    ops.replies = ["reply_handoff_required"]
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent and ops.stopped == [orchestrator], "届かないオーケストレーターは交代させる"

    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator)
    ops.status[successor] = "completed"
    supervisor.step(NOW + 20, "gen-1")
    assert [session for session, _ in ops.sent] == [successor]
    assert "worker-a" in ops.sent[0][1] and "lane-02を止めて" in ops.sent[0][1]


@pytest.mark.parametrize("reply", [None, "timeout", "reply_ambiguous", "reply_failed"])
def test_an_unconfirmed_wake_is_not_retried_even_after_restart(
    tmp_path: pathlib.Path, ops: FakeOps, reply: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.turn_started[orchestrator] = "turn-0"
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.replies = [reply]
    supervisor.step(NOW + 10, "gen-1")
    again = _restarted(tmp_path, ops, NOW + 20)
    ops.turn_started[orchestrator] = "unrelated-turn"
    ops.status[orchestrator] = sv.UNREACHABLE
    again.step(NOW + 30, "gen-1")
    ops.status[orchestrator] = "completed"
    again.step(NOW + 40, "gen-1")
    assert len(ops.wakes) == 1 and not ops.stopped
    assert not ops.sent and again.state.orchestrator == orchestrator
    assert again.state.held_wake_items() == {"end-1"}
    assert "同じ配送を照会" in capsys.readouterr().out


@pytest.mark.parametrize("later", [supervisor_records.WakeResult.ACCEPTED, supervisor_records.WakeResult.RETRY])
def test_later_evidence_resolves_only_the_matching_wake(
    tmp_path: pathlib.Path, ops: FakeOps, later: supervisor_records.WakeResult
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    ops.end("worker-a")
    ops.replies = ["lost_response" if later == supervisor_records.WakeResult.ACCEPTED else "timeout", "timeout"]
    ops.hidden_wake_receipts = True
    supervisor.step(NOW + 10, "gen-1")
    ops.status[orchestrator] = "completed"
    ops.end("worker-b")
    supervisor.step(NOW + 20, "gen-1")
    assert [_ids(text) for _, _, text in ops.wakes] == [["end-1"], ["end-2"]]
    dest, first, _ = ops.wakes[0]
    ops.wake_receipts.pop((dest, first), None)
    ops.wake_receipts[("another-session", first)] = later
    ops.hidden_wake_receipts = False
    again = _restarted(tmp_path, ops, NOW + 30)
    assert again.state.held_wake_items() == {"end-1", "end-2"}
    ops.wake_receipts[(dest, first)] = later
    again.step(NOW + 40, "gen-1")
    assert again.state.held_wake_items() == {"end-2"}
    assert [_ids(text) for _, text in ops.sent] == [["end-1"]]
    assert ops.sent[0][0] == orchestrator
    assert len(ops.wakes) == (2 if later == supervisor_records.WakeResult.ACCEPTED else 3)


def test_a_crash_after_delivery_recovers_the_receipt_without_repeating_items(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    supervisor, orchestrator, notes = boxed(tmp_path, ops, monkeypatch)
    ops.end("worker-a")
    ident = put(notes, "lane-02を止めて")
    ops.status[orchestrator] = "completed"
    ops.crash_after = "send"
    with pytest.raises(Crash):
        supervisor.step(NOW + 10, "gen-1")

    ops.status[orchestrator] = "completed"
    again = _restarted(tmp_path, ops, NOW + 20, notes)
    assert [_ids(text) for _, text in ops.sent] == [["end-1", ident]]
    assert not again.state.pending and not again.state.wake_attempts and not ops.stopped


def test_independent_handoff_waits_for_release_without_forwarding_the_unconfirmed_item(
    tmp_path: pathlib.Path, ops: FakeOps
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.replies = ["lost_response"]
    ops.hidden_wake_receipts = True
    supervisor.step(NOW + 10, "gen-1")
    ops.status[orchestrator] = "completed"
    ops.writers.add(orchestrator)
    handoff = tmp_path / "supervisor" / "handoff.json"
    handoff.write_text(json.dumps({"session_id": orchestrator, "note": "交代の独立した理由"}), encoding="utf-8")
    supervisor.step(NOW + 20, "gen-1")
    assert ops.started == ["orchestrator:0"] and not ops.stopped
    handoff.write_text(json.dumps({"session_id": orchestrator, "note": "保存後の再起動で残った受付"}), encoding="utf-8")
    supervisor = _restarted(tmp_path, ops, NOW + 25)
    assert handoff.is_file() and not ops.stopped
    ops.end("worker-b")
    now = NOW + supervisor_records.AUDIT_INTERVAL_SECONDS + 30
    again = _restarted(tmp_path, ops, now)
    assert any(key.startswith("audit:") for key in ops.started)
    assert again.state.orchestrator == orchestrator and not ops.stopped
    assert {item["id"] for item in again.state.pending} == {"end-1", "end-2"}

    ops.writers.remove(orchestrator)
    again.step(now + 30, "gen-1")
    successor = again.state.orchestrator
    assert successor not in (None, orchestrator) and ops.stopped == [orchestrator]
    ops.status[successor] = "completed"
    again.step(now + 60, "gen-1")
    assert [(session, _ids(text)) for session, text in ops.sent] == [(orchestrator, ["end-1"]), (successor, ["end-1", "end-2"])]
    assert f"前任（{orchestrator}）へ送ったが受理を確かめられなかった" in ops.sent[1][1]
    assert not again.state.wake_attempts
    assert not again.state.held_wake_items()


@pytest.mark.parametrize("handoff", [False, True])
def test_an_automatic_wake_wait_logs_the_reason_without_sending_a_push(
    tmp_path: pathlib.Path,
    ops: FakeOps,
    capsys: pytest.CaptureFixture[str],
    handoff: bool,
) -> None:
    supervisor, old = _started(tmp_path, ops)
    ops.end("worker-a")
    ops.status[old] = "completed"
    ops.replies = ["lost_response" if handoff else "timeout"]
    supervisor.step(NOW + 10, "gen-1")
    ops.status[old] = "completed" if handoff else "running"
    key = sv.WAKE_RELEASE if handoff else sv.WAKE_RECEIPT
    label = "前任オーケストレーターの書き込みの解放確認" if handoff else "オーケストレーターを起こす伝言の受理照会"
    if handoff:
        ops.writers.add(old)
        (tmp_path / "supervisor" / "handoff.json").write_text(json.dumps({"session_id": old}), encoding="utf-8")
    for offset in range(30, supervisor_records.FAILURE_NOTICE_SECONDS + 120, 30):
        supervisor.step(NOW + 10 + offset, "gen-1")
    assert supervisor.state.orchestrator == old
    assert capsys.readouterr().out.count(label + "が") == 1
    assert supervisor.state.failure_streaks[key]["label"] == label
    assert "次の点検で" in supervisor.state.failure_streaks[key]["hint"]
    assert not supervisor.state.failure_streaks[key]["notified"] and not ops.notified


def test_a_crash_after_pushing_the_mark_keeps_one_item(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """配達の印をpushした後、状態を保存する前に落ちても、起動し直した後に1回だけ届く。  pyfltr: allow-comment"""
    supervisor, orchestrator, notes = boxed(tmp_path, ops, monkeypatch)
    first, second = put(notes, "指示1"), put(notes, "指示2")
    real = message_box.claim

    def claim(*args: Any, **kwargs: Any) -> message_box.View | None:
        real(*args, **kwargs)
        raise Crash("印のpushの後")

    monkeypatch.setattr(message_box, "claim", claim)
    with pytest.raises(Crash):
        supervisor.step(NOW + 5, "gen-1")
    monkeypatch.setattr(message_box, "claim", real)

    ops.status[orchestrator] = "completed"
    again = _restarted(tmp_path, ops, NOW + 10, notes)
    ops.status[orchestrator] = "completed"
    again.step(NOW + 20, "gen-1")
    assert [_ids(text) for _, text in ops.sent] == [[first, second]]


def test_handoff_does_not_repeat_items_accepted_before_a_crash(tmp_path: pathlib.Path, ops: FakeOps) -> None:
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
    assert [(session, _ids(text)) for session, text in ops.sent] == [(orchestrator, ["end-1"])]
    ops.end("worker-b")
    again.step(NOW + 40, "gen-1")
    assert [(session, _ids(text)) for session, text in ops.sent[1:]] == [(successor, ["end-2"])]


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


def test_an_unsettled_launch_is_queried_at_intervals_after_the_late_launch_limit(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    ops.launch_results["orchestrator:0"] = "unknown"
    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    supervisor.step(NOW, "gen-1")
    given_up = NOW + sv.LAUNCH_TIMEOUT_SECONDS
    supervisor.step(given_up, "gen-1")
    supervisor.step(given_up + 10, "gen-1")

    def queried(elapsed: float) -> bool:
        before = ops.launches.count("orchestrator:0")
        supervisor.step(given_up + elapsed, "gen-1")
        return ops.launches.count("orchestrator:0") > before

    limit = supervisor_records.LATE_LAUNCH_SECONDS
    assert queried(20) and queried(limit - 1), "期限までは点検のたびに照会する"
    queries = [queried(limit + minute * 60) for minute in range(60)]
    assert sum(queries) == 3600 / supervisor_records.LATE_LAUNCH_INTERVAL_SECONDS, "期限の後は間隔ごとに1回だけ照会する"

    ops.launch_results["orchestrator:0"] = "late-orchestrator"
    ops.status["late-orchestrator"] = "running"
    supervisor.step(given_up + limit * 5, "gen-1")
    assert "late-orchestrator" in ops.stopped and not supervisor.state.abandoned


_LAUNCHING = ("start", "stop", "send", "send_wake", "release_predecessor", "start_command", "open_failure", "close_failure")
"""外の操作のうち、プログラムを起動するか管理サービスへ要求するもの。記録を読むだけの照会は含めない。  pyfltr: allow-comment"""


@pytest.mark.timeout(60)
@pytest.mark.parametrize("stuck", ["orchestrator", "audit", "wake", "command", "predecessor"])
def test_an_operation_that_never_settles_does_not_add_work_every_hour(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch, stuck: str
) -> None:
    """結果が分からないままの操作が2日続いても、点検が起動するプログラムの数は増え続けない。

    見限った起動を点検のたびに照会すると、1件は軽くても、見限るたびに常時の負荷が積み上がる。  pyfltr: allow-comment
    """
    calls = collections.Counter[str]()

    def counted(name: str, operation: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            calls[name] += 1
            return operation(*args, **kwargs)

        return call

    for name in _LAUNCHING:
        monkeypatch.setattr(ops, name, counted(name, getattr(ops, name)))
    if stuck in ("orchestrator", "audit"):
        unknown = supervisor_records.Launch("unknown")
        ops.server_start = lambda key, _arguments: unknown if key.startswith(stuck) else None
    ops.hidden_wake_receipts = stuck == "wake"
    if stuck == "command":
        monkeypatch.setattr(ops, "command_result", lambda _ident: supervisor_records.CommandState.RUNNING)

    supervisor = sv.Supervisor(tmp_path / "supervisor", ops)
    hourly = []
    for hour in range(48):
        calls.clear()
        for second in range(0, 3600, 60):
            orchestrator = supervisor.state.orchestrator
            if orchestrator is not None and second % 600 == 0:
                ops.status[orchestrator] = "completed"
                ops.end(f"worker-{hour}-{second}")
                if stuck == "wake":
                    ops.replies = ["lost_response"]
                if stuck == "predecessor":
                    ops.writers.add(orchestrator)
            supervisor.step(NOW + hour * 3600 + second, "gen-1")
        hourly.append(calls.total())
    # 定期の仕事の時刻のずれによる揺れは1%未満。1時間に3件ずつ増えると、後半は3割以上多い。  # pyfltr: allow-comment
    assert sum(hourly[25:48]) <= sum(hourly[2:25]) * 1.01, f"1時間ごとの起動の数が増え続ける: {hourly}"


def test_launches_recorded_without_a_time_are_queried_one_by_one(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _orchestrator = _started(tmp_path, ops)
    path = tmp_path / "supervisor" / "state.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**saved, "abandoned": ["orchestrator:487", "orchestrator:488"]}), encoding="utf-8")
    ops.launch_results.update({"orchestrator:487": "unknown", "orchestrator:488": "unknown"})

    again = sv.Supervisor(tmp_path / "supervisor", ops)
    interval = supervisor_records.LATE_LAUNCH_INTERVAL_SECONDS
    for elapsed in (10, 40, 10 + interval, 40 + interval, 10 + interval * 2):
        again.step(NOW + elapsed, "gen-1")
    late = [key for key in ops.launches if key in ("orchestrator:487", "orchestrator:488")]
    assert late == ["orchestrator:487", "orchestrator:488", "orchestrator:487"]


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
    assert str(note) in ops.arguments[-1]["prompt"], "後任へ引き継ぎの所在が届く"
    ops.status[successor] = "completed"
    again.step(NOW + 30, "gen-1")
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
    kept = [line.rsplit("本文 ", 1)[1] for line in text.splitlines() if "担当 worker-a " in line]
    assert pathlib.Path(kept[0]).read_text(encoding="utf-8") == "続行できない区分: worker-aの報告", "畳まれた後も本文を読める"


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
    base = NOW + sv.DISTRIBUTION_MIN_AGE_SECONDS
    ops.status[orchestrator] = "completed"
    supervisor.step(base + 10, "gen-2")
    ops.status[orchestrator] = "completed"
    ops.crash_after = "stop"
    with pytest.raises(Crash):
        supervisor.step(base + 10 + sv.DISTRIBUTION_QUIET_SECONDS, "gen-2")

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
    ops.replies = [sv.SEND_FAILED]
    supervisor.step(NOW + 10, "gen-1")
    assert not ops.sent

    again = sv.Supervisor(tmp_path / "supervisor", ops)
    again.step(NOW + 20, "gen-1")
    assert len(_load_lines(ops.sent[0][1])) == 1, "未配送が確定した告知は送り直す"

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


def _periodic_keys(text: str) -> list[str]:
    return re.findall(r"(?:periodic-done|judgment) (\S+)で記録する", text)


def test_due_periodic_jobs_reach_a_busy_orchestrator_without_any_event(
    tmp_path: pathlib.Path, ops: FakeOps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """モデルのturnが続き伝言の積残が0件でも、定期の仕事が単独で起こす期限を過ぎたら1通にまとめて送る。

    期限前には割り込まず、届け済みで未実施の仕事は間隔より早く送り直さない。  pyfltr: allow-comment
    """
    supervisor, orchestrator = _started(tmp_path, ops)
    assert set(NOTICES) == set(periodic.KEYS)
    monkeypatch.setitem(NOTICES, "efficiency", ("変更した題名", "変更した案内"))
    standalone = _EFFICIENCY_SECONDS + supervisor_records.DELIVERY_DEADLINE_SECONDS
    supervisor.step(NOW + standalone - 1, "gen-1")
    assert not ops.sent, "期限前はturnの途中へ割り込まない"
    supervisor.step(NOW + standalone, "gen-1")
    assert len(ops.sent) == 1 and ops.sent[0][0] == orchestrator
    assert _periodic_keys(ops.sent[0][1]) == ["efficiency"]
    assert "変更した題名の期日（前回 記録なし）。変更した案内。" in ops.sent[0][1]
    assert not supervisor.state.pending and supervisor.state.orchestrator == orchestrator and not ops.stopped
    assert set(supervisor.state.periodic_sent) == {"efficiency"}, "配送を記録し、実施済みにはしない"
    assert "efficiency" not in periodic.read(tmp_path / "supervisor")

    supervisor.step(NOW + 2 * standalone - 1, "gen-1")
    assert len(ops.sent) == 1, "届け済みで未実施の仕事は、再通知の間隔より早く送り直さない"
    supervisor.step(NOW + 2 * standalone, "gen-1")
    assert len(ops.sent) == 2 and _periodic_keys(ops.sent[1][1]) == ["efficiency"]


def test_a_recorded_periodic_job_does_not_interrupt_a_busy_orchestrator_before_its_next_due_time(
    tmp_path: pathlib.Path, ops: FakeOps
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    standalone = _EFFICIENCY_SECONDS + supervisor_records.DELIVERY_DEADLINE_SECONDS
    periodic.record(tmp_path / "supervisor", orchestrator, list(periodic.KEYS), at=NOW + 60)
    supervisor.step(NOW + standalone, "gen-1")
    assert not ops.sent, "実施を記録した仕事は、記録から数えた期限まで起こさない"
    supervisor.step(NOW + 60 + standalone, "gen-1")
    assert len(ops.sent) == 1 and _periodic_keys(ops.sent[0][1]) == ["efficiency"]


def test_a_failed_periodic_send_during_a_turn_is_retried_after_the_retry_interval(tmp_path: pathlib.Path, ops: FakeOps) -> None:
    supervisor, _ = _started(tmp_path, ops)
    due = NOW + _EFFICIENCY_SECONDS + supervisor_records.DELIVERY_DEADLINE_SECONDS
    ops.replies.append(supervisor_records.SEND_FAILED)
    supervisor.step(due, "gen-1")
    assert not ops.sent and not supervisor.state.periodic_sent, "届かなかった仕事は配送済みにしない"
    supervisor.step(due + 1, "gen-1")
    assert not ops.sent
    supervisor.step(due + supervisor_records.IN_TURN_RETRY_SECONDS, "gen-1")
    assert len(ops.sent) == 1 and _periodic_keys(ops.sent[0][1]) == ["efficiency"]


@pytest.mark.parametrize("pressed", [False, True])
def test_the_efficiency_check_comes_early_while_the_weekly_quota_is_pressed(
    tmp_path: pathlib.Path, ops: FakeOps, pressed: bool
) -> None:
    """週次枠が尽きそうな間は、消費の偏りの点検を24時間待たずに行う。  pyfltr: allow-comment"""
    supervisor, orchestrator = _started(tmp_path, ops)
    directory = tmp_path / "supervisor"
    early = NOW + periodic.PRESSED_EFFICIENCY_SECONDS + supervisor_records.DELIVERY_DEADLINE_SECONDS
    periodic.record(directory, orchestrator, ["efficiency"], at=NOW)
    ops.pressed = pressed
    supervisor.step(early - 1, "gen-1")
    assert not ops.sent
    supervisor.step(early, "gen-1")
    assert [_periodic_keys(text) for _, text in ops.sent] == ([["efficiency"]] if pressed else [])


@pytest.mark.parametrize("pressed", [False, True])
def test_another_place_checks_efficiency_only_while_its_weekly_quota_is_pressed(
    tmp_path: pathlib.Path, ops: FakeOps, pressed: bool
) -> None:
    """公開担当でない場所は、その場所の週の利用枠が尽きる見込みの間だけ効率の点検を行い、それ以外は起こさない。

    pyfltr: allow-comment
    """
    supervisor, orchestrator = _started(tmp_path, ops)
    periodic.record(tmp_path / "supervisor", orchestrator, ["efficiency"], at=NOW)
    ops.publishing = False
    ops.pressed = pressed
    early = NOW + periodic.PRESSED_EFFICIENCY_SECONDS + supervisor_records.DELIVERY_DEADLINE_SECONDS
    supervisor.step(early, "gen-1")
    assert [_periodic_keys(text) for _, text in ops.sent] == ([["efficiency"]] if pressed else [])
    if not pressed:
        supervisor.step(NOW + 2 * _EFFICIENCY_SECONDS + supervisor_records.DELIVERY_DEADLINE_SECONDS, "gen-1")
        assert not [text for _, text in ops.sent if "efficiency" in _periodic_keys(text)]


@pytest.mark.parametrize("mark", ["accepted", "not_delivered"])
def test_restart_ignores_a_receipt_for_another_attempt(tmp_path, ops, monkeypatch, mark):
    supervisor, orchestrator = _started(tmp_path, ops)
    ops.status[orchestrator] = "completed"
    ops.end("worker-a")
    ops.replies = ["timeout"]
    supervisor.step(NOW + 10, "gen-1")
    dest, ident, _ = ops.wakes[0]
    receipt = {"mark": mark, "attempt": "unrelated"}
    server = runner.children.AgentsServer(
        ensure=lambda _: None, journal=lambda _: [], delivery=lambda *_: receipt, scope=lambda _: "test", backlog=lambda *_: ()
    )
    operation = runner.AgentsOperations(tmp_path)
    operation.supervisor_id = supervisor.supervisor_id
    monkeypatch.setattr(ops, "wake_status", operation.wake_status)
    with runner.children.bind_agents_server(server):
        ops.end("worker-b")
        ops.status[dest] = "completed"
        again = _restarted(tmp_path, ops, NOW + 20)
        assert again.state.held_wake_items() == {"end-1"}
        assert [_ids(text) for _, text in ops.sent] == [["end-2"]]
        receipt["attempt"] = ident.rsplit("-", 1)[1]
        ops.status[dest] = "completed"
        again.step(NOW + 30, "gen-1")
        assert not again.state.held_wake_items()
        assert [_ids(text) for _, text in ops.sent] == ([["end-2"]] if mark == "accepted" else [["end-2"], ["end-1"]])


def test_retired_orchestrator_unconfirmed_wakes_and_legacy_are_dropped_and_redelivered(
    tmp_path: pathlib.Path, ops: FakeOps, capsys: pytest.CaptureFixture[str]
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    due_at = NOW + _EFFICIENCY_SECONDS + 10
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.replies = ["timeout"]
    supervisor.step(due_at, "gen-1")
    assert len(supervisor.state.wake_attempts) == 1
    (ident,) = supervisor.state.wake_attempts
    assert "efficiency" in supervisor.state.wake_attempts[ident]["periodic"]
    assert supervisor.state.wake_attempts[ident]["items"] == ["end-1"]

    supervisor.state.wake_attempts["legacy"] = supervisor_records.WakeAttempt(
        session=orchestrator, items=[], at=due_at, periodic={}, rotation=None, cutoff=None, load_seen={}, token_notice=False
    )
    supervisor._save()
    (tmp_path / "supervisor" / "handoff.json").write_text(json.dumps({"session_id": orchestrator}), encoding="utf-8")
    ops.status[orchestrator] = "completed"
    supervisor.step(due_at + 10, "gen-1")
    successor = supervisor.state.orchestrator
    assert successor not in (None, orchestrator)

    capsys.readouterr()
    ops.status[successor] = "completed"
    supervisor.step(due_at + 20, "gen-1")
    out = capsys.readouterr().out
    assert f"宛先: {orchestrator}" in out and f"配送ID: {ident}" in out and "項目: end-1" in out
    assert not supervisor.state.wake_attempts
    assert len(ops.sent) == 1 and ops.sent[0][0] == successor
    assert _ids(ops.sent[0][1]) == ["end-1"]
    assert "efficiency" in _periodic_keys(ops.sent[0][1])
    assert f"前任（{orchestrator}）へ送ったが受理を確かめられなかった" in ops.sent[0][1]


def test_current_orchestrator_unconfirmed_wake_releases_only_periodic_after_turn_ends(
    tmp_path: pathlib.Path, ops: FakeOps
) -> None:
    supervisor, orchestrator = _started(tmp_path, ops)
    due_at = NOW + _EFFICIENCY_SECONDS + supervisor_records.DELIVERY_DEADLINE_SECONDS + 10
    ops.end("worker-a")
    ops.status[orchestrator] = "completed"
    ops.replies = ["timeout"]
    supervisor.step(due_at, "gen-1")
    assert len(supervisor.state.wake_attempts) == 1
    (ident,) = supervisor.state.wake_attempts
    assert "efficiency" in supervisor.state.wake_attempts[ident]["periodic"]

    ops.status[orchestrator] = "running"
    supervisor.step(due_at + 30, "gen-1")
    assert not ops.sent
    assert "efficiency" in supervisor.state.wake_attempts[ident]["periodic"]

    ops.status[orchestrator] = "completed"
    supervisor.step(due_at + 60, "gen-1")
    assert len(ops.sent) == 1 and ops.sent[0][0] == orchestrator
    assert "efficiency" in _periodic_keys(ops.sent[0][1])
    assert _ids(ops.sent[0][1]) == []
    assert supervisor.state.held_wake_items() == {"end-1"}
    assert supervisor.state.wake_attempts[ident]["periodic"] == {}
