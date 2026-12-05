"""公開・リリース・反映の状態機械。`machine`の遷移から呼ばれる純関数だけを置く。  pyfltr: allow-comment

公開（統合先のpush）とリリース（定時便・緊急便）は、観測の通知が期限に達した時に担当（`publication`の役割）を起動して任せる。
公開の目標（統合先checkout・公開元OID・push先のremoteとref）は観測で1回だけ決め、起動前の照合・担当への入力・検収で同じ値を使う。
操作（担当の起動と停止）はoutboxに積まず、周期ごとに`ops`が状態から決める（レーンの`lane_op`と同じ照合型）。
担当の申告は読まず、周期ごとの実物の観測（`PublicationObserved`）を望む状態と照合する。
検収した公開の目標は`reflect_goals`に残し、反映の担当が実物で確かめた証拠が目標に届くまで反映を閉じない。
反映（dotfilesの`update-dotfiles`）はスケジューラーのコードが実行せず、担当が実行して所要時間・警告・失敗を観測し、異常をAWIにする。
失敗は（鍵・目標・工程）ごとの累計で数え、ESCALATEの判断のretryも上限を超えて起こし直さない。
期限前の公開（優先区分がurgentのWIが残る）は判断へ渡し、retryの時だけ同じ目標で公開を始める。
"""

from __future__ import annotations

import typing
from typing import TYPE_CHECKING, Any

from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.wi import process_loop_release

if TYPE_CHECKING:
    from agent_toolkit._atk.loop.work import Work

VERIFY_INTERVAL_SECONDS = 120
VERIFY_LIMIT_SECONDS = 3600
ATTEMPTS = 2
_RECENT = 50
_ACTIVE = frozenset({"working", "verifying"})
REFLECT_LIMIT_SECONDS = 600
# 公開先への到達を確かめた後か、到達を確かめられなかった工程。再試行は担当を起こさず検収からやり直す。  # pyfltr: allow-comment
_PUSHED = frozenset({"ci", "ci_timeout", "push_unconfirmed"})


def key_of(kind: m.PublicationKind, target: str, goal: m.PublishGoal | None = None) -> str:
    if kind in ("release", "urgent_release") and goal is not None:
        # 便と緊急便は、作業系統でなく実際のリリース先（リポジトリと既定ブランチ）で重ねない。  # pyfltr: allow-comment
        return f"release:{target.partition('@')[0]}@{goal.ref.removeprefix('refs/heads/')}"
    return f"{kind}:{target}"


def busy(state: m.LoopState) -> bool:
    return bool(state.stopping) or any(pub.phase in _ACTIVE for pub in state.publications.values())


def ops(state: m.LoopState) -> list[m.PublicationOp]:
    """状態から、望む状態へ近づける公開の操作を返す。runnerは1周期に各操作を1回だけ実行する。  pyfltr: allow-comment"""
    found: list[m.PublicationOp] = [
        m.StartPublication(key=pub.key, pub_uid=pub.uid)
        for pub in state.publications.values()
        if pub.phase == "working" and pub.session_id is None and not pub.launch_unconfirmed
    ]
    found.extend(m.StopSession(session_id=session_id) for session_id in state.stopping)
    return found


def start_due(work: Work) -> None:
    """期限に達した公開・便の通知と、期限前の判断を要する通知から、まだ起こしていない公開を始める。  pyfltr: allow-comment"""
    if work.state.mode == "running":
        for item in sorted(work.state.notices.values(), key=lambda notice: notice.id):
            _start_notice(work, item)
    if work.state.mode != "stopped":
        _start_reflects(work)


