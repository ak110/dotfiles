"""受付箱の操作の要求が、判断を経ずに適用と処置になることを`machine.step`の入出力で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import typing

import pydantic
import pytest

from agent_toolkit._atk.loop import lane_rules, machine
from agent_toolkit._atk.loop import model as m

NOW = 1_800_000_000.0


def action(request_id: str, operation: typing.Any, lane: m.Lane | None = None) -> m.RequestReceived:
    request = m.Request(
        request_id=request_id, at=NOW, kind="action", action=operation, lane=lane.ref() if lane is not None else None
    )
    return m.RequestReceived(request=request)


def loop(**fields: typing.Any) -> m.LoopState:
    return m.LoopState(scheduler_id="x", last_seq=10, selection_paused=False).model_copy(update=fields)


def step(before: m.LoopState, body: typing.Any) -> machine.Transition:
    return machine.step(before, m.Event(seq=before.last_seq + 1, at=NOW, key="k", body=body))


def responses(transition: machine.Transition) -> list[m.Response]:
    return [effect.response for effect in transition.effects if isinstance(effect, m.WriteResponse)]


def _lane(phase: m.LanePhase, **fields: typing.Any) -> m.Lane:
    values: dict[str, typing.Any] = {"uid": "lane-01-u", **fields}
    return m.Lane(lane_id="lane-01", repo="r", wis=("w.md",), phase=phase, phase_since=NOW, created_at=NOW, **values)


def _finish(before: m.LoopState, kind: str, detail: str = "", outcome: str = "ok") -> machine.Transition:
    """レーンが次に行う操作が`kind`であることを確かめ、その結果を畳み込む。  pyfltr: allow-comment"""
    op = lane_rules.lane_op(before.lanes["lane-01"])
    assert op is not None and op.kind == kind
    return step(before, lane_rules.finished(op, outcome, detail))


PAUSE = m.PauseLane(kind="pause_lane", lane_id="lane-01")
RESUME = m.ResumeLane(kind="resume_lane", lane_id="lane-01")


def test_state_actions_apply_at_once_without_a_judgment() -> None:
    paused = step(loop(), action("q1", m.PauseSelection(kind="pause_selection")))
    capped = step(paused.state, action("q2", m.SetCapacityCap(kind="set_capacity_cap", max=1)))

    assert capped.state.selection_paused is True and capped.state.capacity.cap == 1
    assert not paused.state.judgments and not capped.state.judgments
    (first,), (second,) = responses(paused), responses(capped)
    assert (first.request_id, first.status, first.actions[0].kind) == ("q1", "handled", "pause_selection")
    assert (second.status, second.actions[0].ok) == ("handled", True)


def test_resuming_selection_while_draining_is_refused() -> None:
    after = step(loop(mode="draining", selection_paused=True), action("q1", m.ResumeSelection(kind="resume_selection")))

    (response,) = responses(after)
    assert response.status == "failed" and after.state.selection_paused is True


def test_set_priority_runs_as_an_effect_and_the_response_waits_for_its_result() -> None:
    row = m.QueueRow(file="w.md", repo="r", type="AWI", state="inbox", ready=True, priority="normal", summary="s")
    before = loop(queue=m.QueueSnapshot(rows=(row,)))
    operation = m.SetPriority(kind="set_priority", file="w.md", level="urgent", reason="急ぎ")

    asked = step(before, action("q1", operation))

    assert responses(asked) == [] and "q1" in asked.state.waiting_responses
    (effect,) = [effect for effect in asked.effects if isinstance(effect, m.ApplyActions)]
    assert (effect.request_id, effect.actions, effect.expected_priorities) == ("q1", (operation,), {"w.md": "normal"})
    running = asked.state.model_copy(update={"outbox": {}, "inflight": {effect.effect_id: effect}})
    detail = json.dumps([{"kind": "set_priority", "ok": True, "detail": "urgentにした"}], ensure_ascii=False)

    (response,) = responses(step(running, m.EffectFinished(effect_id=effect.effect_id, ok=True, detail=detail)))

    assert (response.status, response.text) == ("handled", "urgentにした")


def test_interrupted_queue_actions_return_a_failed_response() -> None:
    effect = m.ApplyActions(
        effect_id="e-1",
        request_id="q1",
        actions=(m.SetPriority(kind="set_priority", file="w.md", level="urgent", reason="急ぎ"),),
    )
    before = loop(inflight={"e-1": effect})

    (response,) = responses(step(before, m.EffectFinished(effect_id="e-1", ok=False, detail="途中で止まった")))

    assert response.status == "failed"
    assert response.actions[0].detail == "途中で止まった"


def test_abandoning_a_lane_responds_after_the_lane_is_finished() -> None:
    lane = _lane(m.LanePhase.IMPLEMENTING, session_id="s-1")
    abandon = m.AbandonLane(kind="abandon_lane", lane_id="lane-01", reason="不要")

    asked = step(loop(lanes={"lane-01": lane}), action("q1", abandon, lane))

    assert responses(asked) == []
    assert asked.state.lanes["lane-01"].phase is m.LanePhase.CLOSING
    stopped = _finish(asked.state, "stop_worker")
    assert responses(stopped) == []
    finished = _finish(stopped.state, "finish_lane")
    (response,) = responses(finished)
    assert (response.status, [(a.kind, a.ok) for a in response.actions]) == ("handled", [("abandon_lane", True)])
    assert finished.state.waiting_responses == {}
    assert [closed.outcome for closed in finished.state.closed_lanes] == ["returned"]


def test_resuming_an_escalated_lane_responds_after_the_worker_gets_the_resume() -> None:
    lane = _lane(m.LanePhase.ESCALATED, session_id="s-1", resume_phase=m.LanePhase.IMPLEMENTING)

    asked = step(loop(lanes={"lane-01": lane}), action("q1", RESUME, lane))

    assert responses(asked) == []
    assert asked.state.lanes["lane-01"].phase is m.LanePhase.IMPLEMENTING
    (response,) = responses(_finish(asked.state, "send_to_lane"))
    assert (response.status, [(a.kind, a.ok) for a in response.actions]) == ("handled", [("resume_lane", True)])


def test_lane_actions_on_a_lane_that_moved_since_the_request_fail_at_once() -> None:
    escalated = _lane(m.LanePhase.ESCALATED, resume_phase=m.LanePhase.IMPLEMENTING)
    moved = loop(lanes={"lane-01": _lane(m.LanePhase.IMPLEMENTING, generation=1)})
    other = escalated.model_copy(update={"uid": "lane-01-old"})

    resumed = step(moved, action("q1", RESUME, escalated))
    replaced = step(moved, action("q2", m.AbandonLane(kind="abandon_lane", lane_id="lane-01", reason="x"), other))
    missing = step(moved, action("q3", m.AbandonLane(kind="abandon_lane", lane_id="lane-09", reason="x"), escalated))

    for transition in (resumed, replaced, missing):
        (response,) = responses(transition)
        assert response.status == "failed" and not response.actions[0].ok
    assert "要求の後に相が変わった" in responses(resumed)[0].actions[0].detail
    assert moved.lanes == resumed.state.lanes == replaced.state.lanes


def test_pause_lane_stops_the_worker_and_resume_lane_hands_it_over() -> None:
    working = _lane(m.LanePhase.IMPLEMENTING, session_id="s-1")

    after = step(loop(lanes={"lane-01": working}), action("q1", PAUSE, working))

    paused = after.state.lanes["lane-01"]
    assert (paused.phase, paused.resume_phase) == (m.LanePhase.ESCALATED, m.LanePhase.IMPLEMENTING)
    assert responses(after) == [] and "q1" in after.state.waiting_responses
    finished = _finish(after.state, "stop_worker")
    (response,) = responses(finished)
    assert response.status == "handled" and response.actions[0].kind == "pause_lane"
    stopped = finished.state
    assert lane_rules.lane_op(stopped.lanes["lane-01"]) is None

    resumed = step(stopped, action("q2", RESUME, stopped.lanes["lane-01"])).state
    successor = lane_rules.lane_op(resumed.lanes["lane-01"])
    assert isinstance(successor, m.StartWorker) and successor.handoff_from == "s-1"


def test_a_stop_that_keeps_failing_while_paused_asks_the_user_and_keeps_the_pause() -> None:
    """停止を確かめられない一時停止は、判断の再試行に回さず、失敗を応答してユーザーへ上申する。  pyfltr: allow-comment"""
    working = _lane(m.LanePhase.IMPLEMENTING, session_id="s-1")
    state = step(loop(lanes={"lane-01": working}), action("q1", PAUSE, working))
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
    paused = step(loop(lanes={"lane-01": working}), action("q1", PAUSE, working))

    resumed = step(paused.state, action("q2", RESUME, paused.state.lanes["lane-01"]))

    pause_reply = next(item for item in responses(resumed) if item.request_id == "q1")
    assert pause_reply.status == "failed" and pause_reply.actions[0].kind == "pause_lane"
    assert not resumed.state.lanes["lane-01"].paused


def test_message_lane_answers_after_the_message_is_delivered() -> None:
    working = _lane(m.LanePhase.IMPLEMENTING, session_id="s-1")
    message = m.MessageLane(kind="message_lane", lane_id="lane-01", text="READMEも直して")

    after = step(loop(lanes={"lane-01": working}), action("q1", message, working))

    send = lane_rules.lane_op(after.state.lanes["lane-01"])
    assert isinstance(send, m.SendToLane)
    assert (send.order.verb, send.order.text) == ("ユーザーからの伝言", "READMEも直して")
    assert responses(after) == [] and "q1" in after.state.waiting_responses
    (response,) = responses(_finish(after.state, "send_to_lane"))
    assert response.status == "handled" and response.actions[0].kind == "message_lane"


def test_message_dropped_by_a_phase_change_fails_the_response() -> None:
    working = _lane(m.LanePhase.IMPLEMENTING, session_id="s-1")
    message = m.MessageLane(kind="message_lane", lane_id="lane-01", text="止めて")
    after = step(loop(lanes={"lane-01": working}), action("q1", message, working))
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


def test_pause_lane_applies_in_the_new_phase_when_the_lane_moved_on_after_the_request() -> None:
    planning = _lane(m.LanePhase.PLANNING, session_id="s-1")
    moved = planning.model_copy(update={"phase": m.LanePhase.IMPLEMENTING, "generation": planning.generation + 1})

    after = step(loop(lanes={"lane-01": moved}), action("q1", PAUSE, planning))

    paused = after.state.lanes["lane-01"]
    assert paused.paused and (paused.phase, paused.resume_phase) == (m.LanePhase.ESCALATED, m.LanePhase.IMPLEMENTING)
    assert responses(after) == [] and "q1" in after.state.waiting_responses


def test_a_stale_lane_action_is_refused_with_the_action_it_did_not_apply() -> None:
    planning = _lane(m.LanePhase.PLANNING, session_id="s-1")
    closing = planning.model_copy(update={"phase": m.LanePhase.CLOSING, "generation": planning.generation + 1})
    message = m.MessageLane(kind="message_lane", lane_id="lane-01", text="急いで")
    for operation, expected in ((message, "伝言を届けない"), (PAUSE, "止められる相でない")):
        (response,) = responses(step(loop(lanes={"lane-01": closing}), action("q1", operation, planning)))
        assert response.status == "failed" and expected in response.actions[0].detail


def test_a_comment_recorded_before_the_removal_is_answered_as_rejected() -> None:
    """撤去前に記録したコメントの要求は、記録の読み直しで却下の処置になり、判断を起こさない。  pyfltr: allow-comment"""
    recorded = {"request_id": "u-1", "at": NOW, "kind": "comment", "body": "止めて", "urgent": False}
    legacy = m.Request.model_validate({**recorded, "report_id": None, "origin": "user", "channel": "serve"})

    after = step(loop(), m.RequestReceived(request=legacy))

    (response,) = responses(after)
    assert (response.request_id, response.status) == ("u-1", "rejected")
    assert not after.state.judgments


@pytest.mark.parametrize(("cap", "accepted"), [(1, True), (None, True), (True, False), ("1", False), (1.0, False)])
def test_capacity_cap_accepts_only_integer_or_null(cap: typing.Any, accepted: bool) -> None:
    text = json.dumps({"request_id": "q1", "at": NOW, "kind": "action", "action": {"kind": "set_capacity_cap", "max": cap}})
    if accepted:
        assert m.InboxRequest.model_validate_json(text).action == m.SetCapacityCap(kind="set_capacity_cap", max=cap)
    else:
        with pytest.raises(pydantic.ValidationError, match="set_capacity_cap.max"):
            m.InboxRequest.model_validate_json(text)


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": "action"},
        {"kind": "abort", "action": {"kind": "pause_selection"}},
        {"kind": "action", "action": {"kind": "pause_lane", "lane_id": "lane-01"}},
        {"kind": "action", "action": {"kind": "pause_selection"}, "lane": {"uid": "u", "generation": 0}},
        {"kind": "comment", "body": "止めて"},
    ],
)
def test_the_inbox_accepts_only_well_formed_operations(fields: dict[str, typing.Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        m.InboxRequest.model_validate({"request_id": "q1", "at": NOW, **fields})
