"""レーンの操作の状態機械。`machine`の遷移から呼ばれ、操作は状態から1つ決める（照合型）。  pyfltr: allow-comment"""

from __future__ import annotations

import typing
from typing import Any

from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop.work import RECENT, Work, is_message

ATTEMPTS = 2
LAUNCH_WAIT_SECONDS = 900.0


def _target(lane: m.Lane) -> dict[str, Any]:
    return {"lane_id": lane.lane_id, "lane_uid": lane.uid, "generation": lane.generation}


def lane_op(lane: m.Lane) -> m.LaneOp | None:
    """レーンの状態から、望む状態へ近づける次の1操作を返す。何もしない時はNone。  pyfltr: allow-comment

    操作はoutboxに積まず、周期ごとにこの関数で決め直す。後任の起動や指示の配送が別々に積まれて食い違うことはない。
    """
    target = _target(lane)
    if lane.phase is m.LanePhase.ESCALATED:
        # ユーザーの一時停止だけは担当を止める。判断待ちのエスカレーションでは担当を残す。  # pyfltr: allow-comment
        # 記録した担当が終わっていても、記録前に起動した後任を起動の記録で確かめるまで止めたとしない。  # pyfltr: allow-comment
        # 停止の成否が確定しなければユーザーへ上申済みで、ユーザーの再開か打ち切りを待つ。  # pyfltr: allow-comment
        if lane.paused and not lane.stopped and not lane.launch_unconfirmed:
            return m.StopWorker(**target)
        return None
    if lane.phase is m.LanePhase.LAUNCHING:
        if not lane.leased:
            return m.AcquireLease(wis=lane.wis, **target)
        if lane.resources is None or not lane.resources.ready:
            return m.CreateLane(repo=lane.repo, wis=lane.wis, **target)
        return m.StartWorker(handoff_from=lane.session_id, **target)
    if lane.phase is m.LanePhase.CLOSING:
        # 記録した担当が終了していても、記録前に起動された担当を起動の記録で確かめてから片付ける。  # pyfltr: allow-comment
        if not lane.stopped:
            return m.StopWorker(**target)
        return m.FinishLane(outcome=lane.closing or "returned", **target)
    alive = lane.session_id is not None and not lane.session_ended
    # 成否不明の指示は上申で止まり、再開後は同じ配送IDの照会として送る（受理済みなら重複が返る）。  # pyfltr: allow-comment
    undelivered = [order for order in (lane.order, lane.nudge) if order is not None and order.delivered_to != lane.session_id]
    if not alive and (lane.phase in m.WORKING_PHASES or undelivered):
        return m.StartWorker(handoff_from=lane.session_id, **target)
    if undelivered:
        return m.SendToLane(order=undelivered[0], **target)
    return None


def op_subject(op: m.LaneOp) -> str:
    """操作の対象。周期の外で動いた操作の結果を、同じ世代の別の指示や引き継ぎと取り違えない。  pyfltr: allow-comment"""
    if isinstance(op, m.SendToLane):
        return op.order.delivery_id
    if isinstance(op, m.StartWorker):
        return op.handoff_from or ""
    return ""


def finished(op: m.LaneOp, outcome: str, detail: str = "", *, resources: m.LaneResources | None = None) -> m.LaneOpFinished:
    """操作の結果。対象（`op_subject`）を添え、今の操作と違う操作の結果を畳み込みで捨てる。  pyfltr: allow-comment"""
    return m.LaneOpFinished(
        lane_id=op.lane_id,
        lane_uid=op.lane_uid,
        generation=op.generation,
        op=op.kind,
        subject=op_subject(op),
        outcome=typing.cast(typing.Any, outcome),
        detail=detail,
        resources=resources,
    )


