import contextlib
lazy from collections import Counter, deque

lazy from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt
lazy from agent_toolkit._hooks.background_tasks_constants import (
    _HAND_BACK_RE,
    _TASK_ID_RE,
    _TASK_NOTIFICATION_RE,
    _TASK_STOP_SUCCESS_PREFIX,
    _TOOL_USE_ID_RE,
)
lazy from agent_toolkit._hooks.background_tasks_launches import _collect_agent_tool_use_ids, _collect_task_id_tool_use_ids
lazy from agent_toolkit._hooks.stop_session import append_stop_log
lazy from agent_toolkit._hooks.transcript_scan import entry_in_scan_scope


def _resolve_task_notification_ids(
    notification_text: str,
    task_id_map: dict[str, set[str]] | None,
    session_id: str | None,
    monitor_task_ids: set[str] | None = None,
) -> set[str]:
    ids = set(_TOOL_USE_ID_RE.findall(notification_text))
    if ids:
        if task_id_map is not None:
            for task_id, mapped_ids in task_id_map.items():
                if ids & mapped_ids:
                    ids.add(task_id)
        return ids
    resolved: set[str] = set()
    if task_id_map is not None:
        for task_id in _TASK_ID_RE.findall(notification_text):
            resolved.update(task_id_map.get(task_id, set()))
    if resolved:
        return resolved
    if monitor_task_ids is not None:
        notification_task_ids = set(_TASK_ID_RE.findall(notification_text))
        if notification_task_ids and notification_task_ids <= monitor_task_ids:
            return resolved
    _log_unresolved_completion(session_id, notification_text)
    return resolved


def _extract_queue_operation_notification_ids(
    entry: dict,
    task_id_map: dict[str, set[str]] | None,
    *,
    session_id: str | None = None,
    monitor_task_ids: set[str] | None = None,
) -> set[str]:
    """Claude Codeの多段委譲では、子エージェントの完了通知が最上位トランスクリプトの`queue-operation`へ記録される。
    pyfltr: allow-comment(外部制約)
    """
    if entry.get("type") != "queue-operation" or entry.get("operation") not in {"enqueue", "remove"}:
        return set()
    content = entry.get("content")
    if not isinstance(content, str):
        return set()
    result: set[str] = set()
    for notification in _TASK_NOTIFICATION_RE.findall(content):
        result.update(
            _resolve_task_notification_ids(
                notification,
                task_id_map,
                session_id,
                monitor_task_ids=monitor_task_ids,
            )
        )
    return result


def _has_queued_task_notification(entries: list[dict]) -> bool:
    return bool(queued_task_notification_contents(entries))


def queued_task_notification_contents(entries: list[dict]) -> list[str]:
    return [content for content in queued_contents(entries) if "<task-notification>" in content]


def queued_contents(entries: list[dict]) -> list[str]:
    scoped = [entry for entry in entries if entry_in_scan_scope(entry, include_sidechain=False)]
    queued = [(index, content) for index, content in _queued(scoped) if isinstance(content, str)]
    if not any("<task-notification>" in content for _, content in queued):
        return [content for _, content in queued]
    handed_back = _handed_back_notifications(scoped)
    return [content for index, content in queued if index not in handed_back]


def _handed_back_notifications(scoped: list[dict]) -> set[int]:
    """返却メッセージは完了通知の前にも後にも届く。再開した後の通知を前の回の返却で消さないよう、再開ごとに分けて照らす。
    pyfltr: allow-comment(外部制約)
    """
    rounds: Counter[str] = Counter()
    returned: set[tuple[str, int]] = set()
    notified: dict[int, set[tuple[str, int]]] = {}
    for index, entry in enumerate(scoped):
        if entry.get("type") == "queue-operation":
            if entry.get("operation") == "enqueue" and isinstance(content := entry.get("content"), str):
                notified[index] = {
                    (task_id, rounds[task_id])
                    for notification in _TASK_NOTIFICATION_RE.findall(content)
                    for task_id in _TASK_ID_RE.findall(notification)
                }
            continue
        result = entry.get("toolUseResult")
        if isinstance(result, dict) and isinstance(resumed := result.get("resumedAgentId"), str):
            rounds[resumed] += 1
        returned.update((task_id, rounds[task_id]) for task_id in _HAND_BACK_RE.findall(_delivered_text(entry)))
    return {index for index, tasks in notified.items() if tasks and tasks <= returned}


def _delivered_text(entry: dict) -> str:
    attachment = entry.get("attachment")
    if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
        prompt = attachment.get("prompt")
        return prompt if isinstance(prompt, str) else ""
    return _delivered_user_body(entry) or ""


