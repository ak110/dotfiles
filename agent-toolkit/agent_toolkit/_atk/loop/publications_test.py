"""公開・リリース・反映の遷移を、イベントに対する公開の相と、状態から決まる操作で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import typing

import pytest

from agent_toolkit._atk.loop import machine, publication_rules
from agent_toolkit._atk.loop import model as m

NOW = 1_800_000_000.0
TARGET = "dotfiles@develop"
KEY = "publish:dotfiles@develop"
REFLECT = "reflect:dotfiles@develop"
GOAL_A = m.PublishGoal(checkout="/w/develop", branch="develop", oid="a" * 40, remote="origin", ref="refs/heads/develop")
GOAL_B = GOAL_A.model_copy(update={"oid": "b" * 40})
PUBLISH = m.Item(id="publish:dotfiles@develop:abc:1", kind="publish", target=TARGET, text="公開", action="publish", goal=GOAL_A)


def fold(state: m.LoopState, *bodies: typing.Any, at: float = NOW) -> tuple[m.LoopState, list[m.Effect]]:
    effects: list[m.Effect] = []
    for body in bodies:
        transition = machine.step(state, m.Event(seq=state.last_seq + 1, at=at, key=f"k{state.last_seq + 1}", body=body))
        state = transition.state
        effects.extend(transition.effects)
    return state, effects


def ops(state: m.LoopState) -> list[str]:
    return [op.kind for op in publication_rules.ops(state)]


def started(state: m.LoopState, session: str = "s-pub", key: str = KEY) -> m.LoopState:
    (op,) = [op for op in publication_rules.ops(state) if isinstance(op, m.StartPublication) and op.key == key]
    done = m.PublicationOpFinished(op=op.kind, key=op.key, pub_uid=op.pub_uid, outcome="ok", detail=session)
    return fold(state, done)[0]


def start_ended(state: m.LoopState, outcome: typing.Any, key: str = KEY) -> m.LoopState:
    (op,) = [op for op in publication_rules.ops(state) if isinstance(op, m.StartPublication) and op.key == key]
    done = m.PublicationOpFinished(op=op.kind, key=op.key, pub_uid=op.pub_uid, outcome=outcome, detail="起動できない")
    return fold(state, done)[0]


def stopped(state: m.LoopState, session: str, *, ok: bool = True) -> m.LoopState:
    done = m.PublicationOpFinished(op="stop_session", session_id=session, outcome="ok" if ok else "failed")
    return fold(state, done)[0]


def observed(*items: m.Item) -> m.Observed:
    return m.Observed(queue=m.QueueSnapshot(), notices=items)


def uid(state: m.LoopState, key: str = KEY) -> str:
    return state.publications[key].uid


def seen(state: m.LoopState, session: typing.Any, key: str = KEY, session_id: str | None = "s-pub"):
    return fold(state, m.PublicationObserved(key=key, pub_uid=uid(state, key), session=session, session_id=session_id))


def ended(state: m.LoopState, key: str = KEY, session_id: str = "s-pub") -> m.LoopState:
    return seen(state, "ended", key, session_id)[0]


def checked(
    state: m.LoopState,
    verdict: typing.Any,
    detail: str = "事実",
    *,
    key: str = KEY,
    at: float = NOW,
    stage: typing.Any = None,
    tip: str | None = None,
    reflect: m.PublishGoal | None = None,
):
    check = m.PublicationCheck(verdict=verdict, detail=detail, stage=stage, tip=tip, reflect=reflect)
    return fold(state, m.PublicationObserved(key=key, pub_uid=uid(state, key), session="ended", check=check), at=at)


def judged(state: m.LoopState, action: str, question: str | None = None) -> m.LoopState:
    (judgment,) = [j for j in state.judgments.values() if j.input.kind == "escalate"]
    result = {"action": action, "reason": "理由", **({"question": question} if question else {})}
    state = state.model_copy(update={"judgments": {}})
    pending = {judgment.judgment_id: judgment}
    return fold(
        state.model_copy(update={"judgments": pending}),
        m.JudgmentFinished(judgment_id=judgment.judgment_id, outcome="ok", result=result),
    )[0]


BASE = m.LoopState(scheduler_id="x", last_seq=10, last_report_at=NOW, operating=True)


def published(state: m.LoopState = BASE, item: m.Item = PUBLISH, session: str = "s-pub") -> m.LoopState:
    state, _ = fold(state, observed(item))
    goal = item.goal or GOAL_A
    accepted = ended(started(state, session), session_id=session)
    return checked(accepted, "ok", "CIが成功した", tip=goal.oid, reflect=goal)[0]


def test_due_publish_starts_one_worker_for_its_goal_and_the_session_end_starts_the_check() -> None:
    state, effects = fold(BASE, observed(PUBLISH))
    assert effects == [] and ops(state) == ["start_publication"]
    pub = state.publications[KEY]
    assert (pub.phase, pub.trigger, pub.goal) == ("working", PUBLISH.id, GOAL_A)

    state = started(state)
    assert ops(state) == [] and state.publications[KEY].session_id == "s-pub"
    state, effects = seen(state, "ended")
    # 検収は操作でなく、次の周期の実物の観測（公開先の先端とCI）で行う。  # pyfltr: allow-comment
    assert effects == [] and ops(state) == []
    assert (state.publications[KEY].phase, state.publications[KEY].checked_at) == ("verifying", 0)


def test_notice_without_action_or_goal_or_repeated_observation_starts_nothing_twice() -> None:
    state, _ = fold(BASE, observed(PUBLISH.model_copy(update={"action": None})))
    assert state.publications == {}
    state, _ = fold(BASE, observed(PUBLISH.model_copy(update={"goal": None})))
    assert state.publications == {}
    state, _ = fold(state, observed(PUBLISH), observed(PUBLISH.model_copy(update={"text": "経過だけ違う"})))
    assert ops(state) == ["start_publication"]


def test_accepted_publish_stops_its_worker_and_reflects_its_goal_until_the_evidence_reaches_it() -> None:
    state = published()
    assert [(c.key, c.outcome) for c in state.closed_publications] == [(KEY, "accepted")]
    assert state.reflect_goals == {TARGET: GOAL_A}
    reflect = state.publications[REFLECT]
    assert (reflect.kind, reflect.phase, reflect.goal, reflect.trigger) == (
        "reflect",
        "working",
        GOAL_A,
        f"reflect:{GOAL_A.oid}",
    )
    assert sorted(ops(state)) == ["start_publication", "stop_session"]
    state = stopped(state, "s-pub")

    state = ended(started(state, "s-reflect", REFLECT), REFLECT, "s-reflect")
    assert state.publications[REFLECT].phase == "verifying"
    state, _ = checked(state, "ok", "反映先が目標を含む", key=REFLECT)
    assert REFLECT not in state.publications and state.reflect_goals == {}
    assert ops(state) == ["stop_session"]


def test_publish_accepted_during_a_reflect_is_reflected_after_it_instead_of_being_dropped() -> None:
    state = started(published(), "s-reflect-a", REFLECT)
    second = PUBLISH.model_copy(update={"id": "publish:dotfiles@develop:def:1", "goal": GOAL_B})
    state = published(state, second, "s-pub-b")
    assert state.reflect_goals == {TARGET: GOAL_B}
    assert state.publications[REFLECT].goal == GOAL_A

    state = ended(state, REFLECT, "s-reflect-a")
    state, _ = checked(state, "ok", "反映先がAを含む", key=REFLECT)
    successor = state.publications[REFLECT]
    assert (successor.goal, successor.phase, successor.session_id) == (GOAL_B, "working", None)
    assert state.reflect_goals == {TARGET: GOAL_B}


def test_reflect_that_reached_a_later_accepted_publication_is_accepted_as_it_without_another_reflect() -> None:
    state = started(published(), "s-reflect-a", REFLECT)
    second = PUBLISH.model_copy(update={"id": "publish:dotfiles@develop:def:1", "goal": GOAL_B})
    state = ended(published(state, second, "s-pub-b"), REFLECT, "s-reflect-a")
    late = NOW + publication_rules.REFLECT_LIMIT_SECONDS + 1
    state, effects = checked(state, "pending", "稼働版がBへ切り替わる途中", key=REFLECT, reflect=GOAL_B, at=late)
    pub = state.publications[REFLECT]
    assert effects == [] and (pub.phase, pub.goal, pub.trigger) == ("verifying", GOAL_B, f"reflect:{GOAL_B.oid}")

    state, _ = checked(state, "ok", "稼働版がBと一致した", key=REFLECT, reflect=GOAL_B, at=late + 30)
    assert REFLECT not in state.publications and state.reflect_goals == {}
    assert state.closed_publications[-1].trigger == f"reflect:{GOAL_B.oid}"


def test_reflect_worker_that_vanished_without_evidence_is_not_accepted() -> None:
    state = started(published(), "s-reflect", REFLECT)
    state, _ = seen(state, "absent", REFLECT, "s-reflect")
    state, effects = checked(state, "failed", "反映の担当が証拠を残さずに終わった", key=REFLECT)
    assert state.publications[REFLECT].phase == "escalated" and state.publications[REFLECT].stage == "reflect"
    assert state.reflect_goals == {TARGET: GOAL_A}
    assert "start_judgment" in [effect.kind for effect in effects]


def test_pending_check_is_observed_again_and_escalates_after_the_limit() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state, effects = checked(ended(started(state)), "pending", "CIが実行中")
    pub = state.publications[KEY]
    assert effects == [] and (pub.detail, pub.checked_at) == ("CIが実行中", NOW)

    late = NOW + publication_rules.VERIFY_LIMIT_SECONDS + 1
    state, effects = checked(state, "pending", "CIが実行中", at=late)
    assert [effect.kind for effect in effects] == ["start_judgment"] and ops(state) == ["stop_session"]
    (judgment,) = state.judgments.values()
    assert isinstance(judgment.input, m.EscalateInput)
    assert judgment.input.problem.publication == KEY
    assert (judgment.input.problem.kind, judgment.input.problem.attempts) == ("publish_ci_timeout_failed", 1)


def failed_state(stage: typing.Any = "push") -> m.LoopState:
    state, _ = fold(BASE, observed(PUBLISH))
    failed = checked(ended(started(state)), "failed", "公開先が公開元OIDを含まない", stage=stage)[0]
    return stopped(failed, "s-pub")


@pytest.mark.parametrize(
    ("action", "question", "phase", "closed"),
    [
        ("retry", None, "working", "superseded"),
        ("abandon_lane", None, None, "abandoned"),
        ("ask_user", "pushの権限を確かめてほしい", "escalated", None),
    ],
)
def test_escalation_results_for_a_publication(action: str, question: str | None, phase: str | None, closed: str | None) -> None:
    state = judged(failed_state(), action, question)
    pub = state.publications.get(KEY)
    assert (pub.phase if pub else None) == phase
    assert (state.closed_publications[-1].outcome if state.closed_publications else None) == closed
    if action == "ask_user":
        assert [line.question for line in state.escalations.values()] == [f"{KEY}: {question}"]


def test_retry_of_the_same_failure_is_counted_across_restarts_and_stops_at_the_limit() -> None:
    state = failed_state()
    (judgment,) = state.judgments.values()
    assert isinstance(judgment.input, m.EscalateInput)
    assert judgment.input.problem.attempts == 1
    state = judged(state, "retry")
    first = uid(state)
    state = checked(ended(started(state)), "failed", "まだ含まない", stage="push")[0]
    (judgment,) = state.judgments.values()
    assert isinstance(judgment.input, m.EscalateInput)
    assert judgment.input.problem.attempts == 2

    state = judged(state, "retry")
    # 同じ公開先・目標・工程で上限まで失敗した。retryでも担当を起こし直さず、ユーザーに尋ねる。  # pyfltr: allow-comment
    assert uid(state) == first and state.publications[KEY].phase == "escalated"
    assert "start_publication" not in ops(state)
    assert [line.question for line in state.escalations.values()][0].startswith(f"{KEY}: push")


def test_retry_after_a_ci_failure_checks_again_without_pushing() -> None:
    state = judged(failed_state("ci"), "retry")
    pub = state.publications[KEY]
    assert (pub.phase, pub.session_id, pub.goal) == ("verifying", None, GOAL_A)
    assert "start_publication" not in ops(state)


def test_failed_publication_waits_for_new_facts_before_starting_again() -> None:
    state = failed_state()
    state, _ = fold(state, observed(PUBLISH.model_copy(update={"text": "同じ通知"})))
    assert state.publications[KEY].phase == "escalated"

    adopted = m.ClosedLane(lane_id="lane-01", repo="dotfiles", wis=("w.md",), outcome="adopted", at=NOW + 10)
    state = state.model_copy(update={"closed_lanes": (adopted,)})
    state, _ = fold(state, observed(PUBLISH.model_copy(update={"text": "統合の後"})), at=NOW + 20)
    assert ops(state) == ["start_publication"]
    assert state.closed_publications[-1].outcome == "superseded"


def test_abandoned_notice_is_not_started_again_but_a_new_notice_is() -> None:
    state = judged(failed_state(), "abandon_lane")
    state, _ = fold(state, observed(PUBLISH.model_copy(update={"text": "再観測"})))
    assert KEY not in state.publications
    state, _ = fold(state, observed(PUBLISH.model_copy(update={"id": "publish:dotfiles@develop:def:1"})))
    assert ops(state) == ["start_publication"]


def test_scheduled_and_urgent_releases_do_not_overlap() -> None:
    slot = m.Item(id="release:dotfiles@develop:20261205-12", kind="release_check", target=TARGET, text="便", action="release")
    urgent = m.Item(
        id="release:dotfiles@develop:urgent:x:0", kind="release_check", target=TARGET, text="緊急便", action="urgent_release"
    )
    state, _ = fold(BASE, observed(slot, urgent))
    assert ops(state) == ["start_publication"]
    (pub,) = state.publications.values()
    assert pub.key == "release:dotfiles@develop"
    assert pub.cutoff is not None and pub.cutoff <= NOW


def test_start_refused_by_the_record_is_started_again_with_the_next_request_and_escalates_at_the_limit() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    # 起動の操作がまだ実行されていない間は、記録の照会の観測を差分にしない。  # pyfltr: allow-comment
    state, _ = seen(state, "refused", session_id=None)
    assert ops(state) == ["start_publication"] and state.publications[KEY].launches == 0
    state = start_ended(state, "refused")
    pub = state.publications[KEY]
    assert ops(state) == ["start_publication"] and (pub.launches, pub.detail) == (1, "起動できない")
    state = start_ended(state, "refused")
    assert ops(state) == [] and (state.publications[KEY].phase, state.publications[KEY].stage) == ("escalated", "start")
    assert any(j.input.kind == "escalate" for j in state.judgments.values())


def test_unconfirmed_start_waits_for_the_same_request_record_instead_of_starting_another() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state = start_ended(state, "unconfirmed")
    assert ops(state) == [] and state.publications[KEY].launch_unconfirmed
    state, _ = seen(state, "running", session_id="s-found")
    pub = state.publications[KEY]
    assert ops(state) == [] and (pub.session_id, pub.launches, pub.launch_unconfirmed) == ("s-found", 1, False)

    unknown, _ = fold(BASE, observed(PUBLISH))
    unknown = start_ended(unknown, "unconfirmed")
    unknown, effects = seen(unknown, "unknown", session_id=None)
    assert [effect.kind for effect in effects] == ["start_judgment"] and unknown.publications[KEY].stage == "start"


def test_results_for_an_earlier_publication_of_the_same_key_are_ignored() -> None:
    state = failed_state()
    old = uid(state)
    state = judged(state, "retry")
    assert uid(state) != old
    stale = m.PublicationObserved(key=KEY, pub_uid=old, session="ended", session_id="s-pub")
    state, _ = fold(state, stale)
    assert state.publications[KEY].phase == "working"
    late = m.PublicationOpFinished(op="start_publication", key=KEY, pub_uid=old, outcome="ok", detail="s-old")
    assert fold(state, late)[0].publications[KEY].session_id is None


def test_failed_stop_is_tried_again_on_the_next_cycle_and_done_once_confirmed() -> None:
    state = published()
    assert "s-pub" in state.stopping
    state = stopped(state, "s-pub", ok=False)
    assert "s-pub" in state.stopping
    state = stopped(state, "s-pub")
    assert "s-pub" not in state.stopping


def test_early_publication_is_passed_to_the_judgment_and_published_only_when_it_says_so() -> None:
    early = PUBLISH.model_copy(update={"id": "publish:dotfiles@develop:abc:0:urgent:x", "action": None, "early": True})
    state, effects = fold(BASE, observed(early))
    assert [effect.kind for effect in effects] == ["start_judgment"] and ops(state) == []
    (judgment,) = state.judgments.values()
    assert isinstance(judgment.input, m.EscalateInput)
    assert (judgment.input.problem.kind, judgment.input.problem.publication) == ("publish_early", KEY)
    state, effects = fold(state, observed(early.model_copy(update={"text": "同じ通知"})))
    assert effects == []

    published_now = judged(state, "retry")
    assert ops(published_now) == ["start_publication"] and published_now.publications[KEY].goal == GOAL_A

    waited = judged(state, "abandon_lane")
    waited, effects = fold(waited, observed(early.model_copy(update={"text": "再観測"})))
    assert effects == [] and KEY not in waited.publications
    due = PUBLISH.model_copy(update={"id": "publish:dotfiles@develop:abc:1:urgent:x"})
    waited, _ = fold(waited, observed(due))
    assert ops(waited) == ["start_publication"]


def test_draining_waits_for_publications_and_reflects_and_starts_no_new_ones() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state = started(state)
    abort = m.Request(request_id="u-1", at=NOW, kind="abort", origin="user", channel="serve")
    state, _ = fold(state, m.RequestReceived(request=abort))
    assert state.mode == "draining"
    state = ended(state)
    state, _ = checked(state, "ok", tip=GOAL_A.oid, reflect=GOAL_A)
    # 合格した公開の反映は公開の続きとして起こし、反映が終わり担当を止めるまで止まらない。  # pyfltr: allow-comment
    assert state.mode == "draining" and REFLECT in state.publications
    state = ended(started(state, "s-reflect", REFLECT), REFLECT, "s-reflect")
    state, _ = checked(state, "ok", key=REFLECT)
    assert state.mode == "draining"
    state = stopped(stopped(state, "s-pub"), "s-reflect")
    assert state.mode == "stopped"


def judged_by(state: m.LoopState, judgment_id: str, action: str) -> m.LoopState:
    result = {"action": action, "reason": "理由", **({"question": "問い"} if action == "ask_user" else {})}
    return fold(state, m.JudgmentFinished(judgment_id=judgment_id, outcome="ok", result=result))[0]


MASTER = m.PublishGoal(checkout="/home/u/dotfiles", branch="master", oid="c" * 40, remote="origin", ref="refs/heads/master")


@pytest.mark.parametrize(
    "item",
    [
        m.Item(id="release:dotfiles@develop:20261205-12", kind="release_check", target=TARGET, text="便", action="release"),
        m.Item(
            id="release:dotfiles@develop:urgent:x:0", kind="release_check", target=TARGET, text="緊急", action="urgent_release"
        ),
    ],
    ids=["定時便", "緊急便"],
)
def test_accepted_release_starts_the_reflect_of_a_host_that_tracks_the_released_branch(item: m.Item) -> None:
    state, _ = fold(BASE, observed(item))
    key = "release:dotfiles@develop"
    state = ended(started(state, "s-rel", key), key, "s-rel")
    tracking, _ = checked(state, "ok", "masterのCIが成功した", key=key, tip=MASTER.oid, reflect=MASTER)
    assert tracking.reflect_goals == {TARGET: MASTER}
    assert tracking.publications[REFLECT].goal == MASTER and "start_publication" in ops(tracking)
    # 登録のcheckoutがmasterを追跡しないホストは、リリースの取り込みを含む次の公開で反映する。  # pyfltr: allow-comment
    other, _ = checked(state, "ok", "masterのCIが成功した", key=key, tip=MASTER.oid)
    assert other.reflect_goals == {} and REFLECT not in other.publications


def test_reflect_goal_is_the_tip_whose_ci_passed_not_the_observed_goal() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state = ended(started(state))
    state, _ = checked(state, "ok", "Bを含む先端のCIが成功した", tip=GOAL_B.oid, reflect=GOAL_B)
    assert state.reflect_goals == {TARGET: GOAL_B} and state.publications[REFLECT].goal == GOAL_B


def test_a_late_judgment_for_a_replaced_publication_neither_abandons_nor_starts_the_current_one() -> None:
    early_a = PUBLISH.model_copy(update={"id": "publish:dotfiles@develop:abc:0:urgent:a", "action": None, "early": True})
    early_b = early_a.model_copy(update={"id": "publish:dotfiles@develop:abc:0:urgent:b"})
    state, _ = fold(BASE, observed(early_a))
    (old,) = state.judgments
    state, _ = fold(state, observed(early_b))
    current = uid(state)
    (new,) = set(state.judgments) - {old}

    for action in ("abandon_lane", "retry", "ask_user"):
        late = judged_by(state, old, action)
        assert uid(late) == current and late.publications[KEY].phase == "escalated", action
        assert ops(late) == [] and late.escalations == {}, action
    assert ops(judged_by(state, new, "retry")) == ["start_publication"]


def test_unconfirmed_push_is_resumed_from_the_check_and_restarts_the_worker_only_when_the_push_is_missing() -> None:
    state, _ = fold(BASE, observed(PUBLISH))
    state, _ = checked(ended(started(state)), "pending", "公開先を照会できない", stage="push")
    late = NOW + publication_rules.VERIFY_LIMIT_SECONDS + 1
    state, _ = checked(state, "pending", "公開先を照会できない", stage="push", at=late)
    assert state.publications[KEY].stage == "push_unconfirmed"
    state = judged(stopped(state, "s-pub"), "retry")
    assert state.publications[KEY].phase == "verifying" and "start_publication" not in ops(state)

    # 再試行（判断の時刻NOW）から検収をやり直す。  # pyfltr: allow-comment
    soon = NOW + 10
    missing, effects = checked(state, "failed", "公開先がAを含まない", stage="push", at=soon)
    assert effects == [] and missing.publications[KEY].phase == "working" and ops(missing) == ["start_publication"]
    reached, _ = checked(state, "pending", "CIが実行中", stage="ci", at=soon)
    assert (reached.publications[KEY].phase, reached.publications[KEY].waiting) == ("verifying", "ci")


def test_run_without_select_only_observes_and_starts_no_worker_until_started_with_it() -> None:
    """観測だけの起動（`run`に`--select`無し）は、選定・公開・便・反映の担当を1件も起動しない。  pyfltr: allow-comment

    従来の統括と並べて動かしても、同じ公開・リリースへ重ねて着手しないため（重大レビューの再確認の指摘1）。
    """
    release = m.Item(
        id="release:dotfiles@master:20261206-02", kind="release_check", target="dotfiles@master", text="便", action="release"
    )
    early = PUBLISH.model_copy(
        update={"id": "publish:dotfiles@other:x:1", "target": "dotfiles@other", "action": None, "early": True}
    )
    resume = m.Request(request_id="q1", at=NOW, kind="comment", body="選定を再開して", origin="user", channel="cli")
    before = m.LoopState(
        scheduler_id="x", last_seq=10, last_report_at=NOW, mode="stopped", reflect_goals={"dotfiles@master": MASTER}
    )
    bodies = (
        observed(PUBLISH, release, early),
        m.ClockTick(purpose="select"),
        m.RequestReceived(request=resume),
    )
    started_run = m.RunStarted(scheduler_id="x", pid=1, version="1")
    state, effects = fold(before, started_run, *bodies)
    assert not state.operating and state.publications == {} and ops(state) == []
    launched = {effect.kind for effect in effects} & {"create_lane", "start_worker"}
    selections = [e for e in effects if isinstance(e, m.StartJudgment) and e.input.kind in ("select", "escalate")]
    assert launched == set() and selections == []
    (comment,) = [j for j in state.judgments.values() if j.input.kind == "comment"]
    assert isinstance(comment.input, m.CommentInput) and "resume_selection" not in comment.input.allowed_actions
    # 配布物の版の変化による起動し直しでも、観測だけのまま引き継ぐ。  # pyfltr: allow-comment
    restarted = m.RunStarted(scheduler_id="x", pid=2, version="2", selection=True, restarted_from="1")
    assert not fold(state, restarted)[0].operating

    operating, _ = fold(before, started_run.model_copy(update={"selection": True}), *bodies)
    assert operating.operating and {pub.kind for pub in operating.publications.values()} == {"publish", "release", "reflect"}
    assert ops(operating) == ["start_publication"] * 3
