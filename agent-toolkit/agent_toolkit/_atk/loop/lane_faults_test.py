"""外部作用の失敗、同じ終了の重複、番号の再利用でレーンが誤った工程へ進まないことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import typing

from agent_toolkit._atk.loop import machine
from agent_toolkit._atk.loop import model as m

P = m.LanePhase
NOW = 1_800_000_000.0
HEAD = "a" * 40
OTHER = "b" * 40


def lane(phase: P, lane_id: str = "lane-01", **fields: typing.Any) -> m.Lane:
    values: dict[str, typing.Any] = {
        "uid": f"{lane_id}-u",
        "repo": "r",
        "wis": ("w.md",),
        "phase_since": NOW - 60,
        "created_at": NOW - 600,
        "session_id": "s-1",
    }
    return m.Lane(lane_id=lane_id, phase=phase, **{**values, **fields})


def state(*lanes: m.Lane, **fields: typing.Any) -> m.LoopState:
    return m.LoopState(scheduler_id="x", last_seq=10, lanes={item.lane_id: item for item in lanes}, **fields)


def step(before: m.LoopState, body: typing.Any) -> machine.Transition:
    return machine.step(before, m.Event(seq=before.last_seq + 1, at=NOW, key="k", body=body))


def run(before: m.LoopState, kind: type, *, ok: bool, detail: str = "") -> machine.Transition:
    """outboxにある種類の作用を実行し、結果を畳み込む（runnerの_executeと同じ順）。  pyfltr: allow-comment"""
    (effect,) = [effect for effect in before.outbox.values() if isinstance(effect, kind)]
    started = step(before, m.EffectStarted(effect_id=effect.effect_id)).state
    return step(started, m.EffectFinished(effect_id=effect.effect_id, ok=ok, detail=detail))


def kinds(value: m.LoopState) -> list[str]:
    return [effect.kind for effect in value.outbox.values()]


def accept_pending(base: m.LoopState, verdict: dict[str, typing.Any], *, head: str = HEAD) -> m.LoopState:
    target = base.lanes["lane-01"]
    report = m.LaneReport(lane_id="lane-01", phase="integration_ready", head=head, summary="報告")
    source = m.AcceptInput(
        judgment_id="j-1",
        created_at=NOW,
        kind="accept",
        stage="integration",
        lane=machine.lane_line(target),
        report=report,
        diff_stat="",
        checks=None,
    )
    pending = m.PendingJudgment(
        judgment_id="j-1", kind="accept", subject="lane-01", attempt=1, started_at=NOW, input=source, lane=target.ref()
    )
    return base.model_copy(update={"judgments": {"j-1": pending}})


def judged(result: dict[str, typing.Any], judgment_id: str = "j-1") -> m.JudgmentFinished:
    return m.JudgmentFinished(judgment_id=judgment_id, outcome="ok", result=result)


ABANDON = {"verdict": "abandon", "reasons": ["前提が崩れた"]}
ACCEPT = {"verdict": "accept", "reasons": ["条件を満たす"]}


def test_failed_stop_never_returns_the_wis_and_resuming_restarts_only_the_closing() -> None:
    closing = step(accept_pending(state(lane(P.INTEGRATION_REVIEW)), ABANDON), judged(ABANDON)).state
    assert kinds(closing) == ["stop_worker"]
    for _ in range(machine.ATTEMPTS):
        closing = run(closing, m.StopWorker, ok=False, detail="終了1").state
        assert kinds(closing) == ["stop_worker"]
    stalled = run(closing, m.StopWorker, ok=False, detail="終了1").state
    held = stalled.lanes["lane-01"]
    assert (held.phase, held.resume_phase, held.closing) == (P.ESCALATED, P.CLOSING, "returned")
    assert "finish_lane" not in kinds(stalled)
    (pending,) = stalled.judgments.values()
    retried = step(stalled, judged({"action": "retry", "reason": "再試行"}, pending.judgment_id)).state
    assert retried.lanes["lane-01"].phase is P.CLOSING
    assert kinds(retried)[-1] == "stop_worker" and "start_worker" not in kinds(retried)
    finishing = run(retried, m.StopWorker, ok=True).state
    assert kinds(finishing)[-1] == "finish_lane"


def test_failed_return_keeps_the_lane_and_reports_the_comment_as_failed() -> None:
    request = m.Request(request_id="q1", at=NOW, kind="comment", body="打ち切って", origin="user", channel="serve")
    asked = step(state(lane(P.IMPLEMENTING), selection_paused=False), m.RequestReceived(request=request)).state
    (pending,) = asked.judgments.values()
    action = {"kind": "abandon_lane", "lane_id": "lane-01", "reason": "不要"}
    closing = step(asked, judged({"response": "打ち切る。", "actions": [action]}, pending.judgment_id)).state
    finishing = run(closing, m.StopWorker, ok=True).state
    for _ in range(machine.ATTEMPTS):
        finishing = run(finishing, m.FinishLane, ok=False, detail="WIを受付へ戻せていない").state
    stalled = run(finishing, m.FinishLane, ok=False, detail="WIを受付へ戻せていない")
    assert stalled.state.lanes["lane-01"].phase is P.ESCALATED
    (response,) = [effect.response for effect in stalled.effects if isinstance(effect, m.WriteResponse)]
    assert response.status == "failed"
    assert stalled.state.closed_lanes == () and stalled.state.retained == {}


def test_closing_outcome_is_kept_when_a_stalled_adoption_is_abandoned() -> None:
    integrated = m.LaneReported(
        lane_id="lane-01",
        file="1.json",
        report=m.LaneReport(lane_id="lane-01", phase="integrated", head=HEAD, summary="統合", integrated_head=OTHER),
        facts=m.ReportFacts(head_is_tip=True, integrated_contained=True),
    )
    closing = step(state(lane(P.INTEGRATING, approved_head=HEAD)), integrated).state
    for _ in range(machine.ATTEMPTS + 1):
        closing = run(closing, m.StopWorker, ok=False).state
    (pending,) = closing.judgments.values()
    abandoned = step(closing, judged({"action": "abandon_lane", "reason": "諦める"}, pending.judgment_id)).state
    assert abandoned.lanes["lane-01"].closing == "adopted"
    finishing = run(abandoned, m.StopWorker, ok=True).state
    (finish,) = [effect for effect in finishing.outbox.values() if isinstance(effect, m.FinishLane)]
    assert finish.outcome == "adopted"


def test_the_same_end_seen_by_the_journal_and_the_status_starts_one_successor() -> None:
    ended = m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=True, ended_at=NOW)
    first = step(state(lane(P.IMPLEMENTING)), ended).state
    second = step(first, ended).state
    assert second.lanes["lane-01"].phase is P.IMPLEMENTING
    assert kinds(second) == ["start_worker"] and second.judgments == {}
    started = run(second, m.StartWorker, ok=True, detail="s-2").state
    assert (started.lanes["lane-01"].session_id, started.lanes["lane-01"].session_ended) == ("s-2", False)


def test_a_successor_start_waiting_in_the_outbox_is_dropped_when_the_lane_moves() -> None:
    waiting = step(
        state(lane(P.IMPLEMENTING)), m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=True, ended_at=NOW)
    ).state
    blocked = m.LaneReported(
        lane_id="lane-01",
        file="2.json",
        report=m.LaneReport(
            lane_id="lane-01", phase="blocked", head=HEAD, summary="止まった", blocker=m.Blocker(kind="other", detail="x")
        ),
        facts=m.ReportFacts(head_is_tip=True),
    )
    moved = step(waiting, blocked).state
    assert moved.lanes["lane-01"].phase is P.ESCALATED
    assert "start_worker" not in kinds(moved)


def test_late_comment_judgment_does_not_abandon_a_new_lane_with_the_same_number() -> None:
    old = lane(P.INTEGRATING, approved_head=HEAD)
    request = m.Request(request_id="q1", at=NOW, kind="comment", body="lane-01を止めて", origin="user", channel="serve")
    asked = step(state(old, selection_paused=False), m.RequestReceived(request=request)).state
    (comment,) = asked.judgments.values()
    integrated = m.LaneReported(
        lane_id="lane-01",
        file="1.json",
        report=m.LaneReport(lane_id="lane-01", phase="integrated", head=HEAD, summary="統合", integrated_head=OTHER),
        facts=m.ReportFacts(head_is_tip=True, integrated_contained=True),
    )
    closing = step(asked, integrated).state
    closing = run(closing, m.StopWorker, ok=True).state
    closed = run(closing, m.FinishLane, ok=True).state
    assert "lane-01" not in closed.lanes
    select = m.SelectInput(judgment_id="j-s", created_at=NOW, kind="select", queue=[], lanes=[], free=1, qcd=m.Capacity())
    pending = m.PendingJudgment(judgment_id="j-s", kind="select", subject="all", attempt=1, started_at=NOW, input=select)
    selecting = closed.model_copy(update={"judgments": {**closed.judgments, "j-s": pending}})
    allocation = {"allocations": [{"repo": "r", "wis": ["new.md"], "reason": "新着"}], "summary": "1件"}
    renewed = step(selecting, judged(allocation, "j-s")).state
    assert renewed.lanes["lane-01"].wis == ("new.md",) and renewed.lanes["lane-01"].uid != old.uid
    action = {"kind": "abandon_lane", "lane_id": "lane-01", "reason": "止める"}
    late = step(renewed, judged({"response": "打ち切る。", "actions": [action]}, comment.judgment_id))
    assert late.state.lanes["lane-01"].phase is P.LAUNCHING
    assert not [effect for effect in late.effects if isinstance(effect, m.StopWorker)]
    (response,) = [effect.response for effect in late.effects if isinstance(effect, m.WriteResponse)]
    assert response.status == "failed" and "古い判断" in response.actions[0].detail


def test_effect_result_of_a_replaced_lane_is_ignored() -> None:
    stale = m.StartWorker(effect_id="e-1", lane_id="lane-01", lane_uid="lane-01-old", generation=0)
    before = state(lane(P.LAUNCHING, session_id=None)).model_copy(update={"inflight": {"e-1": stale}})
    after = step(before, m.EffectFinished(effect_id="e-1", ok=True, detail="s-9")).state
    assert after.lanes["lane-01"].phase is P.LAUNCHING and after.lanes["lane-01"].session_id is None


def test_integration_permit_names_the_approved_head_and_a_retry_keeps_its_delivery_id() -> None:
    permitted = step(accept_pending(state(lane(P.INTEGRATION_REVIEW)), ACCEPT), judged(ACCEPT)).state
    (send,) = [effect for effect in permitted.outbox.values() if isinstance(effect, m.SendToLane)]
    assert (send.verb, send.approved_head) == ("統合許可", HEAD)
    retried = run(permitted, m.SendToLane, ok=False, detail="未配送").state
    (again,) = [effect for effect in retried.outbox.values() if isinstance(effect, m.SendToLane)]
    assert again.effect_id != send.effect_id and again.delivery_id == send.delivery_id


def test_integrating_a_head_other_than_the_approved_one_escalates() -> None:
    integrated = m.LaneReported(
        lane_id="lane-01",
        file="1.json",
        report=m.LaneReport(lane_id="lane-01", phase="integrated", head=OTHER, summary="統合", integrated_head=OTHER),
        facts=m.ReportFacts(head_is_tip=True, integrated_contained=True),
    )
    after = step(state(lane(P.INTEGRATING, approved_head=HEAD)), integrated).state
    assert after.lanes["lane-01"].phase is P.ESCALATED and "stop_worker" not in kinds(after)


def _retained(*numbers: int) -> dict[str, m.RetainedLane]:
    return {
        f"lane-{n:02d}": m.RetainedLane(lane_id=f"lane-{n:02d}", uid=f"lane-{n:02d}-u", record_path=f"/l/{n}.json", at=NOW)
        for n in numbers
    }


def test_retained_numbers_stay_reserved_after_the_history_moves_on() -> None:
    history = tuple(
        m.ClosedLane(lane_id=f"lane-{n:02d}", repo="r", wis=("x.md",), outcome="adopted", at=NOW) for n in range(60)
    )
    select = m.SelectInput(judgment_id="j-1", created_at=NOW, kind="select", queue=[], lanes=[], free=1, qcd=m.Capacity())
    pending = m.PendingJudgment(judgment_id="j-1", kind="select", subject="all", attempt=1, started_at=NOW, input=select)
    before = state(selection_paused=False, closed_lanes=history, retained=_retained(1), judgments={"j-1": pending})
    allocation = {"allocations": [{"repo": "r", "wis": ["a.md"], "reason": "古い"}], "summary": "1件"}
    assert sorted(step(before, judged(allocation)).state.lanes) == ["lane-02"]


def test_exhausted_numbers_hold_selection_until_a_retained_lane_is_released() -> None:
    row = m.QueueRow(file="a.md", repo="r", type="AWI", state="inbox", ready=True, priority="normal", summary="a")
    merge = row.model_copy(update={"file": "m.md", "ready": False, "merge_branch": "feature"})
    before = state(selection_paused=False, queue=m.QueueSnapshot(), retained=_retained(*range(1, 100)))
    held = step(before, m.Observed(queue=m.QueueSnapshot(rows=(row, merge)), notices=())).state
    assert held.lanes == {} and held.judgments == {} and held.launched_merges == ()
    assert held.selection_hold is not None
    released = step(held, m.LaneReleased(lane_id="lane-05", uid="lane-05-u")).state
    assert "lane-05" not in released.retained and released.selection_hold is None
    assert [j.kind for j in released.judgments.values()] == ["select"]
