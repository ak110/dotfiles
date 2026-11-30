"""未配送のタスク完了通知を一度案内する。ホストの終了や配送は止めない。  pyfltr: allow-comment

委譲先での実行可否: 同じキューが現れるため除外しない。Codexにはこのキューが無い。
"""

import json
import os
import re

from agent_toolkit._common.next_action import recover_from_failure
from agent_toolkit._hooks.notice import _WARN_TAG
from agent_toolkit._hooks.notice import formatter as _notice_formatter
lazy from agent_toolkit._atk.agents_exit_session import function_hook_paths
lazy from agent_toolkit._common import delegated_session
lazy from agent_toolkit._common.session_state import read_state, update_state
lazy from agent_toolkit._hooks import background_tasks as _background_tasks
lazy from agent_toolkit._hooks import transcript_scan as _transcript_scan
lazy from agent_toolkit._hooks.stop_session import parse_stop_session

_HOOK_ID = "queued_notification_advisor"
_SESSION_STATE_KEY = "queued_notification_notified_ids"

_TASK_NOTIFICATION_RE = re.compile(r"<task-notification>.*?</task-notification>", re.DOTALL)
_TASK_ID_RE = re.compile(r"<task-id>([^<]+)</task-id>")
_TOOL_USE_ID_RE = re.compile(r"<tool-use-id>([^<]+)</tool-use-id>")
_OUTPUT_FILE_RE = re.compile(r"<output-file>([^<]+)</output-file>")

_NOTICE_BODY = "完了済みのバックグラウンドタスクの通知が未配送である。"
_NOTICE_FIX = (
    "出力ファイルがある対象は全量を読み、工程を進めてください。出力先がない対象は次の手順で回復してください。"
    + recover_from_failure(
        component="完了タスクの出力取得",
        evidence="タスクの識別子と出力先が未通知という診断",
        first_step="タスクの状態と保存runを照会して出力先を探してください",
        retry="タスクは再起動しないでください。取得だけを再試行してください",
    )
)
_AGENT_NOTICE_BODY = "完了済みの`Agent`または`Task`の返却通知が未配送である。"
_AGENT_NOTICE_FIX = "返却通知が配送されたら、その本文を結果として扱ってください。再取得は不要です。"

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


def _describe(notification: str, *, include_output_file: bool = True) -> str:
    task_id = _first(_TASK_ID_RE, notification) or _first(_TOOL_USE_ID_RE, notification) or "不明"
    output_file = _first(_OUTPUT_FILE_RE, notification) if include_output_file else None
    if output_file is None:
        return f"- task-id: {task_id}"
    return f"- task-id: {task_id} 出力ファイル: {output_file}"


def _notified_keys(state: dict) -> set[str]:
    value = state.get(_SESSION_STATE_KEY)
    if not isinstance(value, list):
        return set()
    return {item for item in value if isinstance(item, str)}


def _record_notified(session_id: str, keys: list[str]) -> None:

    def _mutator(state: dict) -> dict:
        known = state.get(_SESSION_STATE_KEY)
        recorded = [item for item in known if isinstance(item, str)] if isinstance(known, list) else []
        recorded.extend(key for key in keys if key not in recorded)
        state[_SESSION_STATE_KEY] = recorded
        return state

    update_state(session_id, _mutator)


def evaluate(payload_text: str) -> tuple[str, str]:
    resolved = parse_stop_session(payload_text, lambda: None)
    if resolved is None:
        return "approve", ""
    session_id, payload = resolved
    transcript_path = payload.get("transcript_path")
    if not isinstance(transcript_path, str) or not transcript_path:
        return "approve", ""

    notified = _notified_keys(read_state(session_id))
    pending: dict[str, str] = {}
    restarted_waits = _restarted_wait_ids(session_id, payload)
    entries = _transcript_scan.read_transcript_entries_cached(transcript_path)
    for content in _background_tasks.queued_task_notification_contents(entries):
        for notification in _notification_elements(content):
            if _first(_TASK_ID_RE, notification) in restarted_waits:
                continue
            key = _notification_key(notification)
            if key not in pending and key not in notified:
                pending[key] = notification
    if not pending:
        return "approve", ""

    _record_notified(session_id, list(pending))
    agent_notifications = [
        notification for notification in pending.values() if _background_tasks.is_agent_task_notification(notification, entries)
    ]
    file_notifications = [notification for notification in pending.values() if notification not in agent_notifications]
    notices: list[str] = []
    if agent_notifications:
        body = "\n".join(
            [_AGENT_NOTICE_BODY, *(_describe(notification, include_output_file=False) for notification in agent_notifications)]
        )
        notices.append(_notice(body, fix=_AGENT_NOTICE_FIX, removable_cause=True, summary=body))
    if file_notifications:
        body = "\n".join([_NOTICE_BODY, *(_describe(notification) for notification in file_notifications)])
        notices.append(_notice(body, fix=_NOTICE_FIX, removable_cause=True, summary=body))
    return "notify", "\n".join(notices)


def _restarted_wait_ids(session_id: str, payload: dict) -> set[str]:
    if (
        os.environ.get("AGENT_TOOLKIT_PROCESS_LOOP_SESSION") != "1"
        or payload.get("agent_id") is not None
        or delegated_session.is_delegated(os.environ)
    ):
        return set()
    paths = function_hook_paths(session_id)
    if paths is None:
        return set()
    try:
        record = json.loads(paths[1].with_name(f"restart-{session_id}.txt").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return set()
    if not isinstance(record, dict) or record.get("phase") != "resumed" or not isinstance(record.get("waits"), list):
        return set()
    return {
        item["id"]
        for item in record["waits"]
        if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("command"), str)
    }
