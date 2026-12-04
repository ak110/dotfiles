"""公開・リリース・反映の遷移を、イベントに対する公開の相と作用で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import typing

import pytest

from agent_toolkit._atk.loop import machine, publication_rules, publications
from agent_toolkit._atk.loop import model as m

NOW = 1_800_000_000.0
TARGET = "dotfiles@develop"
PUBLISH = m.Item(id="publish:dotfiles@develop:abc:1", kind="publish", target=TARGET, text="公開", action="publish")


def fold(state: m.LoopState, *bodies: typing.Any, at: float = NOW) -> tuple[m.LoopState, list[m.Effect]]:
    effects: list[m.Effect] = []
    for body in bodies:
        transition = machine.step(state, m.Event(seq=state.last_seq + 1, at=at, key=f"k{state.last_seq + 1}", body=body))
        state = transition.state
        effects.extend(transition.effects)
    return state, effects


def finish(state: m.LoopState, kind: type, detail: str = "", *, ok: bool = True, at: float = NOW):
    (effect,) = [effect for effect in state.outbox.values() if isinstance(effect, kind)]
    return fold(state, m.EffectFinished(effect_id=effect.effect_id, ok=ok, detail=detail), at=at)


def observed(*items: m.Item) -> m.Observed:
    return m.Observed(queue=m.QueueSnapshot(), notices=items)


def started(state: m.LoopState, session: str = "s-pub", expected: str | None = "e" * 40) -> m.LoopState:
    state, _ = finish(state, m.StartPublication, json.dumps({"session_id": session, "expected": expected}))
    return state


def kinds(effects: list[m.Effect]) -> list[str]:
    return [effect.kind for effect in effects]


def verified(verdict: str, detail: str = "事実") -> str:
    return json.dumps({"verdict": verdict, "detail": detail})


BASE = m.LoopState(scheduler_id="x", last_seq=10, last_report_at=NOW)


def test_due_publish_starts_a_worker_and_the_session_end_starts_the_check() -> None:
    state, effects = fold(BASE, observed(PUBLISH))
    assert kinds(effects) == ["start_publication"]
    pub = state.publications["publish:dotfiles@develop"]
    assert (pub.phase, pub.trigger) == ("working", PUBLISH.id)

    state = started(state)
    assert state.publications[pub.key].expected == "e" * 40
    state, effects = fold(state, m.PublicationSessionEnded(key=pub.key, session_id="s-pub"))
    assert kinds(effects) == ["check_publication"]
    assert state.publications[pub.key].phase == "verifying"


def test_notice_without_action_or_repeated_observation_starts_nothing_twice() -> None:
    quiet = PUBLISH.model_copy(update={"action": None})
    state, effects = fold(BASE, observed(quiet))
    assert effects == [] and state.publications == {}
    state, effects = fold(state, observed(PUBLISH), observed(PUBLISH.model_copy(update={"text": "経過だけ違う"})))
    assert kinds(effects) == ["start_publication"]


def test_accepted_publish_stops_the_worker_and_starts_the_reflect_worker() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state, _ = fold(started(state), m.PublicationSessionEnded(key="publish:dotfiles@develop", session_id="s-pub"))
    state, effects = finish(state, m.CheckPublication, verified("ok", "CIが成功した"))

    assert kinds(effects) == ["stop_session", "start_publication"]
    assert [(c.key, c.outcome) for c in state.closed_publications] == [("publish:dotfiles@develop", "accepted")]
    reflect = state.publications["reflect:dotfiles@develop"]
    assert reflect.kind == "reflect" and reflect.phase == "working"

    # 反映の成否は担当が観測するので、担当の終了で閉じ、事実の検収は起こさない。  # pyfltr: allow-comment
    state = started(state, "s-reflect", None)
    state, effects = fold(state, m.PublicationSessionEnded(key=reflect.key, session_id="s-reflect"))
    assert kinds(effects) == ["stop_session"]
    assert state.publications == {}
    assert state.closed_publications[-1].key == reflect.key


def test_pending_check_repeats_on_the_clock_and_escalates_after_the_limit() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state, _ = fold(started(state), m.PublicationSessionEnded(key="publish:dotfiles@develop", session_id="s-pub"))
    state, effects = finish(state, m.CheckPublication, verified("pending", "CIが実行中"))
    assert effects == [] and state.publications["publish:dotfiles@develop"].detail == "CIが実行中"

    later = NOW + publication_rules.VERIFY_INTERVAL_SECONDS
    ticks = machine.due(state, later, None, report_interval=1e9)
    assert [body.purpose for _key, body in ticks if isinstance(body, m.ClockTick)] == ["verify"]
    state, effects = fold(state, *[body for _key, body in ticks], at=later)
    assert kinds(effects) == ["check_publication"]

    late = NOW + publication_rules.VERIFY_LIMIT_SECONDS + 1
    state, effects = finish(state, m.CheckPublication, verified("pending", "CIが実行中"), at=late)
    assert kinds(effects) == ["stop_session", "start_judgment"]
    (judgment,) = state.judgments.values()
    assert judgment.input.kind == "escalate"
    assert judgment.input.problem.publication == "publish:dotfiles@develop"
    assert judgment.input.problem.kind == "publish_check_timeout"


def escalated_state() -> m.LoopState:
    state, _ = fold(BASE, observed(PUBLISH))
    state, _ = fold(started(state), m.PublicationSessionEnded(key="publish:dotfiles@develop", session_id="s-pub"))
    state, _ = finish(state, m.CheckPublication, verified("failed", "公開先が統合先の先端を含まない"))
    return state


@pytest.mark.parametrize(
    ("action", "question", "phase", "closed"),
    [
        ("retry", None, "working", "superseded"),
        ("abandon_lane", None, None, "abandoned"),
        ("ask_user", "pushの権限を確かめてほしい", "escalated", None),
    ],
)
def test_escalation_results_for_a_publication(action: str, question: str | None, phase: str | None, closed: str | None) -> None:
    state = escalated_state()
    (judgment,) = state.judgments.values()
    result = {"action": action, "reason": "理由", **({"question": question} if question else {})}
    state, _ = fold(state, m.JudgmentFinished(judgment_id=judgment.judgment_id, outcome="ok", result=result))

    pub = state.publications.get("publish:dotfiles@develop")
    assert (pub.phase if pub else None) == phase
    assert (state.closed_publications[-1].outcome if state.closed_publications else None) == closed
    if action == "ask_user":
        assert [line.question for line in state.escalations.values()] == [f"publish:dotfiles@develop: {question}"]


def test_failed_publication_waits_for_new_facts_before_starting_again() -> None:
    state = escalated_state()
    state, effects = fold(state, observed(PUBLISH.model_copy(update={"text": "同じ通知"})))
    assert "start_publication" not in kinds(effects)

    adopted = m.ClosedLane(lane_id="lane-01", repo="dotfiles", wis=("w.md",), outcome="adopted", at=NOW + 10)
    state = state.model_copy(update={"closed_lanes": (adopted,)})
    state, effects = fold(state, observed(PUBLISH.model_copy(update={"text": "統合の後"})), at=NOW + 20)
    assert "start_publication" in kinds(effects)
    assert state.closed_publications[-1].outcome == "superseded"


def test_abandoned_notice_is_not_started_again_but_a_new_notice_is() -> None:
    state = escalated_state()
    (judgment,) = state.judgments.values()
    result = {"action": "abandon_lane", "reason": "公開先が無い"}
    state, _ = fold(state, m.JudgmentFinished(judgment_id=judgment.judgment_id, outcome="ok", result=result))
    state, effects = fold(state, observed(PUBLISH.model_copy(update={"text": "再観測"})))
    assert effects == []
    state, effects = fold(state, observed(PUBLISH.model_copy(update={"id": "publish:dotfiles@develop:def:1"})))
    assert kinds(effects) == ["start_publication"]


def test_scheduled_and_urgent_releases_do_not_overlap() -> None:
    slot = m.Item(id="release:dotfiles@develop:20261205-12", kind="release_check", target=TARGET, text="便", action="release")
    urgent = m.Item(
        id="release:dotfiles@develop:urgent:x:0", kind="release_check", target=TARGET, text="緊急便", action="urgent_release"
    )
    state, effects = fold(BASE, observed(slot, urgent))
    assert kinds(effects) == ["start_publication"]
    (pub,) = state.publications.values()
    assert pub.key == "release:dotfiles@develop"
    assert pub.cutoff is not None and pub.cutoff <= NOW


def test_publication_start_is_retried_once_then_escalated() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state, effects = finish(state, m.StartPublication, "起動できない", ok=False)
    assert kinds(effects) == ["start_publication"]
    state, effects = finish(state, m.StartPublication, "起動できない", ok=False)
    assert kinds(effects) == ["start_judgment"]
    assert state.publications["publish:dotfiles@develop"].phase == "escalated"


def test_draining_waits_for_publications_and_starts_no_new_ones() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state = started(state)
    abort = m.Request(request_id="u-1", at=NOW, kind="abort", origin="user", channel="serve")
    state, _ = fold(state, m.RequestReceived(request=abort))
    assert state.mode == "draining"
    state, effects = fold(state, m.PublicationSessionEnded(key="publish:dotfiles@develop", session_id="s-pub"))
    assert state.mode == "draining" and kinds(effects) == ["check_publication"]
    state, _ = finish(state, m.CheckPublication, verified("ok"))
    # 合格した公開の反映は公開の続きとして起こし、反映が終わるまで止まらない。  # pyfltr: allow-comment
    assert state.mode == "draining" and "reflect:dotfiles@develop" in state.publications
    state = started(state, "s-reflect", None)
    state, _ = fold(state, m.PublicationSessionEnded(key="reflect:dotfiles@develop", session_id="s-reflect"))
    assert state.mode == "stopped"


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([], "pending"),
        ([{"name": "CI", "status": "in_progress", "conclusion": None}], "pending"),
        ([{"name": "CI", "status": "completed", "conclusion": "success"}], "success"),
        (
            [
                {"name": "CI", "status": "completed", "conclusion": "success"},
                {"name": "Dependency Review", "status": "completed", "conclusion": "skipped"},
            ],
            "success",
        ),
        ([{"name": "CI", "status": "completed", "conclusion": "failure"}], "failure"),
        ([{"name": "CI", "status": "completed", "conclusion": "cancelled"}], "failure"),
    ],
)
def test_ci_state_from_runs(runs: list[dict[str, typing.Any]], expected: str) -> None:
    assert publications.summarize_runs(runs)[0] == expected