def _queued(scoped: list[dict]) -> list[tuple[int, object]]:
    delivered_bodies = _next_delivered_user_bodies(scoped)
    queue: deque[tuple[int, object]] = deque()
    for index, entry in enumerate(scoped):
        if entry.get("type") != "queue-operation":
            continue
        operation = entry.get("operation")
        if operation == "enqueue":
            queue.append((index, entry.get("content")))
        elif operation == "dequeue":
            _dequeue_delivered(queue, delivered_bodies[index])
        elif operation in {"remove", "popAll", "popOne"}:
            _remove_first(queue, entry.get("content"))
    return list(queue)


def _remove_first(queue: deque[tuple[int, object]], content: object) -> None:
    with contextlib.suppress(StopIteration):
        queue.remove(next(item for item in queue if item[1] == content))


def _next_delivered_user_bodies(entries: list[dict]) -> list[str | None]:
    result: list[str | None] = [None] * len(entries)
    following: str | None = None
    for index in range(len(entries) - 1, -1, -1):
        result[index] = following
        body = _delivered_user_body(entries[index])
        if body is not None:
            following = body
    return result


def _delivered_user_body(entry: dict) -> str | None:
    if entry.get("type") != "user":
        return None
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    blocks = [block for block in content if isinstance(block, dict)]
    if any(block.get("type") == "tool_result" for block in blocks):
        return None
    texts = [block["text"] for block in blocks if block.get("type") == "text" and isinstance(block.get("text"), str)]
    return "".join(texts) if texts else None


def _dequeue_delivered(queue: deque[tuple[int, object]], delivered_body: str | None) -> None:
    if not queue:
        return
    if delivered_body is not None:
        candidates = [item for _, item in queue if isinstance(item, str)]
        delivered = next((item for item in candidates if item == delivered_body), None)
        if delivered is None:
            delivered = next((item for item in candidates if item and item in delivered_body), None)
        if delivered is not None:
            _remove_first(queue, delivered)
            return
    queue.popleft()


def is_agent_task_notification(notification: str, entries: list[dict]) -> bool:
    agent_ids = _collect_agent_tool_use_ids(entries)
    tool_ids = set(_TOOL_USE_ID_RE.findall(notification))
    if tool_ids & agent_ids:
        return tool_ids <= agent_ids
    task_map = _collect_task_id_tool_use_ids(entries)
    mapped_ids: set[str] = set()
    for task_id in _TASK_ID_RE.findall(notification):
        mapped_ids.update(task_map.get(task_id, set()))
    return bool(mapped_ids) and mapped_ids <= agent_ids


def _log_unresolved_completion(session_id: str | None, detail: str) -> None:
    if session_id is None:
        return
    append_stop_log(
        session_id,
        "task_notification_unresolved",
        {"notification": diagnostic_excerpt(detail, prefix_chars=500)},
    )


def _extract_task_stop_ids(
    message: dict,
    tool_use_result: dict,
    background_task_id_map: dict[str, set[str]],
    task_id_map: dict[str, set[str]],
    session_id: str | None,
) -> set[str]:
    task_id = tool_use_result.get("task_id")
    result_message = tool_use_result.get("message")
    if not isinstance(task_id, str) or not task_id:
        return set()
    if not isinstance(result_message, str) or not result_message.startswith(_TASK_STOP_SUCCESS_PREFIX):
        return set()
    if not _message_has_non_error_tool_result(message):
        return set()
    resolved = set(background_task_id_map.get(task_id, set()))
    resolved.update(task_id_map.get(task_id, set()))
    if resolved:
        return resolved
    _log_unresolved_completion(session_id, result_message)
    return resolved


def _message_has_non_error_tool_result(message: dict) -> bool:
    content = message.get("content")
    if not isinstance(content, list):
        return False
    return any(
        isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error") is not True
        for block in content
    )


def _extract_task_notification_ids(
    message: dict,
    task_id_map: dict[str, set[str]] | None = None,
    *,
    session_id: str | None = None,
    monitor_task_ids: set[str] | None = None,
) -> set[str]:
    result: set[str] = set()

    def _resolve_notification(notification_text: str) -> None:
        result.update(_resolve_task_notification_ids(notification_text, task_id_map, session_id, monitor_task_ids))

    content = message.get("content")
    if isinstance(content, str):
        for notification in _TASK_NOTIFICATION_RE.findall(content):
            _resolve_notification(notification)
        return result
    if not isinstance(content, list):
        return result
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") != "text":
            continue
        text = block.get("text", "")
        if not isinstance(text, str):
            continue
        for notification in _TASK_NOTIFICATION_RE.findall(text):
            _resolve_notification(notification)
    return result
