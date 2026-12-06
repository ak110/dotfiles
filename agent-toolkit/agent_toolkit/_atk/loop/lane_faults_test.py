"""外部作用の失敗、同じ終了の重複、番号の再利用でレーンが誤った工程へ進まないことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import typing

import pytest

from agent_toolkit._atk.loop import lane_rules, machine, work
from agent_toolkit._atk.loop import model as m

P = m.LanePhase
NOW = 1_800_000_000.0
HEAD = "a" * 40
OTHER = "b" * 40
RESOURCES = m.LaneResources(record_path="/nonexistent/lane.json", repo_path="/repo", worktree="/wt", branch="b", ready=True)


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


def run(before: m.LoopState, kind: str, outcome: typing.Any = "ok", detail: str = "") -> machine.Transition:
    """レーンの次の操作が`kind`であることを確かめ、その結果を畳み込む（runnerと同じ順）。  pyfltr: allow-comment"""
    op = lane_rules.lane_op(before.lanes["lane-01"])
    assert op is not None and op.kind == kind
    return step(before, lane_rules.finished(op, outcome, detail))


def kinds(value: m.LoopState) -> list[str]:
    """積んだ作用と、各レーンが次に行う操作の種類。  pyfltr: allow-comment"""
    ops = [op.kind for lane in value.lanes.values() if (op := lane_rules.lane_op(lane)) is not None]
    return [effect.kind for effect in value.outbox.values()] + ops


def next_op(value: m.LoopState) -> str | None:
    op = lane_rules.lane_op(value.lanes["lane-01"])
    return op.kind if op is not None else None


def drive(before: m.LoopState, execute: typing.Callable[[m.LaneOp, m.Lane], tuple[str, str]]) -> m.LoopState:
    """runnerと同じく、レーンの操作が無くなるまで決めて実行し、結果を畳み込む。  pyfltr: allow-comment"""
    current = before
    for _ in range(20):
        op = next((op for lane in current.lanes.values() if (op := lane_rules.lane_op(lane)) is not None), None)
        if op is None:
            return current
        outcome, detail = execute(op, current.lanes[op.lane_id])
        current = step(current, lane_rules.finished(op, outcome, detail)).state
    raise AssertionError("レーンの操作が収束しない")


class Worker:
    """担当の起動と送信を記録する偽の実行器。起動ごとに新しい会話IDを返す。  pyfltr: allow-comment"""

    def __init__(self, send_outcome: str = "ok") -> None:
        self.started: list[str] = []
        self.sent: list[tuple[str | None, str, str]] = []
        self.send_outcome = send_outcome

    def __call__(self, op: m.LaneOp, current: m.Lane) -> tuple[str, str]:
        if isinstance(op, m.StartWorker):
            self.started.append(f"s-{len(self.started) + 2}")
            return "ok", self.started[-1]
        if isinstance(op, m.SendToLane):
            self.sent.append((current.session_id, op.order.verb, op.order.delivery_id))
            return self.send_outcome, ""
        return "ok", ""


def accept_pending(base: m.LoopState, verdict: dict[str, typing.Any], *, head: str = HEAD) -> m.LoopState:
    target = base.lanes["lane-01"]
    report = m.LaneReport(lane_id="lane-01", phase="integration_ready", head=head, summary="報告")
    source = m.AcceptInput(
        judgment_id="j-1",
        created_at=NOW,
        kind="accept",
        stage="integration",
        lane=work.lane_line(target),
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
    for _ in range(lane_rules.ATTEMPTS):
        closing = run(closing, "stop_worker", "failed", "終了1").state
        assert kinds(closing) == ["stop_worker"]
    stalled = run(closing, "stop_worker", "failed", "終了1").state
    held = stalled.lanes["lane-01"]
    assert (held.phase, held.resume_phase, held.closing) == (P.ESCALATED, P.CLOSING, "returned")
    assert "finish_lane" not in kinds(stalled)
    (pending,) = stalled.judgments.values()
    retried = step(stalled, judged({"action": "retry", "reason": "再試行"}, pending.judgment_id)).state
    assert retried.lanes["lane-01"].phase is P.CLOSING
    assert next_op(retried) == "stop_worker"
    finishing = run(retried, "stop_worker").state
    assert next_op(finishing) == "finish_lane"


def _stalled_closing() -> m.LoopState:
    """打ち切りの回収で、WIを返す処置に再試行の上限まで失敗して判断へ上申したレーン。  pyfltr: allow-comment"""
    closing = step(accept_pending(state(lane(P.INTEGRATION_REVIEW)), ABANDON), judged(ABANDON)).state
    finishing = run(closing, "stop_worker").state
    for _ in range(lane_rules.ATTEMPTS + 1):
        finishing = run(finishing, "finish_lane", "failed", "WIの処置先を確かめられない").state
    return finishing


@pytest.mark.parametrize("action", ["abandon_lane", "retry"])
def test_the_same_stall_after_a_judgment_goes_to_the_user_instead_of_another_judgment(action: str) -> None:
    """euryaleの試走: 回収の失敗に判断がabandon_lane（回収のやり直し）を選び続けた。  pyfltr: allow-comment"""
    stalled = _stalled_closing()
    (pending,) = stalled.judgments.values()
    again = step(stalled, judged({"action": action, "reason": "打ち切る"}, pending.judgment_id)).state
    assert again.lanes["lane-01"].phase is P.CLOSING
    finishing = run(again, "stop_worker").state
    for _ in range(lane_rules.ATTEMPTS):
        finishing = run(finishing, "finish_lane", "failed", "WIの処置先を確かめられない").state
    asked = run(finishing, "finish_lane", "failed", "WIの処置先を確かめられない")
    held = asked.state.lanes["lane-01"]
    assert (held.phase, held.resume_phase) == (P.ESCALATED, P.CLOSING)
    assert asked.state.judgments == {}
    (line,) = asked.state.escalations.values()
    assert "finish_lane_failed" in line.question
    resumed = step(asked.state, _resume(held)).state
    assert next_op(resumed) == "stop_worker"
    closed = run(run(resumed, "stop_worker").state, "finish_lane").state
    assert "lane-01" not in closed.lanes


def test_a_stall_in_another_phase_is_judged_again() -> None:
    """同じ原因でも、相が進んだ後の止まり方は新しい止まり方として判断へ回す。  pyfltr: allow-comment"""
    working = lane(P.PLANNING, attempts=lane_rules.ATTEMPTS, session_ended=True)
    stalled = run(state(working), "start_worker", "failed", "起動できない").state
    (pending,) = stalled.judgments.values()
    resumed = step(stalled, judged({"action": "retry", "reason": "再試行"}, pending.judgment_id)).state
    assert resumed.lanes["lane-01"].judged_stall == ("start_worker_failed", P.PLANNING, "起動できない")
    started = run(resumed, "start_worker", detail="s-2").state
    report = m.LaneReport(lane_id="lane-01", phase="plan_ready", head=HEAD, summary="計画")
    facts = m.ReportFacts(head_is_tip=True)
    moved = step(started, m.LaneReported(lane_id="lane-01", file="r.json", report=report, facts=facts)).state
    assert moved.lanes["lane-01"].phase is P.PLAN_REVIEW and moved.lanes["lane-01"].judged_stall is None


def _conflict(target: str, file: str) -> m.LaneReported:
    blocker = m.Blocker(kind="conflict", detail=f"{target}が統合先と競合する")
    report = m.LaneReport(lane_id="lane-01", phase="blocked", head=HEAD, summary="競合", blocker=blocker)
    return m.LaneReported(lane_id="lane-01", file=file, report=report, facts=m.ReportFacts(head_is_tip=True))


@pytest.mark.parametrize(("second", "judged_again"), [("a.py", False), ("b.py", True)], ids=["同じ対象", "別の対象"])
def test_only_the_same_failure_on_the_same_target_skips_the_judgment(second: str, judged_again: bool) -> None:
    """独立コンテキストレビューの指摘: 対象が違えば同種の障害でも判断の再試行を潰さない。  pyfltr: allow-comment"""
    stalled = step(state(lane(P.IMPLEMENTING)), _conflict("a.py", "1.json")).state
    (pending,) = stalled.judgments.values()
    resumed = step(stalled, judged({"action": "retry", "reason": "再試行"}, pending.judgment_id)).state
    assert resumed.lanes["lane-01"].phase is P.IMPLEMENTING
    again = step(resumed, _conflict(second, "2.json")).state
    assert again.lanes["lane-01"].phase is P.ESCALATED
    assert (len(again.judgments), len(again.escalations)) == ((1, 0) if judged_again else (0, 1))


def test_closing_reports_where_each_wi_went() -> None:
    """独立コンテキストレビューの指摘: 保留のWIを受付へ戻したと偽らず、所在と再開の方法を伝える。  pyfltr: allow-comment"""
    working = lane(P.IMPLEMENTING)
    closing = step(state(working, selection_paused=False), _abandon(working)).state
    finishing = run(closing, "stop_worker").state
    found = "WIの所在を確かめた（担当が保留したため受付へ戻していない（再開は`atk wi unhold`）: ['w.md']）"
    closed = run(finishing, "finish_lane", "ok", found)
    (response,) = [effect.response for effect in closed.effects if isinstance(effect, m.WriteResponse)]
    assert response.status == "handled" and found in response.text and "受付へ戻した" not in response.text


def test_a_stall_of_a_paused_lane_goes_to_the_user() -> None:
    """一時停止中の統合の報告で止まったレーンを判断へ回すと、判断の再試行が一時停止を解く。  pyfltr: allow-comment"""
    paused = lane(P.ESCALATED, resume_phase=P.INTEGRATING, paused=True, approved_head=HEAD, stopped=True)
    report = m.LaneReport(lane_id="lane-01", phase="integrated", head=OTHER, summary="統合", integrated_head=OTHER)
    facts = m.ReportFacts(head_is_tip=True, integrated_contained=True)
    reported = step(state(paused), m.LaneReported(lane_id="lane-01", file="1.json", report=report, facts=facts))
    held = reported.state.lanes["lane-01"]
    assert held.paused and held.phase is P.ESCALATED and reported.state.judgments == {}
    assert len(reported.state.escalations) == 1


def _resume(target: m.Lane) -> m.RequestReceived:
    action = m.ResumeLane(kind="resume_lane", lane_id=target.lane_id)
    return m.RequestReceived(request=m.Request(request_id="q2", at=NOW, kind="action", action=action, lane=target.ref()))


def _abandon(target: m.Lane) -> m.RequestReceived:
    action = m.AbandonLane(kind="abandon_lane", lane_id=target.lane_id, reason="不要")
    return m.RequestReceived(request=m.Request(request_id="q1", at=NOW, kind="action", action=action, lane=target.ref()))


def test_failed_return_keeps_the_lane_and_reports_the_request_as_failed() -> None:
    working = lane(P.IMPLEMENTING)
    closing = step(state(working, selection_paused=False), _abandon(working)).state
    finishing = run(closing, "stop_worker").state
    for _ in range(lane_rules.ATTEMPTS):
        finishing = run(finishing, "finish_lane", "failed", "WIを受付へ戻せていない").state
    stalled = run(finishing, "finish_lane", "failed", "WIを受付へ戻せていない")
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
    for _ in range(lane_rules.ATTEMPTS + 1):
        closing = run(closing, "stop_worker", "failed").state
    (pending,) = closing.judgments.values()
    abandoned = step(closing, judged({"action": "abandon_lane", "reason": "諦める"}, pending.judgment_id)).state
    assert abandoned.lanes["lane-01"].closing == "adopted"
    finishing = run(abandoned, "stop_worker").state
    finish = lane_rules.lane_op(finishing.lanes["lane-01"])
    assert isinstance(finish, m.FinishLane) and finish.outcome == "adopted"


def test_the_same_end_seen_by_the_journal_and_the_status_starts_one_successor() -> None:
    ended = m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=True, ended_at=NOW)
    first = step(state(lane(P.IMPLEMENTING)), ended).state
    second = step(first, ended).state
    assert second.lanes["lane-01"].phase is P.IMPLEMENTING
    assert kinds(second) == ["start_worker"] and second.judgments == {}
    started = run(second, "start_worker", detail="s-2").state
    assert (started.lanes["lane-01"].session_id, started.lanes["lane-01"].session_ended) == ("s-2", False)


def test_an_ended_worker_is_not_replaced_while_the_lane_waits_for_escalation() -> None:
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
    assert moved.lanes["lane-01"].phase is P.ESCALATED and moved.lanes["lane-01"].session_ended
    assert "start_worker" not in kinds(moved)


def test_a_request_for_a_closed_lane_does_not_abandon_a_new_lane_with_the_same_number() -> None:
    old = lane(P.INTEGRATING, approved_head=HEAD)
    asked = state(old, selection_paused=False)
    integrated = m.LaneReported(
        lane_id="lane-01",
        file="1.json",
        report=m.LaneReport(lane_id="lane-01", phase="integrated", head=HEAD, summary="統合", integrated_head=OTHER),
        facts=m.ReportFacts(head_is_tip=True, integrated_contained=True),
    )
    closing = step(asked, integrated).state
    closing = run(closing, "stop_worker").state
    closed = run(closing, "finish_lane").state
    assert "lane-01" not in closed.lanes
    select = m.SelectInput(judgment_id="j-s", created_at=NOW, kind="select", queue=[], lanes=[], free=1, qcd=m.Capacity())
    pending = m.PendingJudgment(judgment_id="j-s", kind="select", subject="all", attempt=1, started_at=NOW, input=select)
    selecting = closed.model_copy(update={"judgments": {**closed.judgments, "j-s": pending}})
    allocation = {"allocations": [{"repo": "r", "wis": ["new.md"], "reason": "新着"}], "summary": "1件"}
    renewed = step(selecting, judged(allocation, "j-s")).state
    assert renewed.lanes["lane-01"].wis == ("new.md",) and renewed.lanes["lane-01"].uid != old.uid
    late = step(renewed, _abandon(old))
    assert late.state.lanes["lane-01"].phase is P.LAUNCHING
    assert [effect.kind for effect in late.effects] == ["write_response"] and next_op(late.state) == "acquire_lease"
    (response,) = [effect.response for effect in late.effects if isinstance(effect, m.WriteResponse)]
    assert response.status == "failed" and "別の実体" in response.actions[0].detail


def test_op_result_of_a_replaced_lane_or_an_earlier_state_is_ignored() -> None:
    before = state(lane(P.LAUNCHING, session_id=None, leased=True))
    replaced = m.LaneOpFinished(lane_id="lane-01", lane_uid="lane-01-old", generation=0, op="create_lane", outcome="ok")
    assert step(before, replaced).state == before.model_copy(update={"last_seq": 11})
    earlier = m.LaneOpFinished(lane_id="lane-01", lane_uid="lane-01-u", generation=0, op="acquire_lease", outcome="failed")
    assert step(before, earlier).state.lanes["lane-01"] == before.lanes["lane-01"]


def test_integration_permit_names_the_approved_head_and_a_retry_keeps_its_delivery_id() -> None:
    permitted = step(accept_pending(state(lane(P.INTEGRATION_REVIEW)), ACCEPT), judged(ACCEPT)).state
    send = lane_rules.lane_op(permitted.lanes["lane-01"])
    assert isinstance(send, m.SendToLane)
    assert (send.order.verb, send.order.approved_head) == ("統合許可", HEAD)
    retried = run(permitted, "send_to_lane", "failed", "未配送").state
    again = lane_rules.lane_op(retried.lanes["lane-01"])
    assert isinstance(again, m.SendToLane) and again.order.delivery_id == send.order.delivery_id


def test_a_successor_receives_a_pending_permit_once_under_the_same_delivery_id() -> None:
    """再レビュー#1: 統合許可が未配送のまま前任が終了しても、後任へ1回だけ届く。  pyfltr: allow-comment"""
    permitted = step(accept_pending(state(lane(P.INTEGRATION_REVIEW)), ACCEPT), judged(ACCEPT)).state
    ended = step(permitted, m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=True, ended_at=NOW)).state
    worker = Worker()
    settled = drive(ended, worker)
    order = settled.lanes["lane-01"].order
    assert order is not None and worker.started == ["s-2"]
    assert worker.sent == [("s-2", "統合許可", order.delivery_id)]
    assert order.delivered_to == "s-2"


