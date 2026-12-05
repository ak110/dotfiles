"""`machine.step`の遷移表と`machine.due`の契機を、入力のイベントに対する次の相と作用の種類で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import typing

import pytest

from agent_toolkit._atk.loop import lane_rules, machine, reports, work
from agent_toolkit._atk.loop import model as m

P = m.LanePhase
NOW = 1_800_000_000.0
HEAD = "a" * 40
OTHER = "b" * 40


def lane(phase: P, lane_id: str = "lane-01", **fields: typing.Any) -> m.Lane:
    values: dict[str, typing.Any] = {
        "repo": "r",
        "wis": ("w.md",),
        "phase_since": NOW - 60,
        "created_at": NOW - 600,
        "session_id": "s-1",
        "uid": f"{lane_id}-u",
        "approved_head": HEAD,
        # 統合の相へはsettleが許可を出して進めるので、統合の枠を占める。  # pyfltr: allow-comment
        "integration": phase is P.INTEGRATING,
    }
    return m.Lane(lane_id=lane_id, phase=phase, **{**values, **fields})


T: dict[str, typing.Any] = {"lane_id": "lane-01", "lane_uid": "lane-01-u", "generation": 0}
RESOURCES = m.LaneResources(record_path="/lanes/lane-01.json", repo_path="/r", worktree="/wt/lane-01", branch="b", ready=True)


def state(*lanes: m.Lane, **fields: typing.Any) -> m.LoopState:
    return m.LoopState(scheduler_id="x", last_seq=10, lanes={item.lane_id: item for item in lanes}, **fields)


def report(phase: typing.Any, **fields: typing.Any) -> m.LaneReport:
    return m.LaneReport(lane_id="lane-01", phase=phase, head=HEAD, summary="報告", **fields)


PASSING: dict[str, typing.Any] = {
    "review": m.ReviewEvidence(verdict="pass", record="/r.md", head=HEAD),
    "verification": m.VerificationEvidence(commands=[["make", "test"]], passed=True, record="/v.out"),
}


def reported(phase: str, *, tip: bool = True, contained: bool = False, **fields: typing.Any) -> m.LaneReported:
    return m.LaneReported(
        lane_id="lane-01",
        file="1.json",
        report=report(phase, **fields),
        facts=m.ReportFacts(head_is_tip=tip, integrated_contained=contained),
    )


def with_judgment(base: m.LoopState, kind: typing.Any, subject: str = "lane-01", attempt: int = 1) -> m.LoopState:
    source = {
        "accept": lambda: m.AcceptInput(
            judgment_id="j-1",
            created_at=NOW,
            kind="accept",
            stage="plan",
            lane=work.lane_line(base.lanes[subject]) if subject in base.lanes else work.lane_line(lane(P.PLANNING)),
            report=report("plan_ready"),
            diff_stat="",
            checks=None,
        ),
        "escalate": lambda: m.EscalateInput(
            judgment_id="j-1",
            created_at=NOW,
            kind="escalate",
            problem=m.EscalateProblem(kind="overdue", lane_id=subject, detail="停滞", attempts=0),
            state=work.summary(base),
        ),
        "select": lambda: m.SelectInput(
            judgment_id="j-1", created_at=NOW, kind="select", queue=[], lanes=[], free=1, qcd=m.Capacity()
        ),
        "comment": lambda: m.CommentInput(
            judgment_id="j-1",
            created_at=NOW,
            kind="comment",
            request=base.requests[subject],
            report=None,
            state=work.summary(base),
            allowed_actions=["pause_lane"],
        ),
    }[kind]()
    target = base.lanes.get(subject) if kind != "comment" else None
    pending = m.PendingJudgment(
        judgment_id="j-1",
        kind=kind,
        subject=subject,
        attempt=attempt,
        started_at=NOW,
        input=source,
        lane=target.ref() if target else None,
    )
    return base.model_copy(update={"judgments": {"j-1": pending}})


def with_effect(base: m.LoopState, effect: m.Effect) -> m.LoopState:
    return base.model_copy(update={"inflight": {effect.effect_id: effect}})


def finished(ok: bool = True, detail: str = "") -> m.EffectFinished:
    return m.EffectFinished(effect_id="e-1", ok=ok, detail=detail)


def op_done(op: str, outcome: typing.Any = "ok", detail: str = "", **target: typing.Any) -> m.LaneOpFinished:
    return m.LaneOpFinished(op=op, outcome=outcome, detail=detail, **{**T, **target})


PERMIT = m.Order(delivery_id="lane-01-u-g0-order", verb="統合許可", text="許可", approved_head=HEAD, delivered_to="s-1")


def next_kinds(transition: machine.Transition, lane_id: str = "lane-01") -> list[str]:
    """遷移で積んだ作用と、遷移後のレーンが次に行う操作の種類。  pyfltr: allow-comment"""
    after = transition.state.lanes.get(lane_id)
    op = lane_rules.lane_op(after) if after is not None else None
    return [effect.kind for effect in transition.effects] + ([op.kind] if op is not None else [])


def judged(result: dict[str, typing.Any], outcome: typing.Any = "ok") -> m.JudgmentFinished:
    return m.JudgmentFinished(judgment_id="j-1", outcome=outcome, result=result)


ACCEPT = {"verdict": "accept", "reasons": ["条件を満たす"]}
REVISE = {"verdict": "revise", "message": "試験を足す", "reasons": ["試験が無い"]}
ABANDON = {"verdict": "abandon", "reasons": ["前提が崩れた"]}
ESCALATE = {"verdict": "escalate", "question": "方針を選ぶか", "reasons": ["方針の選択"]}
REQUEST = m.Request(request_id="q1", at=NOW, kind="comment", body="止めて", origin="user", channel="serve")


def row(name: str, *, ready: bool = True, merge_branch: str | None = None) -> m.QueueRow:
    return m.QueueRow(
        file=name,
        repo="r",
        type="AWI",
        state="inbox",
        ready=ready,
        priority="normal",
        summary=name,
        merge_branch=merge_branch,
    )


LANE_TABLE = [
    (
        "リースの取得に成功すると所有登録を作る",
        state(lane(P.LAUNCHING, session_id=None)),
        op_done("acquire_lease"),
        P.LAUNCHING,
        ["create_lane"],
    ),
    (
        "所有登録を作ると担当を起動する",
        state(lane(P.LAUNCHING, leased=True, session_id=None)),
        op_done("create_lane", resources=RESOURCES),
        P.LAUNCHING,
        ["start_worker"],
    ),
    (
        "担当が起動すると計画の相へ進む",
        state(lane(P.LAUNCHING, leased=True, resources=RESOURCES, session_id=None)),
        op_done("start_worker", detail="s-9"),
        P.PLANNING,
        [],
    ),
    (
        "起動の作用の失敗は2回まで同じ作用をやり直す",
        state(lane(P.LAUNCHING, leased=True, resources=RESOURCES, session_id=None, attempts=1)),
        op_done("start_worker", "failed"),
        P.LAUNCHING,
        ["start_worker"],
    ),
    (
        "起動の作用の3回目の失敗はエスカレーションの判断を起こす",
        state(lane(P.LAUNCHING, leased=True, resources=RESOURCES, session_id=None, attempts=2)),
        op_done("start_worker", "failed"),
        P.ESCALATED,
        ["start_judgment", "publish_report", "notify"],
    ),
    ("計画の報告で計画の検収を起こす", state(lane(P.PLANNING)), reported("plan_ready"), P.PLAN_REVIEW, ["start_judgment"]),
    (
        "計画の検収の合格で実装開始を送る",
        with_judgment(state(lane(P.PLAN_REVIEW)), "accept"),
        judged(ACCEPT),
        P.IMPLEMENTING,
        ["send_to_lane"],
    ),
    (
        "計画の差し戻しで計画の相へ戻す",
        with_judgment(state(lane(P.PLAN_REVIEW)), "accept"),
        judged(REVISE),
        P.PLANNING,
        ["send_to_lane"],
    ),
    (
        "審査の相の放棄で担当を止めWIを戻す",
        with_judgment(state(lane(P.INTEGRATION_REVIEW)), "accept"),
        judged(ABANDON),
        P.CLOSING,
        ["stop_worker"],
    ),
    (
        "審査の相のescalateで判断待ちの報告と通知を出す",
        with_judgment(state(lane(P.PLAN_REVIEW)), "accept"),
        judged(ESCALATE),
        P.ESCALATED,
        ["publish_report", "notify"],
    ),
    (
        "機械検査に合格した統合準備の報告で統合の検収を起こす",
        state(lane(P.IMPLEMENTING)),
        reported("integration_ready", **PASSING),
        P.INTEGRATION_REVIEW,
        ["start_judgment"],
    ),
    (
        "先端と異なるheadの統合準備は不足を返して実装の相に留める",
        state(lane(P.IMPLEMENTING)),
        reported("integration_ready", tip=False, **PASSING),
        P.IMPLEMENTING,
        ["send_to_lane"],
    ),
    (
        "レビュー無しの統合準備は不足を返す",
        state(lane(P.IMPLEMENTING)),
        reported("integration_ready"),
        P.IMPLEMENTING,
        ["send_to_lane"],
    ),
    (
        "統合の検収の合格で統合先が空いていれば統合許可を送る",
        with_judgment(state(lane(P.INTEGRATION_REVIEW)), "accept"),
        judged(ACCEPT),
        P.INTEGRATING,
        ["send_to_lane"],
    ),
    (
        "統合先が使用中なら合格のまま待つ",
        with_judgment(state(lane(P.INTEGRATION_REVIEW), lane(P.INTEGRATING, lane_id="lane-02")), "accept"),
        judged(ACCEPT),
        P.INTEGRATION_REVIEW,
        [],
    ),
    (
        "統合の差し戻しで実装の相へ戻す",
        with_judgment(state(lane(P.INTEGRATION_REVIEW)), "accept"),
        judged(REVISE),
        P.IMPLEMENTING,
        ["send_to_lane"],
    ),
    (
        "統合先が含む統合の報告で担当を止めWIを採用する",
        state(lane(P.INTEGRATING)),
        reported("integrated", contained=True, integrated_head=OTHER),
        P.CLOSING,
        ["stop_worker"],
    ),
    (
        "統合先が含まない統合の報告は不足を返す",
        state(lane(P.INTEGRATING)),
        reported("integrated", integrated_head=OTHER),
        P.INTEGRATING,
        ["send_to_lane"],
    ),
    (
        "担当が働く相のblockedの報告でエスカレーションの判断を起こす",
        state(lane(P.IMPLEMENTING)),
        reported("blocked", blocker=m.Blocker(kind="environment", detail="認証切れ")),
        P.ESCALATED,
        ["start_judgment", "publish_report", "notify"],
    ),
    (
        "報告の無い会話の終了は続行を送る",
        state(lane(P.PLANNING)),
        m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=False),
        P.PLANNING,
        ["send_to_lane"],
    ),
    (
        "失われた会話は引き継ぎで担当を起動し直す",
        state(lane(P.PLANNING)),
        m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=True),
        P.PLANNING,
        ["start_worker"],
    ),
    (
        "報告の無い終了が2回目ならエスカレーションの判断を起こし、問いの報告と通知を出す",
        state(lane(P.IMPLEMENTING, attempts=1)),
        m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=True),
        P.ESCALATED,
        ["start_judgment", "publish_report", "notify"],
    ),
    (
        "相に入る前に終わったturnの終了は、遅れて届いても無視する",
        state(lane(P.IMPLEMENTING)),
        m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=False, ended_at=NOW - 120),
        P.IMPLEMENTING,
        [],
    ),
    (
        "前の担当の会話の終了は無視する",
        state(lane(P.PLANNING)),
        m.LaneSessionEnded(lane_id="lane-01", session_id="s-0", terminal=True),
        P.PLANNING,
        [],
    ),
    (
        "統合の相で起動し直した担当へは、前任が受けた統合許可を同じ配送IDで送る",
        state(lane(P.INTEGRATING, session_ended=True, order=PERMIT)),
        op_done("start_worker", detail="s-2", subject="s-1"),
        P.INTEGRATING,
        ["send_to_lane"],
    ),
    (
        "相の滞留はその相のままエスカレーションの判断を起こす",
        state(lane(P.IMPLEMENTING)),
        m.ClockTick(purpose="overdue", subject="lane-01"),
        P.IMPLEMENTING,
        ["start_judgment"],
    ),
    (
        "滞留の判断は1相につき1回",
        state(lane(P.IMPLEMENTING, overdue_judged=True)),
        m.ClockTick(purpose="overdue", subject="lane-01"),
        P.IMPLEMENTING,
        [],
    ),
    (
        "判断待ちのレーンはretryで元の相へ戻り担当へ続行を送る",
        with_judgment(state(lane(P.ESCALATED, resume_phase=P.IMPLEMENTING)), "escalate"),
        judged({"action": "retry", "reason": "一時的な失敗"}),
        P.IMPLEMENTING,
        ["send_to_lane"],
    ),
    (
        "判断待ちのレーンのask_userは問いの報告と通知を出す",
        with_judgment(state(lane(P.ESCALATED, resume_phase=P.IMPLEMENTING)), "escalate"),
        judged({"action": "ask_user", "question": "認証を更新するか", "reason": "権限の欠け"}),
        P.ESCALATED,
        ["publish_report", "notify"],
    ),
    (
        "判断の1回目の失敗は次の試行で同じ判断を起動し直す",
        with_judgment(state(lane(P.PLAN_REVIEW)), "accept"),
        judged({}, outcome="timeout"),
        P.PLAN_REVIEW,
        ["start_judgment"],
    ),
    (
        "判断の2回目の失敗は判断待ちにして報告と通知を出す",
        with_judgment(state(lane(P.PLAN_REVIEW)), "accept", attempt=2),
        judged({"verdict": "revise", "reasons": ["x"]}),
        P.ESCALATED,
        ["publish_report", "notify"],
    ),
    (
        "判断の起動の失敗も判断の失敗として扱う",
        with_effect(
            with_judgment(state(lane(P.PLAN_REVIEW)), "accept"),
            m.StartJudgment(
                effect_id="e-1",
                attempt=1,
                input=m.EscalateInput(
                    judgment_id="j-1",
                    created_at=NOW,
                    kind="escalate",
                    problem=m.EscalateProblem(kind="x", lane_id=None, detail="x", attempts=0),
                    state=work.summary(state()),
                ),
            ),
        ),
        finished(ok=False),
        P.PLAN_REVIEW,
        ["start_judgment"],
    ),
]


@pytest.mark.parametrize(
    ("before", "body", "phase", "kinds"), [row[1:] for row in LANE_TABLE], ids=[row[0] for row in LANE_TABLE]
)
def test_lane_transition(before: m.LoopState, body: typing.Any, phase: P, kinds: list[str]) -> None:
    transition = machine.step(before, m.Event(seq=11, at=NOW, key="k", body=body))
    assert transition.state.lanes["lane-01"].phase is phase
    assert next_kinds(transition) == kinds
    assert set(transition.state.outbox) == {effect.effect_id for effect in transition.effects}


def step(before: m.LoopState, body: typing.Any) -> machine.Transition:
    return machine.step(before, m.Event(seq=11, at=NOW, key="k", body=body))


def test_closing_a_lane_admits_the_waiting_lane_and_records_the_outcome() -> None:
    waiting = lane(P.INTEGRATION_REVIEW, lane_id="lane-02", accepted=True)
    closing = lane(P.CLOSING, closing="adopted", stopped=True)
    after = step(state(closing, waiting), op_done("finish_lane")).state
    assert "lane-01" not in after.lanes
    assert after.closed_lanes[-1].outcome == "adopted"
    integrated = step(state(lane(P.INTEGRATING), waiting), reported("integrated", contained=True, integrated_head=OTHER))
    assert integrated.state.lanes["lane-02"].phase is P.INTEGRATING
    assert (next_kinds(integrated), next_kinds(integrated, "lane-02")) == (["stop_worker"], ["send_to_lane"])


GLOBAL_TABLE = [
    (
        "起動は停止した状態を戻し、選定を動かして始める",
        state(mode="stopped"),
        m.RunStarted(scheduler_id="y", pid=1, version="1"),
        {"mode": "running", "selection_paused": False, "scheduler_id": "x"},
        [],
    ),
    (
        "統合中のレーンが無ければ中断で停止の報告を出して止まる",
        state(lane(P.IMPLEMENTING)),
        m.RequestReceived(request=REQUEST.model_copy(update={"kind": "abort"})),
        {"mode": "stopped"},
        ["write_response", "publish_report", "notify"],
    ),
    (
        "統合中のレーンがあれば中断は終了を待つ",
        state(lane(P.INTEGRATING)),
        m.RequestReceived(request=REQUEST.model_copy(update={"kind": "abort"})),
        {"mode": "draining"},
        ["write_response"],
    ),
    (
        "中断の取り消しで巡回を続ける",
        state(lane(P.INTEGRATING), mode="draining"),
        m.RequestReceived(request=REQUEST.model_copy(update={"kind": "abort_cancel"})),
        {"mode": "running"},
        ["write_response"],
    ),
    (
        "コメントはその周期で処置の判断を起こす",
        state(),
        m.RequestReceived(request=REQUEST),
        {},
        ["start_judgment"],
    ),
    (
        "報告の時計で報告を保存して通知する",
        state(),
        m.ClockTick(purpose="report", subject="r-1"),
        {"last_report_at": NOW},
        ["publish_report", "notify"],
    ),
    (
        "選定が止まっていれば新着でも選定しない",
        state(queue=m.QueueSnapshot()),
        m.Observed(queue=m.QueueSnapshot(rows=(row("n.md"),)), notices=()),
        {"last_select_at": 0},
        [],
    ),
    (
        "選定が動いていれば新着を観測した同じイベントで選定の判断を起こす",
        state(selection_paused=False, queue=m.QueueSnapshot()),
        m.Observed(queue=m.QueueSnapshot(rows=(row("n.md"),)), notices=()),
        {"last_select_at": NOW},
        ["start_judgment"],
    ),
    (
        "起動直後の最初の観測で、既存の待ち行列から選定の判断を起こす",
        state(selection_paused=False),
        m.Observed(queue=m.QueueSnapshot(rows=(row("n.md"),)), notices=()),
        {"last_select_at": NOW},
        ["start_judgment"],
    ),
    (
        "取り込み前のマージ用AWIは選定を経ず容量の外でレーンを作る",
        state(lane(P.IMPLEMENTING), selection_paused=False, queue=m.QueueSnapshot()),
        m.Observed(queue=m.QueueSnapshot(rows=(row("m.md", ready=False, merge_branch="feature"),)), notices=()),
        {"launched_merges": ("m.md",)},
        ["acquire_lease"],
    ),
    (
        "選定が止まっている間のマージ用AWIは、再開後の最初のイベントでレーンを作る",
        state(
            selection_paused=False,
            queue=m.QueueSnapshot(rows=(row("m.md", ready=False, merge_branch="feature"),)),
        ),
        m.ClockTick(purpose="report", subject="r-1"),
        {"launched_merges": ("m.md",)},
        ["publish_report", "notify", "acquire_lease"],
    ),
    (
        "選定の結果は空き容量の分だけレーンを作る",
        with_judgment(state(selection_paused=False), "select", subject="all"),
        judged(
            {
                "allocations": [{"repo": "r", "wis": ["a.md"], "reason": "古い"}],
                "summary": "1件",
            }
        ),
        {},
        ["acquire_lease"],
    ),
    (
        "コメントの判断が2回失敗したら失敗の処置を返す",
        with_judgment(state(requests={"q1": REQUEST}), "comment", subject="q1", attempt=2),
        judged({}, outcome="failed"),
        {"requests": {}},
        ["write_response"],
    ),
]


@pytest.mark.parametrize(
    ("before", "body", "fields", "kinds"), [row[1:] for row in GLOBAL_TABLE], ids=[row[0] for row in GLOBAL_TABLE]
)
def test_loop_transition(before: m.LoopState, body: typing.Any, fields: dict[str, typing.Any], kinds: list[str]) -> None:
    transition = step(before, body)
    assert {key: getattr(transition.state, key) for key in fields} == fields
    ops = [op.kind for lane in transition.state.lanes.values() if (op := lane_rules.lane_op(lane)) is not None]
    assert [effect.kind for effect in transition.effects] + ops == kinds


def test_due_records_only_changed_observations_and_clocks() -> None:
    first = m.Observed(queue=m.QueueSnapshot(rows=(row("a.md"),)), notices=())
    initial = machine.due(state(last_report_at=NOW), NOW, first, report_interval=3600)
    assert [body.kind for _, body in initial] == ["observed"]
    known = step(state(last_report_at=NOW), first).state
    second = m.Observed(queue=m.QueueSnapshot(rows=(row("a.md"), row("b.md"))), notices=())
    assert [body for _, body in machine.due(known, NOW + 61, second, report_interval=3600)] == [second]
    assert machine.due(known, NOW + 61, first, report_interval=3600) == []
    later = machine.due(known, NOW + 3600, None, report_interval=3600)
    assert [body.purpose for _, body in later] == ["report"]
    selecting = known.model_copy(update={"selection_paused": False})
    assert [body.purpose for _, body in machine.due(selecting, NOW + 3600, None, report_interval=7200)] == ["select"]


def test_judgment_of_an_earlier_phase_expires_when_the_lane_moves_on() -> None:
    overdue = step(state(lane(P.IMPLEMENTING)), m.ClockTick(purpose="overdue", subject="lane-01")).state
    [stale] = overdue.judgments
    ready = step(overdue, reported("integration_ready", **PASSING)).state
    assert ready.lanes["lane-01"].phase is P.INTEGRATION_REVIEW
    assert [j.kind for j in ready.judgments.values()] == ["accept"]
    assert ready.recent_decisions[-1].judgment_id == stale and ready.recent_decisions[-1].outcome == "stale"
    late = m.JudgmentFinished(judgment_id=stale, outcome="ok", result={"action": "abandon_lane", "reason": "古い相"})
    after = step(ready, late)
    assert after.state.lanes["lane-01"].phase is P.INTEGRATION_REVIEW
    assert after.effects == ()


def test_a_held_lane_sends_nothing_and_a_new_phase_drops_the_previous_order() -> None:
    unsent = PERMIT.model_copy(update={"delivered_to": None})
    held = step(state(lane(P.INTEGRATING, order=unsent)), reported("blocked", blocker=m.Blocker(kind="other", detail="x")))
    assert held.state.lanes["lane-01"].phase is P.ESCALATED and lane_rules.lane_op(held.state.lanes["lane-01"]) is None
    start = m.Order(delivery_id="lane-01-u-g0-order", verb="実装開始", text="始める")
    moved = step(state(lane(P.IMPLEMENTING, order=start)), reported("integration_ready", **PASSING)).state
    assert moved.lanes["lane-01"].phase is P.INTEGRATION_REVIEW and moved.lanes["lane-01"].order is None


def test_expiring_a_judgment_stops_its_process() -> None:
    overdue = step(state(lane(P.IMPLEMENTING)), m.ClockTick(purpose="overdue", subject="lane-01")).state
    [stale] = overdue.judgments
    ready = step(overdue, reported("integration_ready", **PASSING))
    stops = [effect for effect in ready.effects if isinstance(effect, m.StopJudgment)]
    assert [effect.judgment_id for effect in stops] == [stale]


def test_new_lanes_take_the_smallest_number_not_held_by_a_returned_lane() -> None:
    returned = m.RetainedLane(lane_id="lane-01", uid="lane-01-u", record_path="/lanes/lane-01.json", at=NOW)
    adopted = m.ClosedLane(lane_id="lane-03", repo="r", wis=("y.md",), outcome="adopted", at=NOW)
    held = state(lane(P.IMPLEMENTING, lane_id="lane-02"), closed_lanes=(adopted,), retained={"lane-01": returned})
    before = with_judgment(held, "select", "all")
    before = before.model_copy(update={"capacity": m.Capacity(lanes=2), "selection_paused": False})
    result = {"allocations": [{"repo": "r", "wis": ["a.md"], "reason": "古い"}], "summary": "1件"}
    after = step(before, judged(result)).state
    assert sorted(after.lanes) == ["lane-02", "lane-03"]


def test_result_of_an_earlier_generation_is_discarded_on_import() -> None:
    current = lane(P.IMPLEMENTING, generation=3)
    before = with_judgment(state(current), "escalate")
    earlier = m.LaneRef(uid=current.uid, generation=2)
    before = before.model_copy(update={"judgments": {"j-1": before.judgments["j-1"].model_copy(update={"lane": earlier})}})
    after = step(before, judged({"action": "abandon_lane", "reason": "古い相"}))
    assert after.state.lanes["lane-01"].phase is P.IMPLEMENTING
    assert after.effects == () and after.state.judgments == {}
    assert after.state.recent_decisions[-1].outcome == "stale"


def test_draining_finishes_the_running_integration_and_stops_without_admitting_another() -> None:
    running = lane(P.INTEGRATING)
    waiting = lane(P.INTEGRATION_REVIEW, lane_id="lane-02", accepted=True)
    draining = step(state(running, waiting), m.RequestReceived(request=REQUEST.model_copy(update={"kind": "abort"}))).state
    assert draining.mode == "draining"
    closing = step(draining, reported("integrated", contained=True, integrated_head=OTHER))
    assert next_kinds(closing) == ["stop_worker"]
    assert closing.state.lanes["lane-02"].phase is P.INTEGRATION_REVIEW
    generation = closing.state.lanes["lane-01"].generation
    stopped = step(closing.state, op_done("stop_worker", generation=generation))
    assert next_kinds(stopped) == ["finish_lane"]
    closed = step(stopped.state, op_done("finish_lane", generation=generation))
    assert closed.state.mode == "stopped"
    assert closed.state.lanes["lane-02"].phase is P.INTEGRATION_REVIEW
    assert [effect.kind for effect in closed.effects] == ["publish_report", "notify"]


def test_changed_notice_replaces_the_one_shown_in_reports() -> None:
    def observed(notice_id: str, text: str) -> m.Observed:
        notice = m.Item(id=notice_id, kind="publication_check", target="r", text=text)
        return m.Observed(queue=m.QueueSnapshot(), notices=(notice,))

    old = step(state(), observed("publication_check:r:1", "追跡先が無い")).state
    newer = observed("publication_check:r:2", "履歴を取得できない")
    [(_, body)] = machine.due(old, NOW, newer, report_interval=3600 * 24 * 365 * 100)
    after = step(old, body).state
    assert [item.text for item in reports.build_report(after, report_id="r", kind="periodic", since=0, now=NOW).notices] == [
        "履歴を取得できない"
    ]


def test_restart_after_a_version_change_keeps_the_selection_state() -> None:
    paused = state(selection_paused=True)
    fresh = m.RunStarted(scheduler_id="y", pid=2, version="2.0.0")
    restarted = m.RunStarted(scheduler_id="y", pid=2, version="2.0.1", restarted_from="2.0.0")

    # 新しい起動は選定を動かし、版の変化による起動し直しはコメントで止めた選定を止めたまま続ける。  # pyfltr: allow-comment
    assert machine.step(paused, m.Event(seq=11, at=NOW, key="r1", body=fresh)).state.selection_paused is False
    after = machine.step(paused, m.Event(seq=11, at=NOW, key="r2", body=restarted)).state
    assert after.selection_paused is True and after.scheduler_id == "x"


def test_a_report_the_phase_cannot_take_is_answered_and_its_turn_end_is_not_counted_as_silent() -> None:
    """差し戻し後の統合準備の報告を黙って捨てず、理由を伝え、そのturnの終了を報告なしと数えない。  pyfltr: allow-comment"""
    sent_back = lane(P.PLANNING, attempts=1)
    after = step(state(sent_back), reported("integration_ready", **PASSING)).state
    answered = after.lanes["lane-01"]
    assert answered.phase is P.PLANNING and answered.last_report is not None
    assert answered.nudge is not None and answered.nudge.verb == "報告の不足"
    assert "integration_ready" in answered.nudge.text and "plan_ready" in answered.nudge.text
    for terminal in (False, True):
        ended = step(after, m.LaneSessionEnded(lane_id="lane-01", session_id="s-1", terminal=terminal)).state
        assert ended.lanes["lane-01"].phase is P.PLANNING and not ended.escalations
        assert ended.lanes["lane-01"].attempts == 1


def test_sending_a_plan_back_tells_the_worker_to_report_the_plan_again() -> None:
    reviewing = with_judgment(state(lane(P.PLAN_REVIEW)), "accept")
    result = {"verdict": "revise", "reasons": ["粒度が粗い"], "message": "手順を分ける"}
    after = step(reviewing, m.JudgmentFinished(judgment_id="j-1", outcome="ok", result=result)).state
    order = after.lanes["lane-01"].order
    assert order is not None and order.verb == "レビュー指摘の対応をせよ"
    assert "手順を分ける" in order.text and "plan_ready" in order.text and "実装開始" in order.text
