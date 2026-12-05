"""公開・リリース・反映の状態機械。`machine`の遷移から呼ばれる純関数だけを置く。  pyfltr: allow-comment

公開（統合先のpush）とリリース（定時便・緊急便）は、観測の通知が期限に達した時に担当（`publication`の役割）を起動して任せる。
作用を積み直して再試行せず、周期ごとの実物の観測（`PublicationObserved`: 担当の会話の有無と、公開先の先端とCIの結果）を
望む状態と照合し、差分を1つだけ積む。担当の申告は読まず、合格した公開の後に反映の担当を起動する。反映（dotfilesの`update-dotfiles`）はスケジューラーのコードが実行せず、
担当が実行して所要時間・警告・失敗を観測し、異常をAWIにする。検収に落ちた公開はESCALATEの判断へ渡す。
"""

from __future__ import annotations

import json
import typing
from typing import TYPE_CHECKING, Any

from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.wi import process_loop_release

if TYPE_CHECKING:
    from agent_toolkit._atk.loop.machine import _Work

VERIFY_INTERVAL_SECONDS = 120
VERIFY_LIMIT_SECONDS = 3600
ATTEMPTS = 2
_RECENT = 50
_ACTIVE = frozenset({"working", "verifying"})


def key_of(kind: m.PublicationKind, target: str) -> str:
    # 便と緊急便は同じ対象のリリースとして重ねない。  # pyfltr: allow-comment
    return f"{'release' if kind == 'urgent_release' else kind}:{target}"


def busy(state: m.LoopState) -> bool:
    return any(pub.phase in _ACTIVE for pub in state.publications.values())


def start_due(work: _Work) -> None:
    """期限に達した公開・便の通知から、まだ起こしていない公開を始める。  pyfltr: allow-comment"""
    if work.state.mode != "running":
        return
    for item in sorted(work.state.notices.values(), key=lambda notice: notice.id):
        if item.action is None or item.action == "reflect":
            continue
        key = key_of(item.action, item.target)
        current = work.state.publications.get(key)
        if current is not None and current.phase in _ACTIVE:
            continue
        if any(c.key == key and c.trigger == item.id and c.outcome != "superseded" for c in work.state.closed_publications):
            # 合格した通知と諦めた通知は、事実が変わって通知のidが変わるまで起こし直さない。  # pyfltr: allow-comment
            continue
        if current is not None:
            # 止まった公開は、通知が変わるか同じ対象へ統合が入るまで起こし直さない。  # pyfltr: allow-comment
            if current.trigger == item.id and not _integrated_since(work.state, item.target, current.since):
                continue
            _close(work, current, "superseded", f"新しい事実（{item.id}）で起こし直した")
        start(work, item.action, item.target, item.id, item.text)


def start(work: _Work, kind: m.PublicationKind, target: str, trigger: str, note: str = "") -> None:
    cutoff = process_loop_release.release_cutoff(work.now)[0] if kind == "release" else None
    pub = m.Publication(
        key=key_of(kind, target),
        uid=f"{kind.replace('_', '-')}-{work.effect_id()}",
        kind=kind,
        target=target,
        trigger=trigger,
        phase="working",
        since=work.now,
        cutoff=cutoff,
        attempts=1,
        note=note[:2000],
    )
    _put(work, pub)
    work.emit(lambda effect_id: m.StartPublication(effect_id=effect_id, key=pub.key, pub_uid=pub.uid))


def observed(work: _Work, body: m.PublicationObserved) -> None:
    pub = work.state.publications.get(body.key)
    if pub is None or pub.uid != body.pub_uid:
        return
    if pub.phase == "working":
        _observed_working(work, pub, body)
    elif pub.phase == "verifying" and body.check is not None:
        _observed_check(work, pub, body.check)


def _observed_working(work: _Work, pub: m.Publication, body: m.PublicationObserved) -> None:
    if body.session == "running":
        if pub.session_id is None:
            _put(work, pub.model_copy(update={"session_id": body.session_id}))
        return
    if body.session == "absent" and pub.session_id is None:
        if starting(work.state, pub.uid):
            return
        if pub.attempts < ATTEMPTS:
            _put(work, pub.model_copy(update={"attempts": pub.attempts + 1}))
            work.emit(lambda effect_id: m.StartPublication(effect_id=effect_id, key=pub.key, pub_uid=pub.uid))
        else:
            _fail(work, pub, "publication_start_failed", pub.detail or "担当を起動できない")
        return
    # 担当の会話が終わったか消えた。成否は担当の申告でなく公開先の実物で決める。  # pyfltr: allow-comment
    if pub.kind == "reflect":
        # 反映の成否は担当が観測してAWIにする。新しい配布物はスケジューラーの起動し直しで確かめる。  # pyfltr: allow-comment
        _accept(work, pub, "反映の担当が終えた")
        return
    session_id = pub.session_id or body.session_id
    _put(work, pub.model_copy(update={"phase": "verifying", "since": work.now, "checked_at": 0, "session_id": session_id}))