def _start_notice(work: Work, item: m.Item) -> None:
    kind = item.action or ("publish" if item.early else None)
    if kind is None or kind == "reflect" or item.goal is None:
        return
    key = key_of(kind, item.target, item.goal)
    current = work.state.publications.get(key)
    if current is not None and current.phase in _ACTIVE:
        return
    if any(c.key == key and c.trigger == item.id and c.outcome != "superseded" for c in work.state.closed_publications):
        # 合格した通知・諦めた通知・期限まで待つと判断した通知は、通知のidが変わるまで起こし直さない。  # pyfltr: allow-comment
        return
    if current is not None:
        # 止まった公開は、通知が変わるか同じ対象へ統合が入るまで起こし直さない。  # pyfltr: allow-comment
        # 期限前の判断は通知ごとに1回だけ。  # pyfltr: allow-comment
        if current.trigger == item.id and (
            current.stage == "early" or not _integrated_since(work.state, item.target, current.since)
        ):
            return
        _close(work, current, "superseded", f"新しい事実（{item.id}）で起こし直した")
    if item.action is None:
        _ask_early(work, item)
    else:
        start(work, item.action, item.target, item.id, item.text, goal=item.goal)


def _ask_early(work: Work, item: m.Item) -> None:
    pub = _new(work, "publish", item.target, item.id, item.text, goal=item.goal).model_copy(
        update={"phase": "escalated", "stage": "early"}
    )
    _put(work, pub)
    work.escalate(
        None,
        "publish_early",
        f"{item.text} 期限前に公開するかを、urgentのWIの本文にある優先の根拠と解除条件で決める。",
        publication=pub,
        attempts=0,
    )


def _start_reflects(work: Work) -> None:
    for target, goal in work.state.reflect_goals.items():
        key = key_of("reflect", target)
        trigger = f"reflect:{goal.oid}"
        current = work.state.publications.get(key)
        if current is not None and (current.phase in _ACTIVE or current.trigger == trigger):
            continue
        if any(c.key == key and c.trigger == trigger and c.outcome == "abandoned" for c in work.state.closed_publications):
            continue
        if current is not None:
            _close(work, current, "superseded", f"新しい公開の目標{goal.oid[:12]}を反映する")
        start(work, "reflect", target, trigger, goal=goal)


def _new(
    work: Work,
    kind: m.PublicationKind,
    target: str,
    trigger: str,
    note: str = "",
    *,
    goal: m.PublishGoal | None = None,
) -> m.Publication:
    cutoff = process_loop_release.release_cutoff(work.now)[0] if kind == "release" else None
    return m.Publication(
        key=key_of(kind, target, goal),
        uid=f"{kind.replace('_', '-')}-{work.effect_id()}",
        kind=kind,
        target=target,
        trigger=trigger,
        phase="working",
        since=work.now,
        goal=goal,
        cutoff=cutoff,
        note=note[:2000],
    )


def start(
    work: Work,
    kind: m.PublicationKind,
    target: str,
    trigger: str,
    note: str = "",
    *,
    goal: m.PublishGoal | None = None,
    phase: typing.Literal["working", "verifying"] = "working",
) -> None:
    _put(work, _new(work, kind, target, trigger, note, goal=goal).model_copy(update={"phase": phase}))


def observed(work: Work, body: m.PublicationObserved) -> None:
    pub = work.state.publications.get(body.key)
    if pub is None or pub.uid != body.pub_uid:
        return
    if pub.phase == "working":
        _observed_working(work, pub, body)
    elif pub.phase == "verifying" and body.check is not None:
        _observed_check(work, pub, body.check)


def _observed_working(work: Work, pub: m.Publication, body: m.PublicationObserved) -> None:
    if pub.session_id is None:
        # 担当が決まる前の観測は、成否が確定しない起動の記録の照会である。  # pyfltr: allow-comment
        if not pub.launch_unconfirmed:
            return
        if body.session == "running" and body.session_id:
            _launched(work, pub, body.session_id)
        elif body.session == "refused":
            _refused(work, pub, body.detail or "起動の失敗が記録で確定した")
        elif body.session == "unknown":
            _fail(work, pub, "start", f"起動を受け付けた後に成否が分からなくなった: {body.detail}", count=False)
        return
    if body.session == "running":
        return
    # 担当の会話が終わったか消えた。成否は担当の申告でなく実物（公開先・反映先）で決める。  # pyfltr: allow-comment
    session_id = pub.session_id or body.session_id
    _put(work, pub.model_copy(update={"phase": "verifying", "since": work.now, "checked_at": 0, "session_id": session_id}))


