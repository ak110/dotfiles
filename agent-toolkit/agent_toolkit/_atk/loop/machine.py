"""常駐スケジューラーの状態機械。時計と外部の観測を引数で受け取る純関数だけを置く。  pyfltr: allow-comment

`step`はイベント1件を畳み込み、次の状態と新しく生じた作用を返す。作用は状態の`outbox`へ積み、
実行の開始と終了もイベントとして畳み込むので、どの時点で落ちても記録から同じ状態へ戻る。
`due`は観測と時計から、追記すべきイベントを冪等キーと組で返す。
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from typing import Any, cast

import pydantic

from agent_toolkit._atk.loop import capacity, lane_rules
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import publication_rules as publications
from agent_toolkit._atk.loop.lane_rules import ATTEMPTS
from agent_toolkit._atk.loop.work import RECENT, Work, merges, pausable, reachable, report_id_at, resumable

PHASE_LIMIT_SECONDS = 3 * 3600
SELECT_INTERVAL_SECONDS = 3600


@dataclasses.dataclass(frozen=True)
class Transition:
    state: m.LoopState
    effects: tuple[m.Effect, ...]


def step(state: m.LoopState, event: m.Event) -> Transition:
    work = Work(state.model_copy(update={"last_seq": event.seq}), event)
    _HANDLERS[event.body.kind](work, event.body)
    work.settle()
    return Transition(work.state, tuple(work.effects))


def due(state: m.LoopState, now: float, observed: m.Observed | None, *, report_interval: float) -> list[tuple[str, Any]]:
    events: list[tuple[str, Any]] = []
    if observed is not None and (observed.queue != state.queue or _notices(observed).keys() != state.notices.keys()):
        events.append((f"observed:{state.last_seq}", observed))
    if state.mode != "stopped" and now - state.last_report_at >= report_interval:
        report_id = report_id_at(now)
        events.append((f"report:{report_id}", m.ClockTick(purpose="report", subject=report_id)))
    if state.mode == "running" and not state.selection_paused and now - state.last_select_at >= SELECT_INTERVAL_SECONDS:
        events.append((f"select:{int(now // SELECT_INTERVAL_SECONDS)}", m.ClockTick(purpose="select")))
    events.extend(
        (f"overdue:{lane.uid}:{lane.generation}:{int(lane.overdue_from)}", m.ClockTick(purpose="overdue", subject=lane.lane_id))
        for lane in state.lanes.values()
        if lane.phase in m.WORKING_PHASES
        and not lane.overdue_judged
        and now - max(lane.phase_since, lane.overdue_from) > PHASE_LIMIT_SECONDS
    )
    return events


def machine_checks(report: m.LaneReport, facts: m.ReportFacts) -> m.MachineChecks:
    return m.MachineChecks(
        head_is_tip=facts.head_is_tip,
        review_passed=report.review is not None and report.review.verdict == "pass",
        review_matches_head=report.review is not None and report.review.head == report.head,
        verification_passed=report.verification is not None and report.verification.passed,
    )


def _notices(observed: m.Observed) -> dict[str, m.Item]:
    return {item.id: item for item in observed.notices}


def _run_started(work: Work, body: m.RunStarted) -> None:
    work.update(
        scheduler_id=work.state.scheduler_id or body.scheduler_id,
        mode="running" if work.state.mode == "stopped" else work.state.mode,
        started_at=work.state.started_at or work.now,
        # 配布物の版の変化で起動し直した時は、選定の停止・再開をそのまま引き継ぐ。  # pyfltr: allow-comment
        selection_paused=work.state.selection_paused if body.restarted_from else False,
    )


def _observed(work: Work, body: m.Observed) -> None:
    before = work.state.queue
    merging = {row.file for row in merges(body.queue)}
    work.update(
        queue=body.queue,
        notices=_notices(body),
        launched_merges=tuple(name for name in work.state.launched_merges if name in merging),
    )
    # 最初の観測は起動の選定の時計より後に届くため、既存の待ち行列もここで選定へ回す。  # pyfltr: allow-comment
    if {row.file for row in body.queue.ready()} - {row.file for row in (before.ready() if before else ())}:
        work.maybe_select()


def _clock(work: Work, body: m.ClockTick) -> None:
    if body.purpose == "report":
        work.publish("periodic", body.subject)
    elif body.purpose == "select":
        work.update(last_select_at=work.now)
        work.maybe_select()
    elif (lane := work.state.lanes.get(body.subject)) and lane.phase in m.WORKING_PHASES and not lane.overdue_judged:
        work.put_lane(lane.model_copy(update={"overdue_judged": True}))
        work.escalate(lane, "overdue", f"{lane.phase}の相に{int((work.now - lane.phase_since) // 60)}分とどまっている")


def _request(work: Work, body: m.RequestReceived) -> None:
    request = body.request
    if request.kind == "abort":
        if work.state.mode == "running":
            work.update(mode="draining")
        work.respond(request.request_id, "handled", "新しい選定を止め、統合中のレーンと公開の終了を待って停止する")
    elif request.kind == "abort_cancel":
        if work.state.mode == "draining":
            work.update(mode="running")
            work.respond(request.request_id, "handled", "中断を取り消し、巡回を続ける")
        else:
            work.respond(request.request_id, "rejected", "中断の要求中ではないため、取り消すものが無い")
    else:
        work.update(requests={**work.state.requests, request.request_id: request})


def _lane_report(work: Work, body: m.LaneReported) -> None:
    lane = work.state.lanes.get(body.lane_id)
    report = body.report
    if lane is None or report.lane_id != lane.lane_id:
        return
    # 報告は担当が指示を受けた証拠である。上申中のレーンも、止まった相の報告として受けて上申を解く。  # pyfltr: allow-comment
    phase = lane.resume_phase if lane.phase is m.LanePhase.ESCALATED and lane.resume_phase else lane.phase
    finished = report.phase == "integrated" and body.facts.integrated_contained
    if lane.paused and not finished:
        # 一時停止中に止まる前の担当の報告で相を進めると一時停止が解けるので、統合の完了だけを受ける。  # pyfltr: allow-comment
        # 再開では後任が同じ相の作業を続け、報告し直す。  # pyfltr: allow-comment
        return
    if phase is m.LanePhase.LAUNCHING and report.phase in ("plan_ready", "blocked"):
        # 起動の結果の記録より先に担当が報告した。捨てると担当は指示を待ち続けるので、記録まで持つ。  # pyfltr: allow-comment
        work.put_lane(lane.model_copy(update={"last_report": report}))
        return
    if report.phase == "blocked" and phase in m.WORKING_PHASES:
        lane = lane.model_copy(update={"last_report": report})
        blocker = report.blocker
        if blocker is not None and blocker.kind == "conflict":
            work.update(conflicts_at=(*work.state.conflicts_at, work.now)[-RECENT:])
        work.stall(lane, blocker.kind if blocker else "blocked", blocker.detail if blocker else report.summary)
    elif report.phase == "plan_ready" and phase is m.LanePhase.PLANNING:
        work.accept(work.move(lane, m.LanePhase.PLAN_REVIEW, last_report=report), "plan", None)
    elif report.phase == "integration_ready" and phase is m.LanePhase.IMPLEMENTING:
        checks = machine_checks(report, body.facts)
        if checks.passed():
            work.accept(work.move(lane, m.LanePhase.INTEGRATION_REVIEW, last_report=report), "integration", checks)
        else:
            work.put_lane(lane.model_copy(update={"last_report": report}))
            missing = [name for name, ok in checks.model_dump().items() if not ok]
            work.nudge(
                work.state.lanes[lane.lane_id], "報告の不足", "統合準備の報告が機械検査に通らない: " + "、".join(missing)
            )
    elif report.phase == "integrated" and phase is m.LanePhase.INTEGRATING:
        if report.head != lane.approved_head:
            detail = f"統合したHEAD {report.head}が、統合の検収で承認したHEAD {lane.approved_head}と異なる"
            work.stall(lane.model_copy(update={"last_report": report}), "unapproved_head", detail)
        elif body.facts.integrated_contained:
            work.close(lane.model_copy(update={"last_report": report}), "adopted")
        else:
            work.nudge(lane, "報告の不足", "統合先がintegrated_headを含まない")
    elif lane.phase in m.WORKING_PHASES:
        _unaccepted(work, lane, report)


_ACCEPTED_REPORTS = {
    m.LanePhase.PLANNING: ("plan_ready", "計画を直してplan_readyで報告し直し、実装開始の指示を待つ（実装へ進まない）"),
    m.LanePhase.IMPLEMENTING: ("integration_ready", "実装を続け、integration_readyで報告し直す"),
    m.LanePhase.INTEGRATING: ("integrated", "統合を続け、integratedで報告し直す"),
}


def _unaccepted(work: Work, lane: m.Lane, report: m.LaneReport) -> None:
    """相に合わない報告。理由を担当へ伝え、そのturnの終了を報告なしと数えない。  pyfltr: allow-comment

    繰り返しても相は進まないので、相の期限の超過で上申の判断が起きる。
    """
    expected, hint = _ACCEPTED_REPORTS[lane.phase]
    reason = f"{lane.phase}の相では{report.phase}の報告を受け付けない（受け付けるのは{expected}かblocked）"
    work.nudge(lane.model_copy(update={"last_report": report, "answered_turn": True}), "報告の不足", f"{reason}。{hint}")


def _publication_observed(work: Work, body: m.PublicationObserved) -> None:
    publications.observed(work, body)


def _publication_op(work: Work, body: m.PublicationOpFinished) -> None:
    publications.op_finished(work, body)


def _capacity(work: Work, body: m.CapacityObserved) -> None:
    observed = capacity.window(work.state, work.now, cpu_pressure=body.cpu_pressure, usage_headroom=body.usage_headroom)
    before = work.state.capacity.limit()
    work.update(capacity=capacity.next_capacity(work.state.capacity, observed, work.now))
    if work.state.capacity.limit() > before:
        work.maybe_select()


def _judgment(work: Work, body: m.JudgmentFinished) -> None:
    pending = work.state.judgments.get(body.judgment_id)
    if pending is None:
        return
    lane = work.state.lanes.get(pending.subject)
    if pending.lane is not None and (lane is None or lane.ref() != pending.lane):
        work.expire(pending, running=False)
        return
    work.update(judgments={key: value for key, value in work.state.judgments.items() if key != body.judgment_id})
    result = None
    detail = body.detail
    if body.outcome == "ok":
        try:
            result = m.RESULT_TYPES[pending.kind].model_validate(body.result, context={"input": pending.input})
        except pydantic.ValidationError as error:
            detail = str(error)[:800]
    if result is None:
        _judgment_failed(work, pending, detail or body.outcome)
        return
    _RESULT_HANDLERS[pending.kind](work, pending, result)


def _judgment_failed(work: Work, pending: m.PendingJudgment, detail: str) -> None:
    work.decide(pending, "failed", detail)
    if pending.attempt < ATTEMPTS:
        work.rejudge(pending)
        return
    if pending.kind == "comment":
        work.respond(pending.subject, "failed", f"判断が2回失敗した: {detail[:300]}", pending.judgment_id)
        return
    lane = work.state.lanes.get(pending.subject)
    work.ask_user(lane, f"判断{pending.kind}が2回失敗した: {detail[:300]}")


def _select_result(work: Work, pending: m.PendingJudgment, result: Any) -> None:
    work.decide(pending, "ok", result.summary)
    taken = {wi for lane in work.state.lanes.values() for wi in lane.wis}
    for allocation in result.allocations[: work.state.free()]:
        wis = [wi for wi in allocation.wis if wi not in taken]
        if wis and work.selectable():
            taken.update(wis)
            work.create_lane(allocation.repo, wis)


def _accept_result(work: Work, pending: m.PendingJudgment, result: Any) -> None:
    work.decide(pending, result.verdict, "；".join(result.reasons))
    lane = work.state.lanes.get(pending.subject)
    if lane is None or lane.phase not in m.REVIEW_PHASES:
        return
    plan = lane.phase is m.LanePhase.PLAN_REVIEW
    if result.verdict == "accept":
        if plan:
            work.order(work.move(lane, m.LanePhase.IMPLEMENTING), "実装開始", "計画を検収した。実装を始める")
        else:
            assert isinstance(pending.input, m.AcceptInput)
            accepted = {"accepted": True, "accepted_at": work.now, "approved_head": pending.input.report.head}
            work.put_lane(lane.model_copy(update=accepted))
    elif result.verdict == "revise":
        phase = m.LanePhase.PLANNING if plan else m.LanePhase.IMPLEMENTING
        _, hint = _ACCEPTED_REPORTS[phase]
        work.order(work.move(lane, phase), "レビュー指摘の対応をせよ", f"{result.message}\n{hint}")
    elif result.verdict == "abandon":
        work.close(lane, "returned")
    else:
        work.ask_user(lane, result.question)


def _escalate_result(work: Work, pending: m.PendingJudgment, result: Any) -> None:
    work.decide(pending, result.action, result.reason)
    if pending.publication_uid is not None:
        # 判断の後に同じ鍵の公開が閉じたか起こし直された。前の公開への判断を今の公開へ当てない。  # pyfltr: allow-comment
        publication = work.state.publications.get(pending.subject)
        if publication is not None and publication.uid == pending.publication_uid:
            publications.escalate_result(work, publication, result)
        return
    lane = work.state.lanes.get(pending.subject)
    if result.action == "ask_user":
        work.ask_user(lane, result.question)
    elif lane is None:
        return
    elif result.action == "abandon_lane":
        work.close(lane, "returned")
    elif lane.phase is m.LanePhase.ESCALATED and lane.resume_phase is not None:
        _resume(work, lane, lane.resume_phase)
    elif lane.phase in m.WORKING_PHASES:
        # 相の期限超過で続行を選んだ。次の期限をここから数え直す。  # pyfltr: allow-comment
        work.put_lane(lane.model_copy(update={"overdue_judged": False, "overdue_from": work.now}))


def _resume(work: Work, lane: m.Lane, phase: m.LanePhase) -> None:
    """上申を解いて相へ戻す。指示は種類によらず同じ配送IDのまま持ち越し、届いた指示を別IDで作り直さない。  pyfltr: allow-comment

    相の指示（order）は後任にも届けるので常に持ち越す。追い指示（nudge）は今の担当にまだ届いていなければ持ち越し、
    配送が不明だったものは同じIDの照会で受理を確かめる。届けるものが無い作業の相では、今の担当へ続行を追い指示で送る。
    """
    nudge = lane.nudge if lane.nudge is not None and lane.nudge.delivered_to != lane.session_id else None
    if lane.paused and not lane.stopped:
        # 停止を確かめる前に再開した。停止の応答を待つ一時停止の処置は、停止できなかったとして閉じる。  # pyfltr: allow-comment
        work.lane_settled(lane.lane_id, ok=False, detail="停止を確かめる前に再開した", kind="pause_lane")
    # 止めた担当は終了の事実として持ち、lane_opが後任を起動する。  # pyfltr: allow-comment
    ended = lane.session_ended or lane.stopped
    resumed = work.move(
        lane, phase, resume_phase=None, order=lane.order, nudge=nudge, paused=False, stopped=False, session_ended=ended
    )
    work.update(escalations={key: line for key, line in work.state.escalations.items() if line.lane_id != lane.lane_id})
    if phase in m.REVIEW_PHASES:
        work.accept(resumed, "plan" if phase is m.LanePhase.PLAN_REVIEW else "integration", None)
        return
    order = resumed.order
    undelivered = order is not None and order.delivered_to != resumed.session_id
    if phase in m.WORKING_PHASES and nudge is None and not undelivered and not resumed.session_ended:
        work.nudge(resumed, "続行", "エスカレーションが解けた。相の作業を再開する")
    # 起動・回収の相と、後任が要る相は、lane_opが状態と照合して残りの操作から続ける。  # pyfltr: allow-comment


def _comment_result(work: Work, pending: m.PendingJudgment, result: Any) -> None:
    assert isinstance(pending.input, m.CommentInput)
    quote = pending.input.request.body
    work.decide(pending, "ok", result.response)
    applied: list[m.AppliedAction] = []
    lanes: dict[str, str] = {}
    for action in result.actions:
        if action.kind in m.QUEUE_ACTIONS:
            continue
        if action.kind in _LANE_ACTIONS:
            done = _apply_lane_action(work, pending, action)
            if done is None:
                lanes[action.lane_id] = action.kind
                continue
            applied.append(done)
        else:
            applied.append(_apply_action(work, action))
    queue = tuple(action for action in result.actions if action.kind in m.QUEUE_ACTIONS)
    rows = {row.file: row.priority for row in (work.state.queue.rows if work.state.queue else ())}
    expected = {
        action.file: cast(Any, rows[action.file])
        for action in queue
        if isinstance(action, m.SetPriority) and rows.get(action.file) in ("urgent", "normal")
    }
    if queue:
        work.emit(
            lambda effect_id: m.ApplyActions(
                effect_id=effect_id,
                request_id=pending.subject,
                judgment_id=pending.judgment_id,
                text=result.response,
                quote=quote,
                applied=tuple(applied),
                actions=queue,
                expected_priorities=expected,
            )
        )
    work.update(requests={key: value for key, value in work.state.requests.items() if key != pending.subject})
    waiting = m.WaitingResponse(
        request_id=pending.subject,
        judgment_id=pending.judgment_id,
        text=result.response,
        actions=() if queue else tuple(applied),
        lanes=lanes,
        queue=bool(queue),
    )
    work.respond_when_settled(waiting)


_LANE_ACTIONS = frozenset({"abandon_lane", "resume_lane", "pause_lane", "message_lane"})


def _apply_lane_action(work: Work, pending: m.PendingJudgment, action: Any) -> m.AppliedAction | None:
    """レーンの操作を判断の時点のレーンと照合して作用を積む。作用の終了を待つ時はNoneを返す。  pyfltr: allow-comment"""
    lane = work.state.lanes.get(action.lane_id)
    seen = pending.lanes.get(action.lane_id)
    if lane is None or seen is None or lane.uid != seen.uid:
        detail = f"{action.lane_id}は判断の時点のレーンと別の実体か、稼働中のレーンに無い。古い判断として適用しない"
        return m.AppliedAction(kind=action.kind, ok=False, detail=detail)
    if action.kind == "abandon_lane":
        if lane.closing is not None:
            return m.AppliedAction(kind=action.kind, ok=False, detail=f"{lane.lane_id}は回収中")
        work.close(lane, "returned")
        return None
    # 一時停止は今の相で止められるかで決める（判断の間に相が進んでも、止める意図は変わらない）。  # pyfltr: allow-comment
    if lane.generation != seen.generation and action.kind != "pause_lane":
        refused = "伝言を届けない" if action.kind == "message_lane" else "再開しない"
        detail = f"{lane.lane_id}は判断の後に相が変わった（{lane.phase}）。古い判断として{refused}"
        return m.AppliedAction(kind=action.kind, ok=False, detail=detail)
    if action.kind == "pause_lane":
        if not pausable(lane):
            return m.AppliedAction(kind=action.kind, ok=False, detail=f"{lane.lane_id}は止められる相でない（{lane.phase}）")
        # 停止は起動の不明の有無によらず試し、応答は停止の確認（StopWorkerの成功）か上申まで待つ。  # pyfltr: allow-comment
        work.move(
            lane,
            m.LanePhase.ESCALATED,
            resume_phase=lane.phase,
            paused=True,
            launch_unconfirmed=False,
            launch_pending_since=None,
        )
        return None
    if action.kind == "message_lane":
        if not reachable(lane):
            return m.AppliedAction(kind=action.kind, ok=False, detail=f"{lane.lane_id}に作業中の担当がいない（{lane.phase}）")
        work.nudge(lane, "ユーザーからの伝言", action.text)
        return None
    if not resumable(lane):
        return m.AppliedAction(kind=action.kind, ok=False, detail=f"{lane.lane_id}はエスカレーション中でない（{lane.phase}）")
    assert lane.resume_phase is not None
    _resume(work, lane, lane.resume_phase)
    if lane.resume_phase in m.REVIEW_PHASES:
        return m.AppliedAction(
            kind=action.kind, ok=True, detail=f"{lane.lane_id}を{lane.resume_phase}へ戻し、検収の判断を起こした"
        )
    return None


def _apply_action(work: Work, action: Any) -> m.AppliedAction:
    def done(detail: str, *, ok: bool = True) -> m.AppliedAction:
        return m.AppliedAction(kind=action.kind, ok=ok, detail=detail)

    if action.kind == "pause_selection":
        work.update(selection_paused=True)
        return done("新しい選定を止めた")
    if action.kind == "resume_selection":
        if work.state.mode != "running":
            return done("中断の要求中か停止済みのため、選定を再開しない", ok=False)
        work.update(selection_paused=False)
        work.maybe_select()
        return done("新しい選定を再開した")
    if action.kind == "set_capacity_cap":
        work.update(capacity=work.state.capacity.model_copy(update={"cap": action.max, "changed_at": work.now}))
        return done("並行レーン数の上限を外した" if action.max is None else f"並行レーン数の上限を{action.max}にした")
    if action.kind == "abort":
        if work.state.mode != "running":
            return done("中断の要求中か停止済みのため、何もしない", ok=False)
        work.update(mode="draining")
        return done("新しい選定を止め、統合中のレーンと公開の終了を待って停止する")
    return done(f"{action.kind}はこの段では適用しない", ok=False)


def _actions_finished(work: Work, effect: m.ApplyActions, body: m.EffectFinished) -> None:
    try:
        results = _APPLIED.validate_json(body.detail) if body.ok else []
    except pydantic.ValidationError:
        results = []
    if not results:
        results = [
            m.AppliedAction(kind=action.kind, ok=False, detail=body.detail[:300] or "結果不明") for action in effect.actions
        ]
    waiting = work.state.waiting_responses.get(effect.request_id) or m.WaitingResponse(
        request_id=effect.request_id, judgment_id=effect.judgment_id, text=effect.text
    )
    actions = (*effect.applied, *waiting.actions, *results)
    work.respond_when_settled(waiting.model_copy(update={"actions": actions, "queue": False}))


def _effect_started(work: Work, body: m.EffectStarted) -> None:
    effect = work.state.outbox.get(body.effect_id)
    if effect is None:
        return
    work.update(
        outbox={key: value for key, value in work.state.outbox.items() if key != body.effect_id},
        inflight={**work.state.inflight, body.effect_id: effect},
    )


def _effect_finished(work: Work, body: m.EffectFinished) -> None:
    effect = work.state.inflight.get(body.effect_id) or work.state.outbox.get(body.effect_id)
    if effect is None:
        return
    work.update(
        outbox={key: value for key, value in work.state.outbox.items() if key != body.effect_id},
        inflight={key: value for key, value in work.state.inflight.items() if key != body.effect_id},
    )
    if isinstance(effect, m.ApplyActions):
        _actions_finished(work, effect, body)
        return
    if isinstance(effect, m.StartJudgment) and not body.ok and (pending := work.state.judgments.get(effect.input.judgment_id)):
        work.update(judgments={k: v for k, v in work.state.judgments.items() if k != pending.judgment_id})
        _judgment_failed(work, pending, body.detail or "判断を起動できない")


_APPLIED = pydantic.TypeAdapter(list[m.AppliedAction])
_HANDLERS: dict[str, Callable[[Work, Any], None]] = {
    "run_started": _run_started,
    "observed": _observed,
    "clock": _clock,
    "request": _request,
    "lane_report": _lane_report,
    "lane_released": lane_rules.lane_released,
    "lane_session": lane_rules.lane_session,
    "publication_observed": _publication_observed,
    "publication_op": _publication_op,
    "capacity": _capacity,
    "lane_op": lane_rules.lane_op_finished,
    "judgment": _judgment,
    "effect_started": _effect_started,
    "effect_finished": _effect_finished,
}
_RESULT_HANDLERS: dict[str, Callable[[Work, m.PendingJudgment, Any], None]] = {
    "select": _select_result,
    "accept": _accept_result,
    "escalate": _escalate_result,
    "comment": _comment_result,
}
