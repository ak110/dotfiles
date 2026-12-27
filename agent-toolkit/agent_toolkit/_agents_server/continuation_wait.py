from __future__ import annotations

import pathlib
from collections.abc import Mapping
from typing import Literal, TypedDict

from agent_toolkit._agents_server import delegation_ownership, result_contract, result_projection
from agent_toolkit._common import agents_db, session_registry, task_documents
lazy from agent_toolkit._agents_server import peer_sessions

_REPLY_CLASSIFICATIONS = frozenset({"user_decision", "owner_input", "authorization"})


def _current_waiting_response(
    session_id: str, state_root: pathlib.Path | None
) -> tuple[int, str | None, pathlib.Path, list[str]] | None:
    resolved = session_registry.resolve(session_id, state_root=state_root)
    info = resolved.resume_info
    if resolved.phase not in session_registry.END_PHASES or info is None or info.status != "completed":
        return None
    task = task_documents.launched_task_document(info.launch_info.prompt)
    if task is None:
        return None
    responses, returned_at = info.launch_info.final_responses, info.session_updated_at
    if agents_db.is_agent_id(session_id):
        if (resume := peer_sessions.agent_resume(session_id, state_root)) is None:
            return None
        responses, returned_at = resume.final_responses, resume.finalized_at
    if not responses or responses[-1][0] != info.turn_seq:
        return None
    lines = responses[-1][1].strip().splitlines()
    if not lines:
        return None
    return info.turn_seq, returned_at, task, lines


def continuation_wait_seconds(session_id: str, *, state_root: pathlib.Path | None = None) -> int | None:
    snapshot = continuation_wait_snapshot(session_id, state_root=state_root)
    return snapshot[1] if snapshot is not None else None


def continuation_wait_snapshot(session_id: str, *, state_root: pathlib.Path | None = None) -> tuple[int, int] | None:
    current = _current_waiting_response(session_id, state_root)
    if current is None:
        return None
    turn_seq, returned_at, task, lines = current
    declaration = task_documents.read_declaration(task)
    if isinstance(declaration, str) or not declaration.continuations:
        return None
    message = "\n".join(lines)
    finished = result_contract.has_completed_line(shown := result_projection.result_lines(message)) or any(
        result_contract.leading_head(line, declaration.result_heads) for line in shown
    )
    waiting = not finished and not _REPLY_CLASSIFICATIONS.isdisjoint(result_projection.reported_classifications(message))
    seconds = result_projection.elapsed_seconds(returned_at) if waiting else None
    return (turn_seq, seconds) if seconds is not None else None


class ReplyNotice(TypedDict):
    session_id: str
    status: Literal["awaiting_reply"]
    next_action: str


def continuation_notices(
    host_session_id: str | None, targets: set[str], state_root: pathlib.Path | None, agents: Mapping[str, bool]
) -> list[ReplyNotice]:
    if host_session_id is None:
        return []
    return [
        _reply_notice(agent_id, seconds)
        for agent_id, waited in agents.items()
        if not waited
        and agent_id not in targets
        and _owned_by(agent_id, host_session_id, state_root)
        and (seconds := continuation_wait_seconds(agent_id, state_root=state_root)) is not None
    ]


def _owned_by(session_id: str, recipient: str | None, state_root: pathlib.Path | None) -> bool:
    transfer = delegation_ownership.lookup(session_id, state_root)
    return transfer is None or transfer.owner == recipient


def _reply_notice(session_id: str, seconds: int) -> ReplyNotice:
    return {"session_id": session_id, "status": "awaiting_reply", "next_action": continuation_action(seconds)}


def continuation_action(seconds: int) -> str:
    return f"応答待ち（返却から {seconds} 秒）。役割の条件に従い `atk agents send-message` で返答する"
