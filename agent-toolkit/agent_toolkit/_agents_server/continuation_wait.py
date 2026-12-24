from __future__ import annotations

import pathlib
from collections.abc import Mapping
from typing import Literal, TypedDict

from agent_toolkit._agents_server import delegation_ownership, result_contract, result_projection, shared_layout
from agent_toolkit._common import agents_db, session_registry, session_state, task_documents

_REPLY_CLASSIFICATIONS = frozenset({"user_decision", "owner_input", "authorization"})


def _current_waiting_response(
    session_id: str, state_root: pathlib.Path | None
) -> tuple[session_registry.ResumeInfo, pathlib.Path, list[str]] | None:
    resolved = session_registry.resolve(session_id, state_root=state_root)
    info = resolved.resume_info
    if resolved.phase not in session_registry.END_PHASES or info is None or info.status != "completed":
        return None
    task = task_documents.launched_task_document(info.launch_info.prompt)
    if task is None:
        return None
    responses = info.launch_info.final_responses
    if not responses or responses[-1][0] != info.turn_seq:
        return None
    lines = responses[-1][1].strip().splitlines()
    if not lines:
        return None
    return info, task, lines


def continuation_wait_seconds(session_id: str, *, state_root: pathlib.Path | None = None) -> int | None:
    snapshot = continuation_wait_snapshot(session_id, state_root=state_root)
    return snapshot[1] if snapshot is not None else None


def continuation_wait_snapshot(session_id: str, *, state_root: pathlib.Path | None = None) -> tuple[int, int] | None:
    current = _current_waiting_response(session_id, state_root)
    if current is None:
        return None
    info, task, lines = current
    declaration = task_documents.read_declaration(task)
    if isinstance(declaration, str) or not declaration.continuations:
        return None
    message = "\n".join(lines)
    finished = result_contract.has_completed_line(shown := result_projection.result_lines(message)) or any(
        result_contract.leading_head(line, declaration.result_heads) for line in shown
    )
    waiting = not finished and not _REPLY_CLASSIFICATIONS.isdisjoint(result_projection.reported_classifications(message))
    seconds = result_projection.elapsed_seconds(info.session_updated_at) if waiting else None
    return (info.turn_seq, seconds) if seconds is not None else None


class ReplyNotice(TypedDict):
    session_id: str
    status: Literal["awaiting_reply"]
    next_action: str


def continuation_notices(
    host_session_id: str | None, targets: set[str], state_root: pathlib.Path | None, runner_agents: Mapping[str, bool]
) -> list[ReplyNotice]:
    """結果を受け取った後、返答を待っている担当を知らせる。  pyfltr: allow-comment

    `runner_agents`は`agents_db.receivable`の答えで、runnerの担当の届け先と受け取りはこれだけで決める。
    """
    if host_session_id is None:
        return []
    tracked = session_state.read_state(host_session_id).get("agents_server_sessions")
    if not isinstance(tracked, dict):
        tracked = {}
    notices = {
        identifier: _reply_notice(identifier, seconds)
        for identifier, record in tracked.items()
        if isinstance(identifier, str)
        and shared_layout.valid_session_id(identifier)
        and identifier not in targets
        and isinstance(record, dict)
        and record.get("owner_agent_id") == "main"
        and (
            runner_agents.get(identifier) is False
            if agents_db.is_agent_id(identifier)
            else record.get("pending_observation") is False
        )
        and not record.get("kill_requested")
        and _owned_by(identifier, host_session_id, state_root)
        and (seconds := continuation_wait_seconds(identifier, state_root=state_root)) is not None
    }
    return list(notices.values())


def _owned_by(session_id: str, recipient: str | None, state_root: pathlib.Path | None) -> bool:
    transfer = delegation_ownership.lookup(session_id, state_root)
    return transfer is None or transfer.owner == recipient


def _reply_notice(session_id: str, seconds: int) -> ReplyNotice:
    return {"session_id": session_id, "status": "awaiting_reply", "next_action": continuation_action(seconds)}


def continuation_action(seconds: int) -> str:
    return f"応答待ち（返却から {seconds} 秒）。役割の条件に従い `send_message` で返答する"
