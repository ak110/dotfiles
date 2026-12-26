"""委譲先での実行可否: 同じキューが現れるため除外しない。
CodexとAntigravityにはこのキューがない。 pyfltr: allow-comment(実行時に参照)
"""

import json
import re

from agent_toolkit._hooks.notice import _WARN_TAG, snapshot_names, stage_delivery
from agent_toolkit._hooks.notice import formatter as _notice_formatter
lazy from agent_toolkit._common.session_state import read_state
lazy from agent_toolkit._hooks import background_tasks as _background_tasks
lazy from agent_toolkit._hooks import transcript_scan as _transcript_scan
lazy from agent_toolkit._hooks.background_tasks_constants import _TASK_ID_RE, _TASK_NOTIFICATION_RE, _TOOL_USE_ID_RE
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice_render import queued_task_results
lazy from agent_toolkit._hooks.stop_session import parse_stop_session

_HOOK_ID = "queued_notification_advisor"
_SESSION_STATE_KEY = "queued_notification_notified_ids"
_DELIVERED = "delivered"

_OUTPUT_FILE_RE = re.compile(r"<output-file>([^<]+)</output-file>")

_notice = _notice_formatter(_HOOK_ID, default_tag=_WARN_TAG)


def _notification_elements(content: str) -> list[str]:
    elements = _TASK_NOTIFICATION_RE.findall(content)
    return elements if elements else [content]


def _first(pattern: re.Pattern[str], text: str) -> str | None:
    match = pattern.search(text)
    return match.group(1).strip() if match else None


def _notification_key(notification: str) -> str:
    task_id = _first(_TASK_ID_RE, notification)
    if task_id:
        return f"task:{task_id}"
    tool_use_id = _first(_TOOL_USE_ID_RE, notification)
    if tool_use_id:
        return f"tool_use:{tool_use_id}"
    return f"content:{notification}"


def _notification_target(notification: str, *, include_output_file: bool = True) -> tuple[str, str | None]:
    task_id = _first(_TASK_ID_RE, notification) or _first(_TOOL_USE_ID_RE, notification) or "不明"
    output_file = _first(_OUTPUT_FILE_RE, notification) if include_output_file else None
    return task_id, output_file


def _notified_keys(state: dict) -> set[str]:
    value = state.get(_SESSION_STATE_KEY)
    return snapshot_names(value.get(_DELIVERED)) if isinstance(value, dict) else set()


def evaluate(payload_text: str) -> tuple[str, str]:
    resolved = parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    session_id, payload = resolved
    if is_codex_payload(payload) or is_antigravity_payload(payload):
        return "approve", ""
    transcript_path = payload.get("transcript_path")
    if not isinstance(transcript_path, str) or not transcript_path:
        return "approve", ""

    notified = _notified_keys(read_state(session_id))
    pending: dict[str, str] = {}
    entries = _transcript_scan.read_transcript_entries_cached(transcript_path)
    for content in _background_tasks.queued_task_notification_contents(entries):
        for notification in _notification_elements(content):
            key = _notification_key(notification)
            if key not in pending and key not in notified:
                pending[key] = notification
    if not pending:
        return "approve", ""

    agent_ids = {key for key, text in pending.items() if _background_tasks.is_agent_task_notification(text, entries)}
    notices: list[str] = []
    for agent_tasks, keys in ((True, agent_ids), (False, pending.keys() - agent_ids)):
        if not keys:
            continue
        item = queued_task_results(
            items=[
                _notification_target(text, include_output_file=not agent_tasks) for key, text in pending.items() if key in keys
            ],
            agent_tasks=agent_tasks,
        )
        text = _notice(item)
        if text:
            stage_delivery(
                text, session_id, _SESSION_STATE_KEY, _DELIVERED, json.dumps(sorted(notified | keys)), merge_snapshot=True
            )
            notices.append(text)
    return "notify", "\n".join(notices)
