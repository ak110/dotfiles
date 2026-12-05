"""コメントの要求が判断を経て、操作の適用と処置になることを`machine.step`の入出力で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import typing

from agent_toolkit._atk.loop import lane_rules, machine, work
from agent_toolkit._atk.loop import model as m

NOW = 1_800_000_000.0


def request(request_id: str, *, urgent: bool = False, at: float = NOW) -> m.Request:
    return m.Request(
        request_id=request_id, at=at, kind="comment", body="急ぎで止めて", urgent=urgent, origin="user", channel="serve"
    )


def judging(request_id: str, **fields: typing.Any) -> m.LoopState:
    base = m.LoopState(scheduler_id="x", last_seq=10, selection_paused=False, **fields)
    base = base.model_copy(update={"requests": {**base.requests, request_id: request(request_id)}})
    source = m.CommentInput(
        judgment_id="j-1",
        created_at=NOW,
        kind="comment",
        request=base.requests[request_id],
        report=None,
        state=work.summary(base),
        allowed_actions=work.allowed_actions(base),
        repos=["r"],
    )
    pending = m.PendingJudgment(
        judgment_id="j-1",
        kind="comment",
        subject=request_id,
        attempt=1,
        started_at=NOW,
        input=source,
        lanes={key: lane.ref() for key, lane in base.lanes.items()},
    )
    return base.model_copy(update={"judgments": {"j-1": pending}})


def step(before: m.LoopState, body: typing.Any) -> machine.Transition:
    return machine.step(before, m.Event(seq=before.last_seq + 1, at=NOW, key="k", body=body))


def responses(transition: machine.Transition) -> list[m.Response]:
    return [effect.response for effect in transition.effects if isinstance(effect, m.WriteResponse)]


def test_state_actions_apply_at_once_and_the_response_lists_them() -> None:
    result = {
        "response": "選定を止め、上限を1にした。",
        "actions": [{"kind": "pause_selection"}, {"kind": "set_capacity_cap", "max": 1}],
    }

    after = step(judging("q1"), m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result))

    assert after.state.selection_paused is True
    assert after.state.capacity.cap == 1
    assert after.state.requests == {}
    (response,) = responses(after)
    assert (response.status, response.text, response.judgment_id) == ("handled", "選定を止め、上限を1にした。", "j-1")
    assert [(action.kind, action.ok) for action in response.actions] == [("pause_selection", True), ("set_capacity_cap", True)]


def test_queue_actions_run_as_an_effect_and_the_response_waits_for_its_result() -> None:
    result = {
        "response": "起票した。",
        "actions": [
            {"kind": "abort"},
            {"kind": "submit_wi", "repo": "r", "title": "色を変える", "text": "画面の色を変える", "done": "色が変わる"},
        ],
    }

    asked = step(judging("q1"), m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result))

    assert responses(asked) == []
    (effect,) = [effect for effect in asked.effects if isinstance(effect, m.ApplyActions)]
    assert effect.quote == "急ぎで止めて"
    assert [action.kind for action in effect.applied] == ["abort"]
    assert asked.state.mode == "stopped"
    assert asked.state.requests == {}
    running = asked.state.model_copy(update={"outbox": {}, "inflight": {effect.effect_id: effect}})
    detail = json.dumps([{"kind": "submit_wi", "ok": False, "detail": "失敗: 投入を拒否した"}], ensure_ascii=False)

    done = step(running, m.EffectFinished(effect_id=effect.effect_id, ok=True, detail=detail))

    (response,) = responses(done)
    assert response.status == "failed"
    assert [(action.kind, action.ok) for action in response.actions] == [("abort", True), ("submit_wi", False)]


def test_interrupted_queue_actions_return_a_failed_response() -> None:
    effect = m.ApplyActions(
        effect_id="e-1",
        request_id="q1",
        judgment_id="j-1",
        text="起票した。",
        quote="原文",
        applied=(),
        actions=(m.SetPriority(kind="set_priority", file="w.md", level="urgent", reason="急ぎ"),),
    )
    before = m.LoopState(scheduler_id="x", last_seq=10, inflight={"e-1": effect})

    (response,) = responses(step(before, m.EffectFinished(effect_id="e-1", ok=False, detail="途中で止まった")))

    assert response.status == "failed"
    assert response.actions[0].detail == "途中で止まった"


def test_urgent_comment_starts_even_when_the_comment_slots_are_busy() -> None:
    busy = judging("q1")
    busy = busy.model_copy(
        update={
            "judgments": {
                **busy.judgments,
                "j-2": busy.judgments["j-1"].model_copy(update={"judgment_id": "j-2", "subject": "q2"}),
            }
        }
    )

    normal = step(busy, m.RequestReceived(request=request("q3")))
    urgent = step(busy, m.RequestReceived(request=request("q4", urgent=True)))

    assert [effect.kind for effect in normal.effects] == []
    started = [effect.input for effect in urgent.effects if isinstance(effect, m.StartJudgment)]
    assert [source.request.request_id for source in started if isinstance(source, m.CommentInput)] == ["q4"]
    assert len(urgent.effects) == 1


def test_allowed_actions_follow_the_state() -> None:
    paused = m.LoopState(selection_paused=True)
    running = m.LoopState(selection_paused=False)

    assert "pause_selection" not in work.allowed_actions(paused)
    assert {"pause_selection", "abort", "submit_wi", "set_priority"} <= set(work.allowed_actions(running))
    assert "resume_selection" in work.allowed_actions(paused)
    assert "resume_selection" not in work.allowed_actions(running)


def test_lane_actions_are_offered_by_the_lane_phases() -> None:
    lanes = {
        phase.value: m.Lane(
            lane_id=phase.value,
            uid=phase.value,
            repo="r",
            wis=("w.md",),
            phase=phase,
            phase_since=NOW,
            created_at=NOW,
            resume_phase=phase,
            closing="returned" if phase is m.LanePhase.CLOSING else None,
        )
        for phase in (m.LanePhase.ESCALATED, m.LanePhase.IMPLEMENTING, m.LanePhase.CLOSING)
    }

    def allowed(*phases: str) -> set[str]:
        held = {key: lane for key, lane in lanes.items() if key in phases}
        return set(work.allowed_actions(m.LoopState(selection_paused=False, lanes=held)))

    assert {"abandon_lane", "resume_lane"} <= allowed("escalated")
    assert "abandon_lane" in allowed("implementing") and "resume_lane" not in allowed("implementing")
    assert not allowed("closing") & {"abandon_lane", "resume_lane"}
    assert "pause_lane" in allowed("implementing") and "pause_lane" not in allowed("escalated", "closing")
    # 伝言は担当がいるレーンにだけ届けられる。  # pyfltr: allow-comment
    assert "message_lane" not in allowed("implementing")
    lanes["implementing"] = lanes["implementing"].model_copy(update={"session_id": "s-1"})
    assert "message_lane" in allowed("implementing")


def _lane(phase: m.LanePhase, **fields: typing.Any) -> m.Lane:
    values: dict[str, typing.Any] = {"uid": "lane-01-u", **fields}
    return m.Lane(lane_id="lane-01", repo="r", wis=("w.md",), phase=phase, phase_since=NOW, created_at=NOW, **values)


def _finish(before: m.LoopState, kind: str, detail: str = "", outcome: str = "ok") -> machine.Transition:
    """レーンが次に行う操作が`kind`であることを確かめ、その結果を畳み込む。  pyfltr: allow-comment"""
    op = lane_rules.lane_op(before.lanes["lane-01"])
    assert op is not None and op.kind == kind
    return step(before, lane_rules.finished(op, outcome, detail))


def test_abandoning_a_lane_responds_after_the_lane_is_finished() -> None:
    result = {"response": "打ち切る。", "actions": [{"kind": "abandon_lane", "lane_id": "lane-01", "reason": "不要"}]}

    asked = step(
        judging("q1", lanes={"lane-01": _lane(m.LanePhase.IMPLEMENTING, session_id="s-1")}),
        m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result),
    )

    assert responses(asked) == []
    assert asked.state.lanes["lane-01"].phase is m.LanePhase.CLOSING
    stopped = _finish(asked.state, "stop_worker")
    assert responses(stopped) == []
    finished = _finish(stopped.state, "finish_lane")
    (response,) = responses(finished)
    assert (response.status, [(a.kind, a.ok) for a in response.actions]) == ("handled", [("abandon_lane", True)])
    assert finished.state.waiting_responses == {}
    assert [lane.outcome for lane in finished.state.closed_lanes] == ["returned"]


def test_resuming_an_escalated_lane_responds_after_the_worker_gets_the_resume() -> None:
    lane = _lane(m.LanePhase.ESCALATED, session_id="s-1", resume_phase=m.LanePhase.IMPLEMENTING)
    result = {"response": "再開する。", "actions": [{"kind": "resume_lane", "lane_id": "lane-01"}]}

    asked = step(judging("q1", lanes={"lane-01": lane}), m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result))

    assert responses(asked) == []
    assert asked.state.lanes["lane-01"].phase is m.LanePhase.IMPLEMENTING
    (response,) = responses(_finish(asked.state, "send_to_lane"))
    assert (response.status, [(a.kind, a.ok) for a in response.actions]) == ("handled", [("resume_lane", True)])


def test_lane_actions_on_a_lane_that_moved_since_the_judgment_fail_at_once() -> None:
    escalated = _lane(m.LanePhase.ESCALATED, resume_phase=m.LanePhase.IMPLEMENTING)
    before = judging("q1", lanes={"lane-01": escalated})
    moved = before.model_copy(update={"lanes": {"lane-01": _lane(m.LanePhase.IMPLEMENTING, generation=1)}})
    result = {
        "response": "再開する。",
        "actions": [
            {"kind": "resume_lane", "lane_id": "lane-01"},
            {"kind": "abandon_lane", "lane_id": "lane-09", "reason": "x"},
        ],
    }

    asked = step(moved, m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result))

    (response,) = responses(asked)
    assert response.status == "failed"
    assert [(a.kind, a.ok) for a in response.actions] == [("resume_lane", False), ("abandon_lane", False)]
    assert asked.state.lanes["lane-01"].phase is m.LanePhase.IMPLEMENTING


def test_pause_lane_stops_the_worker_and_resume_lane_hands_it_over() -> None:
    working = _lane(m.LanePhase.IMPLEMENTING, session_id="s-1")
    result = {"response": "lane-01を止めた。", "actions": [{"kind": "pause_lane", "lane_id": "lane-01"}]}

    after = step(judging("q1", lanes={"lane-01": working}), m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result))

    paused = after.state.lanes["lane-01"]
    assert (paused.phase, paused.resume_phase) == (m.LanePhase.ESCALATED, m.LanePhase.IMPLEMENTING)
    assert responses(after) == [] and "q1" in after.state.waiting_responses
    assert "resume_lane" in work.allowed_actions(after.state)
    finished = _finish(after.state, "stop_worker")
    (response,) = responses(finished)
    assert response.status == "handled" and response.actions[0].kind == "pause_lane"
    stopped = finished.state
    assert lane_rules.lane_op(stopped.lanes["lane-01"]) is None

    resumed = step(
        judging("q2", lanes=stopped.lanes),
        m.JudgmentFinished(
            judgment_id="j-1",
            outcome="ok",
            result={"response": "再開", "actions": [{"kind": "resume_lane", "lane_id": "lane-01"}]},
        ),
    ).state
    successor = lane_rules.lane_op(resumed.lanes["lane-01"])
    assert isinstance(successor, m.StartWorker) and successor.handoff_from == "s-1"


def test_a_stop_that_keeps_failing_while_paused_asks_the_user_and_keeps_the_pause() -> None:
    """停止を確かめられない一時停止は、判断の再試行に回さず、失敗を応答してユーザーへ上申する。  pyfltr: allow-comment"""
    working = _lane(m.LanePhase.IMPLEMENTING, session_id="s-1")
    result = {"response": "止める。", "actions": [{"kind": "pause_lane", "lane_id": "lane-01"}]}
    state = step(judging("q1", lanes={"lane-01": working}), m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result))
    for _ in range(lane_rules.ATTEMPTS + 1):
        state = _finish(state.state, "stop_worker", "担当s-1が止まっていない（running）", outcome="failed")

    (response,) = responses(state)
    assert response.status == "failed" and response.actions[0].kind == "pause_lane"
    lane = state.state.lanes["lane-01"]
    assert lane.paused and not lane.stopped and lane.phase is m.LanePhase.ESCALATED
    assert lane_rules.lane_op(lane) is None and not state.state.judgments
    assert [line.lane_id for line in state.state.escalations.values()] == ["lane-01"]


def test_resuming_before_the_stop_is_confirmed_closes_the_pause_response_as_failed() -> None:
    working = _lane(m.LanePhase.IMPLEMENTING, session_id="s-1")
    pause = {"response": "止める。", "actions": [{"kind": "pause_lane", "lane_id": "lane-01"}]}
    paused = step(judging("q1", lanes={"lane-01": working}), m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=pause))
    resume = {"response": "再開", "actions": [{"kind": "resume_lane", "lane_id": "lane-01"}]}

    waiting = paused.state.waiting_responses
    later = judging("q2", lanes=paused.state.lanes, waiting_responses=waiting)
    resumed = step(later, m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=resume))

    pause_reply = next(item for item in responses(resumed) if item.request_id == "q1")
    assert pause_reply.status == "failed" and pause_reply.actions[0].kind == "pause_lane"
    assert not resumed.state.lanes["lane-01"].paused


def test_message_lane_answers_after_the_message_is_delivered() -> None:
    working = _lane(m.LanePhase.IMPLEMENTING, session_id="s-1")
    result = {"response": "伝えた。", "actions": [{"kind": "message_lane", "lane_id": "lane-01", "text": "READMEも直して"}]}

    after = step(judging("q1", lanes={"lane-01": working}), m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result))

    send = lane_rules.lane_op(after.state.lanes["lane-01"])
    assert isinstance(send, m.SendToLane)
    assert (send.order.verb, send.order.text) == ("ユーザーからの伝言", "READMEも直して")
    assert responses(after) == [] and "q1" in after.state.waiting_responses
    delivered = _finish(after.state, "send_to_lane")
    (response,) = responses(delivered)
    assert response.status == "handled" and response.actions[0].kind == "message_lane"


def test_message_dropped_by_a_phase_change_fails_the_response() -> None:
    working = _lane(m.LanePhase.IMPLEMENTING, session_id="s-1")
    result = {"response": "伝える。", "actions": [{"kind": "message_lane", "lane_id": "lane-01", "text": "止めて"}]}
    after = step(judging("q1", lanes={"lane-01": working}), m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result))

    blocked = m.LaneReport(
        lane_id="lane-01",
        phase="blocked",
        head="a" * 40,
        summary="止まった",
        blocker=m.Blocker(kind="conflict", detail="統合先と競合"),
    )
    reported = step(
        after.state, m.LaneReported(lane_id="lane-01", file="1.json", report=blocked, facts=m.ReportFacts(head_is_tip=True))
    )

    (response,) = responses(reported)
    assert response.status == "failed"
    assert reported.state.conflicts_at == (NOW,)


def test_pause_lane_applies_in_the_new_phase_when_the_lane_moved_on_during_the_judgment() -> None:
    """判断の間に相が進んでも、新しい相で止められるなら一時停止を適用する（通し試験5）。  pyfltr: allow-comment"""
    planning = _lane(m.LanePhase.PLANNING, session_id="s-1")
    result = {"response": "止める。", "actions": [{"kind": "pause_lane", "lane_id": "lane-01"}]}
    asked = judging("q1", lanes={"lane-01": planning})
    moved = planning.model_copy(update={"phase": m.LanePhase.IMPLEMENTING, "generation": planning.generation + 1})
    after = step(
        asked.model_copy(update={"lanes": {"lane-01": moved}}),
        m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result),
    )

    paused = after.state.lanes["lane-01"]
    assert paused.paused and (paused.phase, paused.resume_phase) == (m.LanePhase.ESCALATED, m.LanePhase.IMPLEMENTING)
    assert responses(after) == [] and "q1" in after.state.waiting_responses


def test_a_stale_lane_action_is_refused_with_the_action_it_did_not_apply() -> None:
    planning = _lane(m.LanePhase.PLANNING, session_id="s-1")
    message = {"response": "伝える。", "actions": [{"kind": "message_lane", "lane_id": "lane-01", "text": "急いで"}]}
    asked = judging("q1", lanes={"lane-01": planning})
    closing = planning.model_copy(update={"phase": m.LanePhase.CLOSING, "generation": planning.generation + 1})
    pause = {"response": "止める。", "actions": [{"kind": "pause_lane", "lane_id": "lane-01"}]}
    for result, expected in ((message, "伝言を届けない"), (pause, "止められる相でない")):
        after = step(
            asked.model_copy(update={"lanes": {"lane-01": closing}}),
            m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result),
        )
        (response,) = responses(after)
        assert response.status == "failed" and expected in response.actions[0].detail
        assert "再開しない" not in response.actions[0].detail
