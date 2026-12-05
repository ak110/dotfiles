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


def uid(state: m.LoopState, key: str = "publish:dotfiles@develop") -> str:
    return state.publications[key].uid


def seen(
    state: m.LoopState, session: typing.Any, key: str = "publish:dotfiles@develop", session_id: str | None = "s-pub", **fields
):
    body = m.PublicationObserved(key=key, pub_uid=uid(state, key), session=session, session_id=session_id, **fields)
    return fold(state, body)


def ended(state: m.LoopState, key: str = "publish:dotfiles@develop", session_id: str = "s-pub") -> m.LoopState:
    return seen(state, "ended", key, session_id)[0]


def checked(state: m.LoopState, verdict: typing.Any, detail: str = "事実", *, at: float = NOW):
    body = m.PublicationObserved(
        key="publish:dotfiles@develop",
        pub_uid=uid(state),
        session="ended",
        check=m.PublicationCheck(verdict=verdict, detail=detail),
    )
    return fold(state, body, at=at)


BASE = m.LoopState(scheduler_id="x", last_seq=10, last_report_at=NOW)


def test_due_publish_starts_a_worker_and_the_session_end_starts_the_check() -> None:
    state, effects = fold(BASE, observed(PUBLISH))
    assert kinds(effects) == ["start_publication"]
    pub = state.publications["publish:dotfiles@develop"]
    assert (pub.phase, pub.trigger) == ("working", PUBLISH.id)

    state = started(state)
    assert state.publications[pub.key].expected == "e" * 40
    state, effects = seen(state, "ended")
    # 検収は作用でなく、次の周期の実物の観測（公開先の先端とCI）で行う。  # pyfltr: allow-comment
    assert effects == []
    assert (state.publications[pub.key].phase, state.publications[pub.key].checked_at) == ("verifying", 0)


def test_notice_without_action_or_repeated_observation_starts_nothing_twice() -> None:
    quiet = PUBLISH.model_copy(update={"action": None})
    state, effects = fold(BASE, observed(quiet))
    assert effects == [] and state.publications == {}
    state, effects = fold(state, observed(PUBLISH), observed(PUBLISH.model_copy(update={"text": "経過だけ違う"})))
    assert kinds(effects) == ["start_publication"]


def test_accepted_publish_stops_the_worker_and_starts_the_reflect_worker() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state, effects = checked(ended(started(state)), "ok", "CIが成功した")

    assert kinds(effects) == ["stop_session", "start_publication"]
    assert [(c.key, c.outcome) for c in state.closed_publications] == [("publish:dotfiles@develop", "accepted")]
    reflect = state.publications["reflect:dotfiles@develop"]
    assert reflect.kind == "reflect" and reflect.phase == "working"

    # 反映の成否は担当が観測するので、担当の終了で閉じ、事実の検収は起こさない。  # pyfltr: allow-comment
    state = started(state, "s-reflect", None)
    state, effects = seen(state, "ended", reflect.key, "s-reflect")
    assert kinds(effects) == ["stop_session"]
    assert state.publications == {}
    assert state.closed_publications[-1].key == reflect.key


def test_pending_check_is_observed_again_and_escalates_after_the_limit() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state, effects = checked(ended(started(state)), "pending", "CIが実行中")
    pub = state.publications["publish:dotfiles@develop"]
    assert effects == [] and (pub.detail, pub.checked_at) == ("CIが実行中", NOW)

    late = NOW + publication_rules.VERIFY_LIMIT_SECONDS + 1
    state, effects = checked(state, "pending", "CIが実行中", at=late)
    assert kinds(effects) == ["stop_session", "start_judgment"]
    (judgment,) = state.judgments.values()
    assert judgment.input.kind == "escalate"
    assert judgment.input.problem.publication == "publish:dotfiles@develop"
    assert judgment.input.problem.kind == "publish_check_timeout"


def escalated_state() -> m.LoopState:
    state, _ = fold(BASE, observed(PUBLISH))
    state, _ = checked(ended(started(state)), "failed", "公開先が統合先の先端を含まない")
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