def _observed_check(work: _Work, pub: m.Publication, check: m.PublicationCheck) -> None:
    detail = check.detail[:800]
    if check.verdict == "ok":
        _accept(work, pub, detail)
    elif check.verdict == "failed":
        _fail(work, pub, f"{pub.kind}_check_failed", detail)
    elif work.now - pub.since > VERIFY_LIMIT_SECONDS:
        _fail(work, pub, f"{pub.kind}_check_timeout", f"{VERIFY_LIMIT_SECONDS // 60}分で検収が決まらない: {detail}")
    else:
        _put(work, pub.model_copy(update={"checked_at": work.now, "detail": detail}))


def starting(state: m.LoopState, uid: str) -> bool:
    return any(
        isinstance(effect, m.StartPublication) and effect.pub_uid == uid
        for effect in (*state.outbox.values(), *state.inflight.values())
    )


def effect_finished(work: _Work, effect: m.Effect, body: m.EffectFinished) -> None:
    if not isinstance(effect, m.StartPublication):
        return
    pub = work.state.publications.get(effect.key)
    if pub is None or pub.uid != effect.pub_uid or pub.phase != "working" or pub.session_id is not None:
        # 積んだ後に同じ鍵の公開が閉じたか起こし直された。結果は今の公開に属さない。  # pyfltr: allow-comment
        return
    if body.ok:
        started = _json(body.detail)
        _put(work, pub.model_copy(update={"session_id": started.get("session_id"), "expected": started.get("expected")}))
    else:
        # 再試行は積み直さず、次の観測で担当がいないことを確かめてから起こす。  # pyfltr: allow-comment
        _put(work, pub.model_copy(update={"detail": (body.detail or "担当を起動できない")[:800]}))


def escalate_result(work: _Work, pub: m.Publication, result: Any) -> None:
    if pub.phase != "escalated":
        # 判断の間に新しい事実で起こし直した公開には、前の失敗への判断を当てない。  # pyfltr: allow-comment
        return
    if result.action == "ask_user":
        work.ask_user(None, f"{pub.key}: {result.question}")
    elif result.action == "abandon_lane":
        _close(work, pub, "abandoned", result.reason)
    else:
        _close(work, pub, "superseded", f"ESCALATEの判断でやり直す: {result.reason}")
        start(work, pub.kind, pub.target, pub.trigger, pub.note)


def _accept(work: _Work, pub: m.Publication, detail: str) -> None:
    _close(work, pub, "accepted", detail)
    if pub.kind != "publish":
        return
    reflect = work.state.publications.get(key_of("reflect", pub.target))
    if reflect is None or reflect.phase not in _ACTIVE:
        start(work, "reflect", pub.target, f"reflect:{pub.trigger}")


def _fail(work: _Work, pub: m.Publication, problem: str, detail: str) -> None:
    failed = pub.model_copy(update={"phase": "escalated", "since": work.now, "detail": detail[:800]})
    _put(work, failed)
    if pub.session_id:
        work.emit(lambda effect_id: m.StopSession(effect_id=effect_id, session_id=pub.session_id or ""))
    work.escalate(None, problem, detail, publication=pub.key, attempts=pub.attempts)


def _close(
    work: _Work, pub: m.Publication, outcome: typing.Literal["accepted", "abandoned", "superseded"], detail: str
) -> None:
    if outcome == "accepted" and pub.session_id:
        work.emit(lambda effect_id: m.StopSession(effect_id=effect_id, session_id=pub.session_id or ""))
    closed = m.ClosedPublication(
        key=pub.key, kind=pub.kind, target=pub.target, trigger=pub.trigger, outcome=outcome, detail=detail[:800], at=work.now
    )
    work.update(
        publications={key: value for key, value in work.state.publications.items() if key != pub.key},
        closed_publications=(*work.state.closed_publications, closed)[-_RECENT:],
    )


def _put(work: _Work, pub: m.Publication) -> None:
    work.update(publications={**work.state.publications, pub.key: pub})


def _integrated_since(state: m.LoopState, target: str, since: float) -> bool:
    repo = target.partition("@")[0]
    return any(lane.repo == repo and lane.outcome == "adopted" and lane.at > since for lane in state.closed_lanes)


def _json(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}
