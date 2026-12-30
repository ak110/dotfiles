"""委譲先での実行可否: 委譲先も`wait`と`kill`を実行できるため、除外せず警告できる。
pyfltr: allow-comment(実行時に参照)
"""

import json
import os
import re

from agent_toolkit._hooks.notice import _WARN_TAG, NoticeText, set_warning_session_id, stage_delivery
from agent_toolkit._hooks.notice import formatter as _notice_formatter
lazy from agent_toolkit._agents_server.continuation_wait import continuation_wait_snapshot
lazy from agent_toolkit._agents_server.result_contract import wait_statement_target
lazy from agent_toolkit._agents_server.result_projection import has_context_handoff
lazy from agent_toolkit._atk.loop_state import orchestrator_identity
lazy from agent_toolkit._common import agents_db
lazy from agent_toolkit._common import delegated_session as _delegated_session
lazy from agent_toolkit._common.bash_invocations import extract_bash_effects
lazy from agent_toolkit._common.completion_exit import conversation_tool_blocks
lazy from agent_toolkit._common.persisted_output_reference import PERSISTED_OUTPUT_PREFIX, reference_path
lazy from agent_toolkit._common.session_state import read_state
lazy from agent_toolkit._hooks import agents_server_observations as _observations
lazy from agent_toolkit._hooks.agent_id import MAIN_AGENT_ID, resolve_hook_agent_id
lazy from agent_toolkit._hooks.background_tasks_constants import _TASK_ID_RE, _TASK_NOTIFICATION_RE, _TOOL_USE_ID_RE
lazy from agent_toolkit._hooks.background_tasks_entries import describe_pending_background_entries
lazy from agent_toolkit._hooks.background_tasks_launches import collect_background_task_id_tool_use_ids
lazy from agent_toolkit._hooks.background_tasks_notifications import queued_task_notification_contents
lazy from agent_toolkit._hooks.delivered_repost_gate import turn_prompt
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice_render import agents_server_pending_results, compact_wait
lazy from agent_toolkit._hooks.stop_session import parse_stop_session
lazy from agent_toolkit._hooks.transcript_scan import iter_assistant_blocks, tool_result_text_blocks

_HOOK_ID = "agents_server_session_advisor"
_REPLY_NOTICES = "agents_server_reply_notified"
_notice = _notice_formatter(_HOOK_ID, default_tag=_WARN_TAG)

# 前方一致による判定は別のセッションを指す待機表明でそのセッションの警告まで抑止するため用いない。
# pyfltr: allow-comment(判断の理由)
_TARGET_SEPARATOR_PATTERN = re.compile(r"[^0-9A-Za-z_-]+")


def _declared_waiting_target_ids(last_assistant_message: object) -> set[str]:
    if not isinstance(last_assistant_message, str) or not (target := wait_statement_target(last_assistant_message)):
        return set()
    return {token for token in _TARGET_SEPARATOR_PATTERN.split(target) if token}


def _continuation_owned(payload: dict) -> bool:
    return _delegated_session.is_delegated(os.environ) and not is_antigravity_payload(payload)


def _hands_over(payload: dict) -> bool:
    return _delegated_session.is_delegated(os.environ) and has_context_handoff(payload.get("last_assistant_message"))


def _waiting(session_id: str) -> tuple[list[str], dict[str, tuple[int, int]]]:
    receivable = _observations.receivable_agents(session_id)
    awaiting = {agent_id: snapshot for agent_id in receivable if (snapshot := continuation_wait_snapshot(agent_id)) is not None}
    return sorted(agent_id for agent_id, waited in receivable.items() if waited), awaiting


def _runs_subagent(payload: dict) -> bool:
    """サブエージェントのシェルが始めた担当は、メインが始めた担当と区別できない。
    pyfltr: allow-comment(判断の理由)
    """
    tasks = payload.get("background_tasks")
    return isinstance(tasks, list) and any(
        isinstance(task, dict) and task.get("type") == "subagent" and task.get("status", "running") == "running"
        for task in tasks
    )


def _ends_are_delivered(session_id: str) -> bool:
    return orchestrator_identity.ends_are_delivered(session_id, os.environ.get(agents_db.AGENT_ENV))


def compact_wait_notice(session_id: str) -> str:
    pending, awaiting = _waiting(session_id)
    if pending and _ends_are_delivered(session_id):
        pending = []
    if not pending and not awaiting:
        return ""
    unread = [identifier for identifier in pending if identifier not in awaiting]
    waited = bool(unread) and _observations.waits_for_agents()
    return compact_wait(
        pending,
        unread if waited else [],
        [] if waited else unread,
        {child: seconds for child, (_, seconds) in awaiting.items()},
        auto_resume=_delegated_session.is_delegated(os.environ) and bool(os.environ.get(agents_db.AGENT_ENV)),
    )


_OUTPUT_FILE_RE = re.compile(r"<output-file>([^<]+)</output-file>")


def _wait_ids(entries: list[dict]) -> set[str]:
    calls = {
        call
        for block in iter_assistant_blocks(entries)
        if block.get("type") == "tool_use"
        and block.get("name") == "Bash"
        and isinstance(call := block.get("id"), str)
        and isinstance(arguments := block.get("input"), dict)
        and _observations.runs_agents_wait(arguments.get("command"))
    }
    return calls | {task for task, linked in collect_background_task_id_tool_use_ids(entries).items() if calls & linked}


