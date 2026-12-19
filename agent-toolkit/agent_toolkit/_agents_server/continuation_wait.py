from __future__ import annotations

import pathlib
from typing import Any, Literal, TypedDict

from agent_toolkit._agents_server import delegation_ownership, result_contract, result_projection, shared_layout
from agent_toolkit._atk import lane_report
from agent_toolkit._common import session_registry, session_state, task_documents
from agent_toolkit._common.next_action import ActionableError


def _current_waiting_response(
    session_id: str, state_root: pathlib.Path | None
) -> tuple[session_registry.ResumeInfo, pathlib.Path, list[str]] | None:
    resolved = session_registry.resolve(session_id, state_root=state_root)
    info = resolved.resume_info
    if (
        resolved.state != session_registry.Resolution.TERMINAL
        or resolved.resume_pending
        or info is None
        or info.status != "completed"
    ):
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
    instructions = {entry.instruction for entry in declaration.continuations}
    head = result_contract.leading_head(lines[0], declaration.result_heads) or lines[0]
    match head:
        case "計画作成完了" | "計画なし準備完了" | "計画検査完了":
            waiting = head in declaration.result_heads and "実装開始" in instructions
        case "統合準備完了":
            waiting = head in declaration.result_heads and "統合許可" in instructions
        case "続行できない区分: user_decision" | "続行できない区分: owner_input" | "続行できない区分: authorization":
            waiting = len(lines) > 1 and lines[1].startswith("続行できない理由: ")
        case _:
            waiting = False
    seconds = result_projection.elapsed_seconds(info.session_updated_at) if waiting else None
    return (info.turn_seq, seconds) if seconds is not None else None


class ReplyNotice(TypedDict):
    session_id: str
    status: Literal["awaiting_reply"]
    next_action: str


def continuation_notices(host_session_id: str | None, targets: set[str], state_root: pathlib.Path | None) -> list[ReplyNotice]:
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
        and record.get("pending_observation") is False
        and not record.get("kill_requested")
        and _owned_by(identifier, host_session_id, state_root)
        and (seconds := continuation_wait_seconds(identifier, state_root=state_root)) is not None
    }
    for transfer in delegation_ownership.children(host_session_id, state_root):
        identifier = transfer.session_id
        if identifier in targets or identifier in notices or identifier in tracked:
            continue
        current = _current_waiting_response(identifier, state_root)
        if current is None or _integration_lane(current) is None:
            continue
        if (seconds := result_projection.elapsed_seconds(current[0].session_updated_at)) is not None:
            notices[identifier] = _reply_notice(identifier, seconds)
    return list(notices.values())


def _owned_by(session_id: str, recipient: str | None, state_root: pathlib.Path | None) -> bool:
    transfer = delegation_ownership.lookup(session_id, state_root)
    return transfer is None or transfer.owner == recipient


def _reply_notice(session_id: str, seconds: int) -> ReplyNotice:
    return {"session_id": session_id, "status": "awaiting_reply", "next_action": continuation_action(seconds)}


def continuation_action(seconds: int) -> str:
    return f"応答待ち（返却から {seconds} 秒）。役割の条件に従い `send_message` で返答する"


def _integration_lane(
    current: tuple[session_registry.ResumeInfo, pathlib.Path, list[str]],
) -> tuple[pathlib.Path, str, str] | None:
    info, task, lines = current
    if task.name != "exec.subagent.md" or result_contract.leading_head(lines[0], ("統合準備完了",)) is None:
        return None
    report = lane_report.returned_report(lines, "integration_ready")
    if report is None or report.merge is not True:
        return None
    try:
        inputs = task_documents.task_prompt_inputs(info.launch_info.prompt)
    except ActionableError:
        return None
    worktree = pathlib.Path(inputs.get("統合先worktree", ""))
    branch = inputs.get("統合先branch")
    lane = inputs.get("レーン識別子")
    if inputs.get("担当種別") == "レーン担当" and worktree.is_absolute() and branch and lane:
        return worktree, branch, lane
    return None


def add_integration_queue_actions(
    rows: list[dict[str, Any]], recipient_session_id: str | None, state_root: pathlib.Path | None
) -> None:
    if len(rows) < 2:
        return
    groups: dict[tuple[pathlib.Path, str], list[tuple[int, str, str]]] = {}
    for index, row in enumerate(rows):
        session_id = row.get("session_id")
        if not isinstance(session_id, str) or row.get("status") not in {"completed", "awaiting_reply"}:
            continue
        current = _current_waiting_response(session_id, state_root)
        if current is None or (member := _integration_lane(current)) is None:
            continue
        if not _owned_by(session_id, recipient_session_id, state_root):
            continue
        worktree, branch, lane = member
        groups.setdefault((worktree, branch), []).append((index, lane, session_id))
    for (worktree, branch), members in groups.items():
        if len({session_id for _, _, session_id in members}) < 2:
            continue
        lanes = "、".join(f"{lane}（{session_id}）" for _, lane, session_id in members)
        first = members[0][0]
        rows[first] = result_projection.append_result_next_action(
            rows[first],
            f"統合先 {worktree}（{branch}）の集約候補: {lanes}。"
            "1本ずつ統合させず、agent-toolkit:process-wi/SKILL.md「統合の許可（オーケストレーター）」で"
            "代表レーンへまとめて渡す組を決めてください。",
        )