def test_a_report_read_after_the_worker_ended_still_gets_a_successor_for_the_next_phase() -> None:
    """再レビュー#4: 終了の記録の後に報告を先に取り込んでも、次の相で後任を起動して許可を送る。  pyfltr: allow-comment"""
    ended = step(
        state(lane(P.IMPLEMENTING)), m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=True, ended_at=NOW)
    ).state
    ready = m.LaneReported(
        lane_id="lane-01",
        file="3.json",
        report=m.LaneReport(
            lane_id="lane-01",
            phase="integration_ready",
            head=HEAD,
            summary="準備",
            review=m.ReviewEvidence(verdict="pass", record="/r.md", head=HEAD),
            verification=m.VerificationEvidence(commands=[["make", "test"]], passed=True, record="/v.out"),
        ),
        facts=m.ReportFacts(head_is_tip=True),
    )
    reviewing = step(ended, ready).state
    assert reviewing.lanes["lane-01"].phase is P.INTEGRATION_REVIEW and kinds(reviewing) == ["start_judgment"]
    (pending,) = reviewing.judgments.values()
    permitted = step(reviewing.model_copy(update={"outbox": {}}), judged(ACCEPT, pending.judgment_id)).state
    assert permitted.lanes["lane-01"].phase is P.INTEGRATING
    worker = Worker()
    drive(permitted, worker)
    assert worker.started == ["s-2"] and [verb for _, verb, _ in worker.sent] == ["統合許可"]