def test_failed_start_is_started_again_only_after_observing_no_worker() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    # 起動の作用が待ち行列にある間は、担当がいない観測を差分にしない。  # pyfltr: allow-comment
    state, effects = seen(state, "absent", session_id=None)
    assert effects == []
    state, effects = finish(state, m.StartPublication, "起動できない", ok=False)
    assert effects == [] and state.publications["publish:dotfiles@develop"].detail == "起動できない"
    state, effects = seen(state, "absent", session_id=None)
    assert kinds(effects) == ["start_publication"]
    state, effects = finish(state, m.StartPublication, "起動できない", ok=False)
    state, effects = seen(state, "absent", session_id=None)
    assert kinds(effects) == ["start_judgment"]
    assert state.publications["publish:dotfiles@develop"].phase == "escalated"


def test_worker_found_by_its_label_is_adopted_instead_of_starting_another() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state, _ = finish(state, m.StartPublication, "応答の前に止まった", ok=False)
    state, effects = seen(state, "running", session_id="s-found")
    assert effects == [] and state.publications["publish:dotfiles@develop"].session_id == "s-found"


def test_results_for_an_earlier_publication_of_the_same_key_are_ignored() -> None:
    state = escalated_state()
    old = uid(state)
    (judgment,) = state.judgments.values()
    result = {"action": "retry", "reason": "やり直す"}
    state, _ = fold(state, m.JudgmentFinished(judgment_id=judgment.judgment_id, outcome="ok", result=result))
    assert uid(state) != old
    stale = m.PublicationObserved(key="publish:dotfiles@develop", pub_uid=old, session="ended", session_id="s-pub")
    state, effects = fold(state, stale)
    assert effects == [] and state.publications["publish:dotfiles@develop"].phase == "working"
    (start,) = [effect for effect in state.outbox.values() if isinstance(effect, m.StartPublication)]
    state, _ = fold(state, m.EffectStarted(effect_id=start.effect_id))
    late = m.EffectFinished(effect_id=start.effect_id, ok=True, detail=json.dumps({"session_id": "s-new"}))
    assert fold(state, late)[0].publications["publish:dotfiles@develop"].session_id == "s-new"


def test_draining_waits_for_publications_and_starts_no_new_ones() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state = started(state)
    abort = m.Request(request_id="u-1", at=NOW, kind="abort", origin="user", channel="serve")
    state, _ = fold(state, m.RequestReceived(request=abort))
    assert state.mode == "draining"
    state = ended(state)
    assert state.mode == "draining"
    state, _ = checked(state, "ok")
    # 合格した公開の反映は公開の続きとして起こし、反映が終わるまで止まらない。  # pyfltr: allow-comment
    assert state.mode == "draining" and "reflect:dotfiles@develop" in state.publications
    state = started(state, "s-reflect", None)
    state = ended(state, "reflect:dotfiles@develop", "s-reflect")
    assert state.mode == "stopped"


def test_observation_reports_only_differences_and_checks_on_the_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state = started(state)
    statuses = {"s-pub": "running"}
    monkeypatch.setattr(publications.sessions, "status", lambda session_id, _scheduler: statuses.get(session_id))
    monkeypatch.setattr(publications, "repository", lambda target: target)
    monkeypatch.setattr(publications, "check", lambda pub, repo: {"verdict": "pending", "detail": f"{repo}のCIが実行中"})

    assert publications.observe(state, NOW) == []
    statuses["s-pub"] = "completed"
    ((_key, body),) = publications.observe(state, NOW)
    assert (body.session, body.session_id, body.check) == ("ended", "s-pub", None)

    state, _ = fold(state, body)
    ((_key, body),) = publications.observe(state, NOW)
    assert body.check is not None and body.check.detail == f"{TARGET}のCIが実行中"
    state, _ = fold(state, body)
    assert publications.observe(state, NOW + publication_rules.VERIFY_INTERVAL_SECONDS - 1) == []
    assert len(publications.observe(state, NOW + publication_rules.VERIFY_INTERVAL_SECONDS)) == 1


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
