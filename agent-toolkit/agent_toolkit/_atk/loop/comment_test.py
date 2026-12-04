"""コメントの要求が判断を経て、操作の適用と処置になることを`machine.step`の入出力で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import typing

from agent_toolkit._atk.loop import machine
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
        state=machine.summary(base),
        allowed_actions=machine.allowed_actions(base),
        repos=["r"],
    )
    pending = m.PendingJudgment(judgment_id="j-1", kind="comment", subject=request_id, attempt=1, started_at=NOW, input=source)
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

    assert "pause_selection" not in machine.allowed_actions(paused)
    assert {"pause_selection", "abort", "submit_wi", "set_priority"} <= set(machine.allowed_actions(running))
    assert "resume_selection" not in machine.allowed_actions(paused)


def test_lane_actions_are_not_offered_until_lane_effects_can_run() -> None:
    lanes = {
        phase.value: m.Lane(
            lane_id=phase.value, repo="r", wis=("w.md",), phase=phase, phase_since=NOW, created_at=NOW, resume_phase=phase
        )
        for phase in (m.LanePhase.ESCALATED, m.LanePhase.IMPLEMENTING, m.LanePhase.CLOSING)
    }

    allowed = set(machine.allowed_actions(m.LoopState(selection_paused=False, lanes=lanes)))

    assert not allowed & {"abandon_lane", "resume_lane", "pause_lane", "message_lane", "resume_selection"}


def test_priority_change_carries_the_priority_seen_by_the_judgment() -> None:
    row = m.QueueRow(file="w.md", repo="r", type="AWI", state="inbox", ready=True, priority="normal", summary="w")
    result = {
        "response": "急ぎにする。",
        "actions": [{"kind": "set_priority", "file": "w.md", "level": "urgent", "reason": "止まる"}],
    }

    asked = step(
        judging("q1", queue=m.QueueSnapshot(rows=(row,))), m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result)
    )

    (effect,) = [effect for effect in asked.effects if isinstance(effect, m.ApplyActions)]
    assert effect.expected_priorities == {"w.md": "normal"}