def _unconfirmed_permit() -> tuple[m.LoopState, m.Order, Worker]:
    """統合許可を送り、配送の成否が確定しない（受理の直後に応答を失った）状態を作る。  pyfltr: allow-comment"""
    permitted = step(accept_pending(state(lane(P.INTEGRATION_REVIEW)), ACCEPT), judged(ACCEPT)).state
    worker = Worker(send_outcome="unconfirmed")
    held = drive(permitted, worker)
    order = held.lanes["lane-01"].order
    assert order is not None and len(worker.sent) == 1
    return held, order, worker


def test_an_unconfirmed_permit_escalates_at_once_and_a_retry_queries_the_same_id() -> None:
    """未確定の指示は上申をまたいで保持し、判断の再試行は同じ配送IDの照会で受理を確かめる。  pyfltr: allow-comment"""
    held, order, worker = _unconfirmed_permit()
    escalated = held.lanes["lane-01"]
    assert (escalated.phase, escalated.resume_phase) == (P.ESCALATED, P.INTEGRATING)
    assert escalated.order == order.model_copy(update={"unconfirmed_to": "s-1"})
    (pending,) = held.judgments.values()
    assert isinstance(pending.input, m.EscalateInput) and order.delivery_id in pending.input.problem.detail
    retried = step(held, judged({"action": "retry", "reason": "照会する"}, pending.judgment_id)).state
    query = lane_rules.lane_op(retried.lanes["lane-01"])
    assert isinstance(query, m.SendToLane) and query.order.delivery_id == order.delivery_id
    delivered = run(retried, "send_to_lane", "ok", "delivery=reply_duplicate").state
    after = delivered.lanes["lane-01"]
    assert after.order is not None and (after.order.delivered_to, after.order.unconfirmed_to) == ("s-1", None)
    assert lane_rules.lane_op(after) is None and worker.sent == [("s-1", "統合許可", order.delivery_id)]