def lane_op_finished(work: Work, body: m.LaneOpFinished) -> None:
    current = work.state.lanes.get(body.lane_id)
    if current is None or current.uid != body.lane_uid:
        return
    lane = current
    if body.resources is not None and (lane.resources is None or not lane.resources.ready):
        # 作成済みの資源は、相を進める判定と別に記録する。準備未完了の登録も回収の対象にする。  # pyfltr: allow-comment
        # 打ち切りで世代が進んだ後に返った作成の結果でも、回収が番号を予約できるよう資源として持つ。  # pyfltr: allow-comment
        lane = lane.model_copy(update={"resources": body.resources})
        work.put_lane(lane)
    if current.generation != body.generation:
        return
    op = lane_op(current)
    if op is None or op.kind != body.op or op_subject(op) != body.subject:
        # 操作を受け付けた後にレーンの状態が変わった。結果は今の望む状態に属さない。  # pyfltr: allow-comment
        return
    if body.outcome == "pending" and isinstance(op, (m.StartWorker, m.StopWorker)):
        _pending(work, lane, op, body.detail)
        return
    # 起動中の記録を待つ期限は、その操作が起動中以外の結果で終わったら数え直す。  # pyfltr: allow-comment
    lane = lane.model_copy(update={"launch_pending_since": None})
    if body.outcome == "retained" and isinstance(op, m.FinishLane):
        # 統合済みで資源だけが残った。判断は資源を消せないので上申せず閉じ、回収はrunnerが再試行する。  # pyfltr: allow-comment
        _close(work, lane, op, cleanup=body.detail)
        return
    if body.outcome == "ok":
        _lane_op_ok(work, lane, op, body.detail)
        return
    if body.outcome == "gone":
        # 担当が消えていた。終了の事実として持ち、次の周期で後任を起動する。  # pyfltr: allow-comment
        work.put_lane(lane.model_copy(update={"session_ended": True}))
        return
    if body.outcome == "unconfirmed" and isinstance(op, (m.SendToLane, m.StartWorker, m.StopWorker)):
        _unconfirmed(work, lane, op, body.detail)
        return
    if body.outcome == "refused" and isinstance(op, m.StartWorker):
        # 起動の失敗を記録で確かめた。同じ要求IDは二度と通らないので、次は新しい鍵で起動する。  # pyfltr: allow-comment
        lane = lane.model_copy(update={"launches": lane.launches + 1})
    if lane.attempts < ATTEMPTS:
        work.put_lane(lane.model_copy(update={"attempts": lane.attempts + 1}))
    elif lane.paused and isinstance(op, m.StopWorker):
        # 一時停止中の停止の失敗を判断へ回すと、再試行が一時停止を解く。停止未確認として上申する。  # pyfltr: allow-comment
        _unconfirmed(work, lane, op, body.detail or op.kind)
    else:
        work.stall(lane, f"{op.kind}_failed", body.detail or op.kind)


def _pending(work: Work, lane: m.Lane, op: m.StartWorker | m.StopWorker, detail: str) -> None:
    """起動中の記録がある。周期へ戻って次に照会し、期限を超えたら成否不明として上申する。  pyfltr: allow-comment"""
    since = lane.launch_pending_since
    if since is None:
        work.put_lane(lane.model_copy(update={"launch_pending_since": work.now}))
    elif work.now - since > LAUNCH_WAIT_SECONDS:
        waited = f"{int(work.now - since)}秒たっても起動が確定しない: {detail}"
        _unconfirmed(work, lane.model_copy(update={"launch_pending_since": None}), op, waited)


def _unconfirmed(work: Work, lane: m.Lane, op: m.SendToLane | m.StartWorker | m.StopWorker, detail: str) -> None:
    """配送か起動の成否が確定しない。成功にも再送にもせず上申し、同じ記録の照会で解けるまで持ち越す。  pyfltr: allow-comment

    判断は証拠を作れないので、再開の後の照会でも確定しなければユーザーへ上申する（判断の繰り返しを起こさない）。
    """
    if isinstance(op, m.SendToLane):
        again = op.order.unconfirmed_to == lane.session_id
        marked = op.order.model_copy(update={"unconfirmed_to": lane.session_id})
        field = "order" if lane.order is not None and lane.order.delivery_id == marked.delivery_id else "nudge"
        held = lane.model_copy(update={field: marked})
        text = (
            f"担当{lane.session_id}への{op.order.verb}（配送ID {op.order.delivery_id}）の配送が確定しない。"
            "担当の報告か同じIDの照会で受理を確かめるか、担当が終了するまで、別IDで送り直さない"
        )
    else:
        again = lane.launch_unconfirmed
        held = lane.model_copy(update={"launch_unconfirmed": True})
        text = detail
    if again or lane.paused:
        # 一時停止中の停止の不明は判断の再試行では解けないので、すぐユーザーへ上申する。  # pyfltr: allow-comment
        work.lane_settled(lane.lane_id, ok=False, detail=f"レーンが止まった: {text[:200]}")
        # 上申中のレーンはask_userが移さないので、不明の印をここで残す。  # pyfltr: allow-comment
        work.put_lane(held)
        work.ask_user(held, text)
    else:
        work.stall(held, "unconfirmed", text)


