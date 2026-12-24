"""委譲先での実行可否: 委譲先も`wait`と`kill`を実行できるため、除外せず警告できる。
pyfltr: allow-comment(実行時に参照)
"""

import json
import os
import re

from agent_toolkit._hooks.notice import _WARN_TAG, NoticeText, resolve_notice, set_warning_session_id, stage_delivery
from agent_toolkit._hooks.notice import formatter as _notice_formatter
lazy from agent_toolkit._agents_server.continuation_wait import continuation_wait_snapshot
lazy from agent_toolkit._agents_server.result_contract import wait_statement_target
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

# 前方一致による判定は別のsessionを指す待機表明でそのsessionの警告まで抑止するため用いない。
# pyfltr: allow-comment(判断の理由)
_TARGET_SEPARATOR_PATTERN = re.compile(r"[^0-9A-Za-z_-]+")


def _declared_waiting_target_ids(last_assistant_message: object) -> set[str]:
    if not isinstance(last_assistant_message, str) or not (target := wait_statement_target(last_assistant_message)):
        return set()
    return {token for token in _TARGET_SEPARATOR_PATTERN.split(target) if token}


def _continuation_owned(payload: dict) -> bool:
    return _delegated_session.is_delegated(os.environ) and not is_antigravity_payload(payload)


def _observation_status(
    state: dict, owner_agent_id: str, session_id: str
) -> tuple[list[str], list[str], dict[str, tuple[int, int]]]:
    pending_session_ids = _observations.pending_session_ids(state, owner_agent_id, conversation_id=session_id)
    continued = _observations.retained_running_session_ids(state, owner_agent_id, conversation_id=session_id)
    pending_session_ids = sorted(set(pending_session_ids) | set(continued))
    sessions = state.get("agents_server_sessions")
    receivable = (
        _observations.receivable_runner_agents(session_id)
        if isinstance(sessions, dict) and any(map(agents_db.is_agent_id, sessions))
        else {}
    )
    awaiting = {
        identifier: snapshot
        for identifier, record in (sessions.items() if isinstance(sessions, dict) else ())
        if isinstance(identifier, str)
        and isinstance(record, dict)
        and record.get("owner_agent_id") == owner_agent_id
        and not record.get("kill_requested")
        and (not agents_db.is_agent_id(identifier) or identifier in receivable)
        and (snapshot := continuation_wait_snapshot(identifier)) is not None
    }
    return pending_session_ids, continued, awaiting


def _ends_are_delivered(session_id: str) -> bool:
    return orchestrator_identity.ends_are_delivered(session_id, os.environ.get(agents_db.AGENT_ENV))


def compact_wait_notice(session_id: str, owner_agent_id: str) -> str:
    pending, _, awaiting = _observation_status(read_state(session_id), owner_agent_id, session_id)
    if pending and owner_agent_id == MAIN_AGENT_ID and _ends_are_delivered(session_id):
        pending = []
    if not pending and not awaiting:
        return ""
    wait_targets = [identifier for identifier in pending if identifier not in awaiting]
    own_wait = _observations.own_waited_session_ids(wait_targets)
    missing = [identifier for identifier in wait_targets if identifier not in own_wait]
    return compact_wait(pending, sorted(own_wait), missing, {child: seconds for child, (_, seconds) in awaiting.items()})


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

    owner_agent_id = resolve_hook_agent_id(payload)
    item, awaiting = stop_advice(payload, entries)
    if not item:
        return "approve", ""
    identity = json.dumps([item.body, item.fix, sorted((child, seq) for child, (seq, _) in awaiting.items())])
    text = _notice(item, repeat_identity=identity if awaiting else None)
    for child, (turn_seq, _) in awaiting.items():
        stage_delivery(text, session_id, _REPLY_NOTICES, f"{owner_agent_id}:{child}", str(turn_seq), replace=True)
    return "notify", text


def stop_advice(payload: dict, entries: list[dict] | None) -> tuple[NoticeText | None, dict[str, tuple[int, int]]]:
    session_id = payload["session_id"]
    owner_agent_id = resolve_hook_agent_id(payload)
    state = read_state(session_id)
    pending_session_ids, continued, awaiting = _observation_status(state, owner_agent_id, session_id)
    sessions = state.get("agents_server_sessions")
    if not pending_session_ids and not awaiting:
        if isinstance(sessions, dict) and any(
            isinstance(record, dict)
            and record.get("owner_agent_id") == owner_agent_id
            and (record.get("pending_observation") is False or agents_db.is_agent_id(identifier))
            for identifier, record in sessions.items()
        ):
            resolve_notice(session_id, _HOOK_ID, "evaluate", subject=owner_agent_id)
        return None, {}
    if pending_session_ids and owner_agent_id == MAIN_AGENT_ID and _ends_are_delivered(session_id):
        pending_session_ids = []
    observed = _observations.actively_waited_session_ids(pending_session_ids)
    if _continuation_owned(payload):
        observed |= _declared_waiting_target_ids(payload.get("last_assistant_message")) & set(pending_session_ids)
    pending_session_ids = [item for item in pending_session_ids if item not in observed]
    wait_ids = _wait_ids(entries) if entries and pending_session_ids else set()
    notified = state.get(_REPLY_NOTICES)
    notified = notified if isinstance(notified, dict) else {}
    awaiting = {
        child: (turn_seq, seconds)
        for child, (turn_seq, seconds) in awaiting.items()
        if notified.get(f"{owner_agent_id}:{child}") != [str(turn_seq)]
    }
    if not awaiting:
        queued = queued_task_notification_contents(entries) if entries and wait_ids else []
        if not pending_session_ids or any(_matching_wait_notices(text, wait_ids) for text in queued):
            return None, {}

    item = agents_server_pending_results(
        pending=pending_session_ids,
        awaiting={child: seconds for child, (_, seconds) in awaiting.items()},
        continued=bool(set(pending_session_ids) & set(continued)),
        background_wait=not (is_codex_payload(payload) or is_antigravity_payload(payload)),
        recover_wait=bool(entries and wait_ids and _wait_output_needs_recovery(entries, wait_ids)),
    )
    return item, awaiting