def test_a_query_still_unconfirmed_asks_the_user_and_a_user_resume_queries_again() -> None:
    """照会でも確定しなければユーザーへ上申し、ユーザー経由の再開でも同じIDを照会する。  pyfltr: allow-comment"""
    held, order, _worker = _unconfirmed_permit()
    (pending,) = held.judgments.values()
    retried = step(held, judged({"action": "retry", "reason": "照会する"}, pending.judgment_id)).state
    asked = run(retried, "send_to_lane", "unconfirmed", "delivery=reply_ambiguous").state
    lane_now = asked.lanes["lane-01"]
    assert lane_now.phase is P.ESCALATED and asked.judgments == {}
    assert [line.lane_id for line in asked.escalations.values()] == ["lane-01"]
    assert lane_now.order is not None and lane_now.order.delivery_id == order.delivery_id
    resume = m.ResumeLane(kind="resume_lane", lane_id="lane-01")
    request = m.Request(request_id="q1", at=NOW, kind="action", action=resume, lane=lane_now.ref())
    resumed = step(asked.model_copy(update={"selection_paused": True}), m.RequestReceived(request=request)).state
    query = lane_rules.lane_op(resumed.lanes["lane-01"])
    assert isinstance(query, m.SendToLane) and query.order.delivery_id == order.delivery_id
    assert resumed.escalations == {}