def _lane_op_ok(work: Work, lane: m.Lane, op: m.LaneOp, detail: str) -> None:
    if isinstance(op, m.AcquireLease):
        work.put_lane(lane.model_copy(update={"leased": True}))
    elif isinstance(op, m.CreateLane):
        if lane.resources is None or not lane.resources.ready:
            work.stall(lane, "create_lane_failed", f"作成の後に準備を終えた所有登録が無い: {detail[:300]}")
    elif isinstance(op, m.StartWorker):
        # 後任へは相の指示とユーザーの伝言を届け、前任だけへの追い指示は捨てる。  # pyfltr: allow-comment
        nudge = lane.nudge if is_message(lane.nudge) else None
        started = lane.model_copy(
            update={
                "session_id": detail or lane.session_id,
                "session_ended": False,
                "nudge": nudge,
                "launches": lane.launches + 1,
                "launch_unconfirmed": False,
                "stopped": False,
            }
        )
        if lane.phase is m.LanePhase.LAUNCHING:
            planning = work.move(started, m.LanePhase.PLANNING)
            _early_report(work, planning, lane.last_report)
        else:
            work.put_lane(started)
        work.lane_settled(lane.lane_id, ok=True, detail=f"{lane.lane_id}の担当を起動した", kind="resume_lane")
        held = work.state.held_ends.get(started.session_id or "")
        if held is not None:
            # 記録の前に読んだこの担当の終了を、起動した相の終了として当てる。  # pyfltr: allow-comment
            work.update(held_ends={key: value for key, value in work.state.held_ends.items() if key != held.session_id})
            _ended(work, work.state.lanes[lane.lane_id], terminal=held.terminal, fresh=True)
    elif isinstance(op, m.SendToLane):
        delivered = op.order.model_copy(update={"delivered_to": lane.session_id, "unconfirmed_to": None})
        field = "order" if lane.order is not None and lane.order.delivery_id == delivered.delivery_id else "nudge"
        work.put_lane(lane.model_copy(update={field: delivered}))
        kind = "message_lane" if is_message(op.order) else "resume_lane"
        work.lane_settled(lane.lane_id, ok=True, detail=f"{lane.lane_id}の担当へ{op.order.verb}を届けた", kind=kind)
    elif isinstance(op, m.StopWorker):
        # 回収の停止は統合の枠を空ける。一時停止は再開で同じ許可を後任へ届けるので枠を持つ。  # pyfltr: allow-comment
        integration = lane.integration and lane.phase is not m.LanePhase.CLOSING
        work.put_lane(lane.model_copy(update={"stopped": True, "integration": integration, "launch_unconfirmed": False}))
        if lane.paused:
            detail = f"{lane.lane_id}の担当の終了を確かめた。resume_laneで{lane.resume_phase}から再開する"
            work.lane_settled(lane.lane_id, ok=True, detail=detail, kind="pause_lane")
    else:
        _close(work, lane, op, found=detail)


def _close(work: Work, lane: m.Lane, op: m.FinishLane, cleanup: str | None = None, found: str = "") -> None:
    """レーンを閉じる。資源を残したレーンは所有登録が消えるまで番号を予約する。  pyfltr: allow-comment"""
    closed = m.ClosedLane(
        lane_id=lane.lane_id,
        repo=lane.repo,
        wis=lane.wis,
        outcome=op.outcome,
        at=work.now,
        created_at=lane.created_at,
        integration_wait=lane.integration_wait,
    )
    retained = dict(work.state.retained)
    if (op.outcome != "adopted" or cleanup is not None) and lane.record_path is not None:
        retained[lane.lane_id] = m.RetainedLane(
            lane_id=lane.lane_id, uid=lane.uid, record_path=lane.record_path, at=work.now, cleanup=cleanup
        )
    work.update(
        lanes={key: value for key, value in work.state.lanes.items() if key != lane.lane_id},
        closed_lanes=(*work.state.closed_lanes, closed)[-RECENT:],
        retained=retained,
    )
    # 回収の終わりを待つのは打ち切りと、回収の途中で止まったレーンの再開だけである。  # pyfltr: allow-comment
    done = found[:400] or "WIの所在を確かめた（成果を残すため資源は保持）"
    if op.outcome == "adopted":
        done = "資源を回収した" if cleanup is None else f"統合済み。資源の回収は保持し、後で再試行する: {cleanup[:200]}"
    work.lane_settled(lane.lane_id, ok=True, detail=f"{lane.lane_id}の担当を止め、{done}")
    work.maybe_select()


