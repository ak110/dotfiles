"""記録と写しが、強制終了・書きかけ・退避の後も同じ状態へ戻ることを実ファイルで確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib

from agent_toolkit._atk.loop import machine, reports, state_compat
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store

NOW = 1_800_000_000.0


def _fill(store: loop_store.Store) -> None:
    store.record("run:1", m.RunStarted(scheduler_id="s", pid=1, version="1"), at=NOW)
    store.record("report:r-1", m.ClockTick(purpose="report", subject="r-1"), at=NOW)
    store.record(
        "request:q1",
        m.RequestReceived(request=m.Request(request_id="q1", at=NOW, kind="abort")),
        at=NOW,
    )


def test_reopening_restores_the_same_state_with_or_without_the_copy(tmp_path: pathlib.Path) -> None:
    store = loop_store.Store(tmp_path)
    _fill(store)
    store.snapshot()
    expected = store.state
    assert expected.mode == "stopped"
    assert loop_store.Store(tmp_path).state == expected
    store.state_path.unlink()
    assert loop_store.Store(tmp_path).state == expected
    store.state_path.write_text("{", encoding="utf-8")
    assert loop_store.Store(tmp_path).state == expected


def test_copy_behind_the_record_catches_up_and_torn_tail_is_dropped(tmp_path: pathlib.Path) -> None:
    store = loop_store.Store(tmp_path)
    store.record("run:1", m.RunStarted(scheduler_id="s", pid=1, version="1"), at=NOW)
    store.snapshot()
    store.record("report:r-1", m.ClockTick(purpose="report", subject="r-1"), at=NOW)
    expected = store.state
    with store.events_path.open("ab") as stream:
        stream.write(b'{"seq": 3, "at"')
    reopened = loop_store.Store(tmp_path)
    assert reopened.state == expected
    assert reopened.events_path.read_bytes().endswith(b"\n")
    assert reopened.record("report:r-1", m.ClockTick(purpose="report", subject="r-1")) is None
    assert reopened.record("report:r-2", m.ClockTick(purpose="report", subject="r-2")) is not None


def test_idempotency_keys_survive_repeated_rotation_until_the_retention_ends(tmp_path: pathlib.Path, monkeypatch) -> None:
    monkeypatch.setattr(loop_store, "ROTATE_BYTES", 1)
    store = loop_store.Store(tmp_path)
    _fill(store)
    assert store.rotate(NOW)
    store.record("report:r-2", m.ClockTick(purpose="report", subject="r-2"), at=NOW + 60)
    assert store.rotate(NOW + 60)
    expected = store.state
    reopened = loop_store.Store(tmp_path)
    assert reopened.state == expected
    again = m.RequestReceived(request=m.Request(request_id="q1", at=NOW, kind="abort"))
    assert reopened.record("request:q1", again) is None
    assert len(list(tmp_path.glob("events-*.jsonl"))) == 2
    later = NOW + loop_store.KEEP_SECONDS + 30
    reopened.record("report:r-3", m.ClockTick(purpose="report", subject="r-3"), at=later)
    assert reopened.rotate(later)
    assert sorted(loop_store.Store(tmp_path).keys) == ["report:r-2", "report:r-3"]


def test_new_work_observed_before_a_crash_is_judged_once_after_restart(tmp_path: pathlib.Path) -> None:
    def queue(*names: str) -> m.Observed:
        rows = tuple(
            m.QueueRow(file=name, repo="r", type="AWI", state="inbox", ready=True, priority="normal", summary=name)
            for name in names
        )
        return m.Observed(queue=m.QueueSnapshot(rows=rows), notices=())

    never = 1e12
    store = loop_store.Store(tmp_path)
    store.record("run:1", m.RunStarted(scheduler_id="s", pid=1, version="1"), at=NOW)
    store.record("select:0", m.ClockTick(purpose="select"), at=NOW)
    store.record("observed:0", queue(), at=NOW)
    store.snapshot()
    assert not store.state.outbox
    [(key, body)] = machine.due(store.state, NOW + 60, queue("a.md", "b.md"), report_interval=never)
    store.record(key, body, at=NOW + 60)
    reopened = loop_store.Store(tmp_path)
    [started] = reopened.state.outbox.values()
    assert isinstance(started, m.StartJudgment) and isinstance(started.input, m.SelectInput)
    assert [row.file for row in started.input.queue] == ["a.md", "b.md"]
    assert machine.due(reopened.state, NOW + 61, queue("a.md", "b.md"), report_interval=never) == []


def test_inbox_requests_are_taken_once_and_broken_files_are_set_aside(tmp_path: pathlib.Path) -> None:
    store = loop_store.Store(tmp_path)
    item = m.InboxRequest(request_id="q1", at=NOW, kind="action", action=m.PauseSelection(kind="pause_selection"))
    assert loop_store.submit_request(tmp_path, item)
    assert not loop_store.submit_request(
        tmp_path, item.model_copy(update={"action": m.ResumeSelection(kind="resume_selection")})
    )
    (store.inbox / "q2.json").write_text("{", encoding="utf-8")
    (store.inbox / "q3.json").write_text(item.model_dump_json(), encoding="utf-8")
    (store.inbox / "q4.json").write_text(json.dumps({"request_id": "q4", "at": NOW, "kind": "delete"}), encoding="utf-8")

    taken = [request for _, request in store.take_requests()]

    assert taken == [m.Request(**dict(item))]
    assert sorted(path.name for path in store.inbox.iterdir() if not path.name.endswith(".error")) == [
        "q1.json",
        "q2.invalid",
        "q3.invalid",
        "q4.invalid",
    ]


def test_requests_left_by_the_earlier_version_are_taken_and_answered(tmp_path: pathlib.Path) -> None:
    """撤去前のserveが受付箱へ置いたコメントと、CLIが`inbox/cli/`へ置いた要求を取り込む。  pyfltr: allow-comment"""
    store = loop_store.Store(tmp_path)
    comment = {"request_id": "u-1", "at": NOW, "kind": "comment", "report_id": None, "body": "止めて", "urgent": False}
    (store.inbox / "u-1.json").write_text(json.dumps(comment), encoding="utf-8")
    (store.inbox / "cli").mkdir()
    (store.inbox / "cli" / "cli-1.json").write_text(
        json.dumps({"request_id": "cli-1", "at": NOW + 1, "kind": "abort", "report_id": None, "body": "", "urgent": False}),
        encoding="utf-8",
    )
    assert store.has_requests()

    taken = [request for _, request in store.take_requests()]

    assert [(request.request_id, request.kind) for request in taken] == [("u-1", "comment"), ("cli-1", "abort")]
    answered = machine.step(m.LoopState(), m.Event(seq=1, at=NOW, key="k", body=m.RequestReceived(request=taken[0])))
    (effect,) = answered.effects
    assert isinstance(effect, m.WriteResponse) and effect.response.status == "rejected"


def test_state_written_by_the_earlier_version_loads_without_replay_and_answers_pending_comments(
    tmp_path: pathlib.Path,
) -> None:
    """撤去前の`state.json`を記録の再生なしに読み、未処置のコメントへ却下を返す。  pyfltr: allow-comment"""
    comment = {"request_id": "u-1", "at": NOW, "kind": "comment", "report_id": None, "body": "止めて", "urgent": False}
    comment |= {"origin": "user", "channel": "serve", "sender": None}
    pending = {
        "judgment_id": "comment-u-1-1",
        "kind": "comment",
        "subject": "u-1",
        "attempt": 1,
        "started_at": NOW,
        "input": {"judgment_id": "comment-u-1-1", "created_at": NOW, "kind": "comment", "request": comment},
        "lanes": {},
    }
    apply = {
        "effect_id": "7-1",
        "kind": "apply_actions",
        "request_id": "u-2",
        "judgment_id": "comment-u-2-1",
        "text": "起票する",
        "quote": "急いで",
        "applied": [],
        "actions": [
            {"kind": "set_priority", "file": "a.md", "level": "urgent", "reason": "急ぎ"},
            {"kind": "submit_wi", "repo": "r", "title": "t", "text": "x", "done": "d"},
        ],
    }
    state = m.LoopState(scheduler_id="s", last_seq=7).model_dump(mode="json")
    decided = {"judgment_id": "comment-u-0-1", "kind": "comment", "outcome": "ok", "summary": "止めた", "at": NOW}
    state |= {
        "recent_decisions": [decided],
        "requests": {"u-1": comment},
        "judgments": {"comment-u-1-1": pending},
        "waiting_responses": {"u-2": {"request_id": "u-2", "judgment_id": "comment-u-2-1", "text": "起票する", "queue": True}},
        "inflight": {"7-1": apply},
    }
    (tmp_path / "state.json").write_text(json.dumps(state), encoding="utf-8")
    (tmp_path / "base.json").write_text(json.dumps({"state": state, "keys": {}}), encoding="utf-8")
    (tmp_path / "events.jsonl").write_text("", encoding="utf-8")
    old = {"request_id": "u-0", "at": NOW, "status": "handled", "text": "止めた", "actions": [], "judgment_id": "j-0"}

    loaded = loop_store.Store(tmp_path).state

    assert loaded.last_seq == 7 and loaded.judgments == {}
    assert [line.kind for line in loaded.recent_decisions] == ["comment"]
    (answer,) = loaded.outbox.values()
    assert isinstance(answer, m.WriteResponse)
    assert (answer.response.request_id, answer.response.status) == ("u-1", "rejected")
    assert loaded.waiting_responses == {"u-2": m.WaitingResponse(request_id="u-2", queue=True)}
    (flying,) = loaded.inflight.values()
    assert isinstance(flying, m.ApplyActions) and [action.kind for action in flying.actions] == ["set_priority"]
    assert state_compat.read_response(json.dumps(old).encode()).request_id == "u-0"


def test_report_is_built_from_the_state_only() -> None:
    state = m.LoopState(
        queue=m.QueueSnapshot(
            rows=(
                m.QueueRow(file="a.md", repo="r", type="AWI", state="inbox", ready=True, priority="normal", summary="a"),
                m.QueueRow(file="b.md", repo="r", type="AWI", state="processing", ready=False, priority="normal", summary="b"),
            )
        ),
        closed_lanes=(m.ClosedLane(lane_id="lane-01", repo="r", wis=("c.md",), outcome="adopted", at=NOW),),
    )
    report = reports.build_report(state, report_id="r-1", kind="periodic", since=NOW - 1, now=NOW + 1)
    assert report.counts == m.Counts(integrated=1, closed_wis=1, in_lanes=0, ready_in_queue=1, processing_in_queue=1, overdue=0)
    assert report.headline == "レーン0本、処理可能1件、処理中1件、統合1件、公開0件（選定は停止中）"
    assert report.headline in reports.render_markdown(report)


def test_events_recorded_by_the_earlier_scheduler_load_without_the_removed_fields(tmp_path: pathlib.Path) -> None:
    """S2〜S3の記録（撤去した`RunStarted.selection`を持つ）を読み捨てて読み込む。  pyfltr: allow-comment"""
    old = {
        "seq": 1,
        "at": NOW,
        "key": "run:1",
        "body": {"kind": "run_started", "scheduler_id": "s", "pid": 1, "version": "1", "selection": True},
    }
    (tmp_path / "events.jsonl").write_text(json.dumps(old) + "\n", encoding="utf-8")
    store = loop_store.Store(tmp_path)
    assert (store.state.last_seq, store.state.scheduler_id, store.state.mode) == (1, "s", "running")
    store.record("run:2", m.RunStarted(scheduler_id="t", pid=2, version="2"), at=NOW + 1)
    assert loop_store.Store(tmp_path).state.last_seq == 2