def test_a_report_while_escalated_is_the_evidence_that_the_permit_was_received() -> None:
    """未確定の統合許可の上申中に統合の報告が届けば、受理の証拠として回収へ進む。  pyfltr: allow-comment"""
    held, _order, _worker = _unconfirmed_permit()
    integrated = m.LaneReported(
        lane_id="lane-01",
        file="1.json",
        report=m.LaneReport(lane_id="lane-01", phase="integrated", head=HEAD, summary="統合", integrated_head=OTHER),
        facts=m.ReportFacts(head_is_tip=True, integrated_contained=True),
    )
    closing = step(held, integrated).state
    assert closing.lanes["lane-01"].phase is P.CLOSING and closing.lanes["lane-01"].closing == "adopted"
    assert closing.judgments == {} and closing.escalations == {}


def test_after_the_worker_ends_the_unconfirmed_permit_goes_to_the_successor_once() -> None:
    held, order, worker = _unconfirmed_permit()
    ended = step(held, m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=True, ended_at=NOW)).state
    (pending,) = ended.judgments.values()
    retried = step(ended, judged({"action": "retry", "reason": "後任へ"}, pending.judgment_id)).state
    worker.send_outcome = "ok"
    settled = drive(retried, worker)
    assert worker.sent == [("s-1", "統合許可", order.delivery_id), ("s-2", "統合許可", order.delivery_id)]
    assert settled.lanes["lane-01"].order is not None and settled.lanes["lane-01"].order.delivered_to == "s-2"


