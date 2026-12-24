"""管理サービスの側で終わった担当の会話を、runnerの担当として取り込む処理。  pyfltr: allow-comment

取り込んだ後は、前のIDへの操作も同じ担当へ届く（`agents_db.seat`）。会話の記録は変えず、続きは担当のプロセスが再開する。
"""

from __future__ import annotations

import logging
import pathlib
import time
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import service_state, status_rows
from agent_toolkit._agents_server.state import SessionResumeState
from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._common import agents_db, registry_index, session_registry, session_release

_LOG = logging.getLogger("agent-toolkit.agents-server.runner")
_CODEC = service_state._StateCodec()
RELEASE_SECONDS = 20.0
"""会話を持つ管理サービスが、CLIを閉じて手放すまで待つ時間。  pyfltr: allow-comment"""
_ENDED = {*session_registry.END_PHASES, *session_registry.RELEASED_PHASES}


def ready(session_id: str, state_root: pathlib.Path | None = None) -> bool:
    """終わっていて、受け取っていない結果も終わっていない子も残らない会話かを返す。  pyfltr: allow-comment

    オーケストレーターは取り込まない。スーパーバイザーの記録は前のIDのままで、自分のturnの終わりを担当の終わりと取り違える。
    次の交代で、後任がrunnerの担当になる。
    """
    resolution = session_registry.resolve(session_id, state_root=state_root)
    info = resolution.resume_info or resolution.handoff_info
    return (
        resolution.phase in _ENDED
        and info is not None
        and info.model_type != orchestrator_identity.MODEL_TYPE
        and not session_registry.handed_off(session_id, state_root=state_root)
        and session_id not in registry_index.pending_session_ids(state_root)
    )


def adopt(session_id: str, *, state_root: pathlib.Path | None = None, **owner: Any) -> str | None:
    """終わった会話の担当のIDを返す。取り込めない会話ではNoneを返す。  pyfltr: allow-comment"""
    if (existing := agents_db.seat(session_id, state_root)) is not None:
        return existing
    if not ready(session_id, state_root):
        return None
    # 手放してから担当を足すまでの間を、着手したWIを戻す点検が担当の終わりと取り違えないよう予約する。  # pyfltr: allow-comment
    if session_registry.claim_handoff(session_id, state_root=state_root)[0] != "claimed":
        return None
    agent_id = None
    try:
        agent_id = _take_over(session_id, state_root, owner)
    finally:
        if agent_id is None:
            session_registry.finish_handoff(session_id, None, state_root=state_root)
    if agent_id is not None:
        _LOG.info("runner_adopted agent=%s conversation=%s", agent_id, session_id)
    return agent_id


def _take_over(session_id: str, state_root: pathlib.Path | None, owner: Mapping[str, Any]) -> str | None:
    if not released(session_id, session_registry.resolve(session_id, state_root=state_root), state_root):
        return None
    # 今の側の`claim_resume`・`claim_handoff`と同じロックで、同じ会話を両方の側で動かさない。  # pyfltr: allow-comment
    with session_registry.registry_lock(session_id, state_root=state_root):
        resolution = session_registry.resolve(session_id, state_root=state_root)
        info = resolution.resume_info or resolution.handoff_info
        if resolution.phase not in session_registry.RELEASED_PHASES or info is None:
            return None
        resume = _resume_state(session_id, info)
        with agents_db.connect(state_root) as connection:
            agent_id = agents_db.adopt(
                connection,
                session_id,
                cwd=info.cwd,
                resume=_CODEC.encode(resume),
                row=_row(resume, resolution.recorded_at or resolution.released_at),
                **owner,
            )
        session_registry.mark_adopted(session_id, agent_id, state_root=state_root)
    return agent_id


def released(session_id: str, resolution: session_registry.SessionResolution, state_root: pathlib.Path | None = None) -> bool:
    """会話を持つ管理サービスに手放させる。持ち主が消えていれば、代わりに登録を閉じる。  pyfltr: allow-comment"""
    if resolution.phase in session_registry.RELEASED_PHASES:
        return True
    info = resolution.resume_info
    if info is None:
        return False
    kept = session_release.request_release(
        session_id, pathlib.Path(info.cwd), deadline=time.monotonic() + RELEASE_SECONDS, state_root=state_root
    )
    if kept is not None:
        _LOG.warning("runner_adoption_deferred conversation=%s reason=%s", session_id, kept)
        return False
    if session_registry.resolve(session_id, state_root=state_root).phase in session_registry.RELEASED_PHASES:
        return True
    return session_registry.release(
        session_id,
        reason="retention_expired",
        state_root=state_root,
        expected_owner=(resolution.server_instance, resolution.recorded_turn_seq),
        orphaned=True,
    )


def _resume_state(session_id: str, info: session_registry.ResumeInfo) -> SessionResumeState:
    return SessionResumeState(
        session_id=session_id,
        **info.resume_fields(),
        turn_seq=info.turn_seq,
        status=info.status,
        result_delivered=True,
    )


def _row(resume: SessionResumeState, ended_at: str | None) -> Mapping[str, Any]:
    return {**status_rows._serialize_session(resume), "finalized_at": ended_at or resume.updated_at}