def _observed_check(work: Work, pub: m.Publication, check: m.PublicationCheck) -> None:
    if pub.kind == "reflect" and check.reflect is not None and check.reflect != pub.goal:
        # 担当が反映中に検収した後続の公開まで反映先を進めた。  # pyfltr: allow-comment
        # 稼働版は後続と照合済みで、目標を繰り上げる。  # pyfltr: allow-comment
        update = {"goal": check.reflect, "trigger": f"reflect:{check.reflect.oid}", "since": work.now}
        pub = pub.model_copy(update=update)
        _put(work, pub)
    detail = check.detail[:800]
    limit = REFLECT_LIMIT_SECONDS if pub.kind == "reflect" else VERIFY_LIMIT_SECONDS
    if check.verdict == "ok":
        _accept(work, pub, check)
    elif check.verdict == "failed" and pub.kind == "publish" and check.stage == "push" and pub.session_id is None:
        # 検収から再開した公開（担当がいない）で、公開先が目標を含まないと確かめた。  # pyfltr: allow-comment
        # 担当を起こして公開し直す。  # pyfltr: allow-comment
        _put(work, pub.model_copy(update={"phase": "working", "since": work.now, "detail": detail, "waiting": None}))
    elif check.verdict == "failed":
        _fail(work, pub, _failed_stage(pub, check), detail)
    elif work.now - pub.since > limit:
        waiting = check.stage if check.stage in ("push", "ci") else pub.waiting
        stage: m.PublicationStage = (
            "reflect" if pub.kind == "reflect" else "push_unconfirmed" if waiting == "push" else "ci_timeout"
        )
        _fail(work, pub, stage, f"{limit // 60}分で検収が決まらない: {detail}")
    else:
        waiting = check.stage if check.stage in ("push", "ci") else None
        _put(work, pub.model_copy(update={"checked_at": work.now, "detail": detail, "waiting": waiting}))


def _failed_stage(pub: m.Publication, check: m.PublicationCheck) -> m.PublicationStage:
    if pub.kind == "reflect":
        return "reflect"
    if check.stage is not None:
        return check.stage
    return "push" if pub.kind == "publish" else "release"


def op_finished(work: Work, body: m.PublicationOpFinished) -> None:
    if body.op == "stop_session":
        if body.outcome == "ok":
            work.update(stopping=tuple(s for s in work.state.stopping if s != body.session_id))
        return
    pub = work.state.publications.get(body.key)
    if pub is None or pub.uid != body.pub_uid or pub.phase != "working" or pub.session_id is not None:
        # 操作の後に同じ鍵の公開が閉じたか起こし直された。結果は今の公開に属さない。  # pyfltr: allow-comment
        return
    if body.outcome == "ok":
        _launched(work, pub, body.detail)
    elif body.outcome == "unconfirmed":
        # 同じ要求IDの記録が確定するまで、別の要求で起動し直さない。  # pyfltr: allow-comment
        _put(work, pub.model_copy(update={"launch_unconfirmed": True, "detail": body.detail[:800]}))
    else:
        _refused(work, pub, body.detail or "担当を起動できない")


def _launched(work: Work, pub: m.Publication, session_id: str) -> None:
    update = {"session_id": session_id, "launches": pub.launches + 1, "launch_unconfirmed": False}
    _put(work, pub.model_copy(update=update))


def _refused(work: Work, pub: m.Publication, detail: str) -> None:
    """起動の失敗が記録で確定した。担当はいないので、次の要求IDで起こし直すか、上限なら判断へ渡す。  pyfltr: allow-comment"""
    _count(work, pub.fact("start"))
    refused = pub.model_copy(update={"launches": pub.launches + 1, "launch_unconfirmed": False, "detail": detail[:800]})
    if work.state.publication_failures.get(pub.fact("start"), 0) < ATTEMPTS:
        _put(work, refused)
    else:
        _fail(work, refused, "start", detail, count=False)