def lane_session(work: Work, body: m.LaneSessionEnded) -> None:
    if body.lane_id is None:
        lane = next((item for item in work.state.lanes.values() if item.session_id == body.session_id), None)
        if lane is None:
            # 起動の結果を記録する前に担当がturnを終えた。読み位置は進むので、起動の記録まで持つ。  # pyfltr: allow-comment
            held = {**work.state.held_ends, body.session_id: body}
            work.update(held_ends=dict(list(held.items())[-RECENT:]))
            return
    else:
        lane = work.state.lanes.get(body.lane_id)
    if lane is None or lane.session_id != body.session_id or lane.session_ended:
        # 同じ終了は待機記録とagents_serverの状態の両方から届きうる。終了済みの担当では数えない。  # pyfltr: allow-comment
        return
    # 前の相のturnの終了が遅れて届いた時は、今の相の作業はまだ終わっていないので数えない。  # pyfltr: allow-comment
    _ended(work, lane, terminal=body.terminal, fresh=not (body.ended_at and body.ended_at < lane.phase_since))


def _ended(work: Work, lane: m.Lane, *, terminal: bool, fresh: bool) -> None:
    """担当の会話の終了。terminalは後任の起動へ、報告の無いturnの終了は続行の追い指示へつなぐ。  pyfltr: allow-comment"""
    nudge = lane.nudge
    # 受け付けなかった報告を出したturnの終了は数えない。理由の追い指示がそのturnの中で届いていれば、  # pyfltr: allow-comment
    # 担当はそれを受けても報告しなかったので数える。  # pyfltr: allow-comment
    answered = lane.answered_turn and (nudge is None or nudge.delivered_to != lane.session_id)
    if lane.answered_turn:
        lane = lane.model_copy(update={"answered_turn": False})
        work.put_lane(lane)
    counted = fresh and lane.phase in m.WORKING_PHASES and not answered
    if not terminal and nudge is not None and nudge.verb == "続行" and nudge.delivered_to != lane.session_id:
        # 届いたと確かめていない続行は、受理済みならこのturnで処理された。同じIDの照会は  # pyfltr: allow-comment
        # 重複で終わり担当を動かさないので、別IDの続行に替える（続行は重ねて届いても害がない）。  # pyfltr: allow-comment
        work.nudge(lane, "続行", nudge.text)
        lane = work.state.lanes[lane.lane_id]
    if terminal:
        # 会話の終了は事実として持つ。後任は相が担当を要する時にlane_opが起動する。  # pyfltr: allow-comment
        ended = lane.model_copy(update={"session_ended": True, "attempts": lane.attempts + int(counted)})
        work.put_lane(ended)
        if counted and ended.attempts >= ATTEMPTS:
            work.stall(ended, "session_ended", f"担当の会話が報告なしに{ended.attempts}回終了した")
        return
    if lane.phase is m.LanePhase.ESCALATED and lane.resume_phase in m.WORKING_PHASES:
        # 上申中にturnを終えた担当は、再開で届く指示が受理済みなら動かない。続行を再開へ持ち越す。  # pyfltr: allow-comment
        if lane.nudge is None:
            work.nudge(lane, "続行", "報告がまだ無い。相の作業を続け、区切りで報告する")
        return
    if not counted:
        return
    if lane.attempts + 1 >= ATTEMPTS:
        work.stall(lane, "session_ended", f"担当の会話が報告なしに{lane.attempts + 1}回終了した")
        return
    work.nudge(
        lane.model_copy(update={"attempts": lane.attempts + 1}), "続行", "報告がまだ無い。相の作業を続け、区切りで報告する"
    )


def _early_report(work: Work, lane: m.Lane, report: m.LaneReport | None) -> None:
    """起動の結果を記録する前に担当が出した報告を、計画の相の報告として適用する。  pyfltr: allow-comment"""
    if report is None:
        return
    if report.phase == "plan_ready":
        work.accept(work.move(lane, m.LanePhase.PLAN_REVIEW, last_report=report), "plan", None)
    elif report.phase == "blocked":
        blocker = report.blocker
        held = lane.model_copy(update={"last_report": report})
        work.stall(held, blocker.kind if blocker else "blocked", blocker.detail if blocker else report.summary)


def lane_released(work: Work, body: m.LaneReleased) -> None:
    kept = work.state.retained.get(body.lane_id)
    if kept is None or kept.uid != body.uid:
        return
    work.update(retained={key: value for key, value in work.state.retained.items() if key != body.lane_id})
    work.maybe_select()