def _matching_wait_notices(text: str, wait_ids: set[str]) -> list[str]:
    return [
        notice
        for notice in _TASK_NOTIFICATION_RE.findall(text)
        if wait_ids & set(_TOOL_USE_ID_RE.findall(notice) + _TASK_ID_RE.findall(notice))
    ]


def _read_paths(block: dict) -> set[str]:
    args = block.get("input")
    if not isinstance(args, dict):
        return set()
    if (
        block.get("name") == "Read"
        and isinstance(path := args.get("file_path"), str)
        and args.get("limit") is None
        and args.get("offset") in (None, 0, 1)
    ):
        return {path}
    if block.get("name") == "Bash" and isinstance(command := args.get("command"), str):
        invocations = extract_bash_effects(command)
        if len(invocations) == 1 and not (item := invocations[0]).output_redirected and item.variable_tokens[:1] == ("cat",):
            return set(item.variable_tokens[1:])
    return set()


def _wait_output_needs_recovery(entries: list[dict], wait_ids: set[str]) -> bool:
    pending: set[str] = set()
    sources: dict[str, set[str]] = {}
    reads: dict[str, set[str]] = {}
    for entry in entries:
        text = turn_prompt(entry)
        if text and text.lstrip().startswith("<task-notification>"):
            for notice in _matching_wait_notices(text, wait_ids):
                for path in _OUTPUT_FILE_RE.findall(notice):
                    if path not in sources:
                        pending.add(path)
                        sources[path] = {path}
        for _, block in conversation_tool_blocks([entry]):
            if (
                block.get("type") == "tool_use"
                and isinstance(call := block.get("id"), str)
                and pending
                and (originals := {original for path in _read_paths(block) for original in sources.get(path, ())})
            ):
                reads[call] = originals
            if block.get("type") != "tool_result":
                continue
            call = block.get("tool_use_id")
            if not isinstance(call, str) or not (originals := reads.pop(call, None)) or block.get("is_error") is True:
                continue
            receipt = entry.get("toolUseResult")
            if isinstance(receipt, dict) and (receipt.get("interrupted") or receipt.get("exit_code", 0) != 0):
                continue
            file = receipt.get("file") if isinstance(receipt, dict) else None
            if isinstance(file, dict) and file.get("truncatedByTokenCap"):
                continue
            texts = tool_result_text_blocks(block.get("content"))
            retained = receipt.get("persistedOutputPath") if isinstance(receipt, dict) else None
            if isinstance(retained, str) and retained:
                sources.setdefault(retained, set()).update(originals)
                continue
            if previews := [body for body in texts if body.lstrip().startswith(PERSISTED_OUTPUT_PREFIX)]:
                for body in previews:
                    if saved := reference_path(body):
                        sources.setdefault(str(saved), set()).update(originals)
                continue
            if any(body.strip() for body in texts):
                pending -= originals
    return bool(pending)


def evaluate(payload_text: str, *, entries: list[dict] | None = None) -> tuple[str, str]:
    resolved = parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    session_id, payload = resolved
    set_warning_session_id(session_id)
    if payload.get("stop_hook_active") is True:
        return "approve", ""

    pending, awaiting, item = stop_advice(payload, entries)
    if item is None:
        return "approve", ""
    turns = [(agent_id, turn_seq) for agent_id, (turn_seq, _) in awaiting.items()]
    identity = json.dumps([item.body, item.fix, turns, agents_db.last_requests(pending)])
    text = _notice(item, repeat_identity=identity)
    for agent_id, turn_seq in turns:
        stage_delivery(text, session_id, _REPLY_NOTICES, agent_id, str(turn_seq), replace=True)
    return "notify", text


def stop_advice(payload: dict, entries: list[dict] | None) -> tuple[list[str], dict[str, tuple[int, int]], NoticeText | None]:
    session_id = payload["session_id"]
    if resolve_hook_agent_id(payload) != MAIN_AGENT_ID or _runs_subagent(payload) or _hands_over(payload):
        return [], {}, None
    pending, awaiting = _waiting(session_id)
    if pending and (_ends_are_delivered(session_id) or _observations.waits_for_agents()):
        pending = []
    if _continuation_owned(payload):
        declared = _declared_waiting_target_ids(payload.get("last_assistant_message"))
        pending = [item for item in pending if item not in declared]
    if entries and pending:
        entries = [entry for entry in entries if entry.get("sessionId", session_id) == session_id]
    wait_ids = _wait_ids(entries) if entries and pending else set()
    if entries and wait_ids:
        launched, completed, _ = describe_pending_background_entries(entries, kinds=("bash",))
        if wait_ids & (launched - completed):
            pending = []
    notified = read_state(session_id).get(_REPLY_NOTICES)
    notified = notified if isinstance(notified, dict) else {}
    awaiting = {
        agent_id: (turn_seq, seconds)
        for agent_id, (turn_seq, seconds) in awaiting.items()
        if notified.get(agent_id) != [str(turn_seq)]
    }
    if not awaiting:
        queued = queued_task_notification_contents(entries) if entries and wait_ids else []
        if not pending or any(_matching_wait_notices(text, wait_ids) for text in queued):
            return [], {}, None

    item = agents_server_pending_results(
        pending=pending,
        awaiting={agent_id: seconds for agent_id, (_, seconds) in awaiting.items()},
        auto_resume=_continuation_owned(payload) and bool(os.environ.get(agents_db.AGENT_ENV)),
        background_wait=not (is_codex_payload(payload) or is_antigravity_payload(payload)),
        recover_wait=bool(entries and wait_ids and _wait_output_needs_recovery(entries, wait_ids)),
    )
    return pending, awaiting, item