def test_retrying_an_overdue_phase_rearms_its_deadline() -> None:
    """再レビュー#3: 相の期限超過の判断で続行を選んでも、次の期限で再び上申する。  pyfltr: allow-comment"""

    def overdue_ticks(value: m.LoopState, now: float) -> list[tuple[str, typing.Any]]:
        return [(key, body) for key, body in machine.due(value, now, None, report_interval=10**9) if key.startswith("overdue:")]

    working = state(lane(P.IMPLEMENTING, phase_since=NOW - machine.PHASE_LIMIT_SECONDS - 60))
    ((key, tick),) = overdue_ticks(working, NOW)
    overdue = step(working, tick).state
    (pending,) = overdue.judgments.values()
    continued = step(overdue, judged({"action": "retry", "reason": "続ける"}, pending.judgment_id)).state
    assert overdue_ticks(continued, NOW + 60) == []
    ((again, _),) = overdue_ticks(continued, NOW + machine.PHASE_LIMIT_SECONDS + 60)
    assert again != key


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


def test_a_turn_end_read_before_the_launch_was_recorded_continues_the_new_worker() -> None:
    """再レビュー#2: 起動の結果を記録する前に読んだturnの終了を、起動の記録で照合して続行を送る。  pyfltr: allow-comment"""
    launching = state(lane(P.LAUNCHING, session_id=None, leased=True, resources=RESOURCES))
    early = m.LaneSessionEnded(lane_id=None, session_id="s-2", terminal=False, ended_at=NOW - 30)
    held = step(launching, early).state
    assert held.held_ends.keys() == {"s-2"} and held.lanes["lane-01"].phase is P.LAUNCHING
    started = run(held, "start_worker", detail="s-2").state
    current = started.lanes["lane-01"]
    assert started.held_ends == {} and current.phase is P.PLANNING and current.session_id == "s-2"
    assert current.nudge is not None and current.nudge.verb == "続行" and next_op(started) == "send_to_lane"


def test_a_turn_end_during_escalation_carries_a_continue_into_the_resume() -> None:
    """上申中にturnを終えた担当へは、再開で続行を届ける（届いた指示の再送では動き出さない）。  pyfltr: allow-comment"""
    escalated = lane(P.ESCALATED, resume_phase=P.INTEGRATING, approved_head=HEAD)
    after = step(state(escalated), m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=False, ended_at=NOW))
    nudge = after.state.lanes["lane-01"].nudge
    assert nudge is not None and nudge.verb == "続行" and after.state.lanes["lane-01"].phase is P.ESCALATED


def test_a_turn_end_after_an_unrecorded_continue_resends_it_under_a_new_id() -> None:
    """受理を記録できなかった続行の後のturnの終了は、別IDの続行を残す（同じIDの照会は重複で終わる）。  pyfltr: allow-comment"""
    sent = m.Order(delivery_id="lane-01-u-g1-n1", verb="続行", text="続ける", unconfirmed_to="s-1")
    escalated = lane(P.ESCALATED, resume_phase=P.IMPLEMENTING, nudge=sent, nudges=1)
    after = step(state(escalated), m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=False, ended_at=NOW))
    nudge = after.state.lanes["lane-01"].nudge
    assert nudge is not None and nudge.verb == "続行" and nudge.delivery_id != sent.delivery_id
    assert nudge.unconfirmed_to is None and nudge.delivered_to is None