def escalate_result(work: Work, pub: m.Publication, result: Any) -> None:
    if pub.phase != "escalated":
        # 判断の間に新しい事実で起こし直した公開には、前の失敗への判断を当てない。  # pyfltr: allow-comment
        return
    stage = pub.stage or "push"
    if result.action == "ask_user":
        work.ask_user(None, f"{pub.key}: {result.question}")
    elif result.action == "abandon_lane":
        _close(work, pub, "abandoned", result.reason)
        if pub.kind == "reflect" and pub.goal and work.state.reflect_goals.get(pub.target) == pub.goal:
            work.update(reflect_goals={k: v for k, v in work.state.reflect_goals.items() if k != pub.target})
    elif stage != "early" and (failures := work.state.publication_failures.get(pub.fact(stage), 0)) >= ATTEMPTS:
        # 同じ公開先・目標・工程で上限まで失敗した。判断がretryでも起こし直さずユーザーに尋ねる。  # pyfltr: allow-comment
        work.ask_user(
            None,
            f"{pub.key}: {stage}の工程が同じ目標で{failures}回失敗した（{pub.detail[:200]}）。原因を直したら知らせてほしい",
        )
    else:
        _close(work, pub, "superseded", f"ESCALATEの判断でやり直す: {result.reason}")
        # push済み（CIの失敗・時間切れ）なら担当を起こさず検収からやり直す。  # pyfltr: allow-comment
        phase: typing.Literal["working", "verifying"] = "verifying" if stage in _PUSHED else "working"
        start(work, pub.kind, pub.target, pub.trigger, pub.note, goal=pub.goal, phase=phase)


def _accept(work: Work, pub: m.Publication, check: m.PublicationCheck) -> None:
    _close(work, pub, "accepted", check.detail[:800])
    if pub.kind != "reflect" and check.reflect is not None:
        # 公開・便のどちらでも、このホストが追跡するrefでCIを通った先端を反映の目標にする。  # pyfltr: allow-comment
        # 反映中に次の目標が記録されても捨てず、最新の目標として残す。今の反映の後に次の担当へ渡す。  # pyfltr: allow-comment
        work.update(reflect_goals={**work.state.reflect_goals, pub.target: check.reflect})
    elif pub.kind == "reflect" and work.state.reflect_goals.get(pub.target) == pub.goal:
        work.update(reflect_goals={k: v for k, v in work.state.reflect_goals.items() if k != pub.target})
    _start_reflects(work)


def _fail(work: Work, pub: m.Publication, stage: m.PublicationStage, detail: str, *, count: bool = True) -> None:
    if count:
        _count(work, pub.fact(stage))
    # 担当はここで止める。止めた会話を後の回収で止め直さないよう、公開からは外す。  # pyfltr: allow-comment
    _stop(work, pub.session_id)
    failed = pub.model_copy(
        update={"phase": "escalated", "since": work.now, "detail": detail[:800], "stage": stage, "session_id": None}
    )
    _put(work, failed)
    attempts = work.state.publication_failures.get(pub.fact(stage), 0)
    work.escalate(None, f"{pub.kind}_{stage}_failed", detail, publication=failed, attempts=attempts)


def _count(work: Work, fact: str) -> None:
    failures = {**work.state.publication_failures, fact: work.state.publication_failures.get(fact, 0) + 1}
    work.update(publication_failures=dict(list(failures.items())[-_RECENT:]))


def _stop(work: Work, session_id: str | None) -> None:
    if session_id and session_id not in work.state.stopping:
        work.update(stopping=(*work.state.stopping, session_id))


def _close(work: Work, pub: m.Publication, outcome: typing.Literal["accepted", "abandoned", "superseded"], detail: str) -> None:
    _stop(work, pub.session_id)
    closed = m.ClosedPublication(
        key=pub.key, kind=pub.kind, target=pub.target, trigger=pub.trigger, outcome=outcome, detail=detail[:800], at=work.now
    )
    work.update(
        publications={key: value for key, value in work.state.publications.items() if key != pub.key},
        closed_publications=(*work.state.closed_publications, closed)[-_RECENT:],
    )


def _put(work: Work, pub: m.Publication) -> None:
    work.update(publications={**work.state.publications, pub.key: pub})


def _integrated_since(state: m.LoopState, target: str, since: float) -> bool:
    repo = target.partition("@")[0]
    return any(lane.repo == repo and lane.outcome == "adopted" and lane.at > since for lane in state.closed_lanes)
