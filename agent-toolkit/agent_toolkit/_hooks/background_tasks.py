"""判定は`launched - completed`の残りが空でないことで行う（起動集合だけで判定すると完了通知を受け取った後も真を返し続
け、以後のターンが状態を述べただけで終わってもすべて判定を通過する）。 pyfltr: allow-comment(判断の理由)
"""

import json
import os
import pathlib
import re
import sys
import time

lazy from agent_toolkit._common import delegated_session, function_hook_requests
lazy from agent_toolkit._hooks import agents_server_observations as _agents_server_observations
lazy from agent_toolkit._hooks.background_tasks_constants import (
    _ASYNC_WAIT_TOOLS,
    _DEBUG_TRUTHY_VALUES,
    _PENDING_ASYNC_WORK_CACHE,
)
lazy from agent_toolkit._hooks.background_tasks_entries import (
    describe_pending_background_entries,
)
lazy from agent_toolkit._hooks.background_tasks_launches import (
    background_task_id_from_notice,
    collect_background_task_id_tool_use_ids,
)
lazy from agent_toolkit._hooks.background_tasks_notifications import (
    _has_queued_task_notification,
    is_agent_task_notification,
    queued_task_notification_contents,
)
lazy from agent_toolkit._hooks.host import is_codex_payload
lazy from agent_toolkit._hooks.stop_session import append_stop_log
lazy from agent_toolkit._hooks.transcript_scan import (
    last_tool_use_block,
    read_transcript_entries_cached,
)

__all__ = [
    "background_task_id_from_notice",
    "collect_background_task_id_tool_use_ids",
    "is_agent_task_notification",
    "queued_task_notification_contents",
]


def observe_repl_bash(payload: dict, *, completed: bool = False) -> None:
    identifier = payload.get("tool_use_id")
    session = payload.get("session_id")
    if (
        payload.get("tool_name") != "Bash"
        or payload.get("agent_id") is not None
        or delegated_session.is_delegated(os.environ)
        or not isinstance(identifier, str)
        or re.fullmatch(r"repl_[A-Za-z0-9_-]{1,128}", identifier) is None
        or not isinstance(session, str)
        or not session
    ):
        return
    try:
        if completed:
            function_hook_requests.enqueue(session, "background_complete", {"id": identifier})
            return
        inputs = payload.get("tool_input")
        if not isinstance(inputs, dict) or not isinstance(inputs.get("command"), str):
            return
        timeout = inputs.get("timeout", int(os.environ.get("BASH_DEFAULT_TIMEOUT_MS", "120000")))
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 0 < timeout <= 7_200_000:
            return
        function_hook_requests.enqueue(
            session,
            "repl_bash_started",
            {"id": identifier, "command": inputs["command"], "expires": time.time() + timeout / 1000 + 5},
        )
    except (OSError, ValueError) as error:
        append_stop_log(session, "repl_bash_observation_error", {"error": str(error)})


def _pending_cache_key(
    transcript_path: str,
    session_id: str,
    background_tasks: object,
    session_state: object,
) -> tuple[object, ...]:
    try:
        stat = pathlib.Path(transcript_path).stat()
        transcript_state: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        transcript_state = None
    try:
        background_state = json.dumps(background_tasks, ensure_ascii=False, sort_keys=True)
    except TypeError, ValueError:
        background_state = repr(background_tasks)
    try:
        stored_state = json.dumps(session_state, ensure_ascii=False, sort_keys=True)
    except TypeError, ValueError:
        stored_state = repr(session_state)
    return transcript_path, session_id, background_state, stored_state, transcript_state


def _valid_background_tasks(background_tasks: object) -> list[dict]:
    if not isinstance(background_tasks, list):
        return []
    return [task for task in background_tasks if isinstance(task, dict) and isinstance(task.get("type"), str) and task["type"]]


def active_non_teammate_tasks(background_tasks: object) -> list[dict]:
    return [task for task in _valid_background_tasks(background_tasks) if task["type"] != "teammate"]


def _describe_background_tasks(background_tasks: object) -> tuple[int, int, bool]:
    if not isinstance(background_tasks, list):
        return 0, 0, False
    valid_tasks = _valid_background_tasks(background_tasks)
    non_teammate_tasks = len(active_non_teammate_tasks(background_tasks))
    return len(valid_tasks), non_teammate_tasks, len(valid_tasks) == len(background_tasks)


def is_pending_async_work_from_payload(payload: dict, session_id: str, *, session_state: object) -> bool:
    """Stop入力のtranscriptパスを正規化し、入力と保存状態から非同期待機を判定する。

    Codexの入力では常に偽を返す。Codexの最上位には背景の完了通知で同じ会話を再開する待機がなく、
    待機を理由に終了を許すと対話のオーケストレーターが入力待ちで止まるためである（結果は同じターンの中で回収する）。
    pyfltr: allow-comment(判断の理由)
    """
    if is_codex_payload(payload):
        return False
    raw_transcript = payload.get("transcript_path", "")
    return is_pending_async_work(
        raw_transcript if isinstance(raw_transcript, str) else "",
        session_id,
        background_tasks=payload.get("background_tasks"),
        session_state=session_state,
    )


def is_pending_async_work(
    transcript_path: str,
    session_id: str,
    *,
    background_tasks: object = None,
    session_state: object,
    owner_agent_id: str = "main",
) -> bool:
    return (
        pending_async_status(
            transcript_path,
            session_id,
            background_tasks=background_tasks,
            session_state=session_state,
            owner_agent_id=owner_agent_id,
        )
        != "complete"
    )


def pending_async_status(
    transcript_path: str,
    session_id: str,
    *,
    background_tasks: object = None,
    session_state: object,
    owner_agent_id: str = "main",
) -> str:
    """MCPツールのバックグラウンドタスクへの移行はStop入力へ現れないため、transcriptから復元した残差を独立した根
    拠とする。 pyfltr: allow-comment(外部制約)
    """
    pending_observation = _agents_server_observations.has_pending_owned_observation(
        session_state, owner_agent_id, conversation_id=session_id
    )
    observation_key = owner_agent_id, pending_observation
    cache_key = (*_pending_cache_key(transcript_path, session_id, background_tasks, session_state), observation_key)
    if cache_key in _PENDING_ASYNC_WORK_CACHE:
        return _PENDING_ASYNC_WORK_CACHE[cache_key]

    entries = read_transcript_entries_cached(transcript_path)
    cache_key = (*_pending_cache_key(transcript_path, session_id, background_tasks, session_state), observation_key)
    last_tool_use = last_tool_use_block(entries)
    last_async = _last_tool_use_is_async_wait(last_tool_use)
    launched, completed, host_reported_launched = describe_pending_background_entries(
        entries,
        session_id,
        transcript_path=transcript_path,
    )
    remainder = launched - completed
    host_reported_remainder = host_reported_launched - completed
    unreported_remainder = remainder - host_reported_remainder
    payload_valid, payload_non_teammate, payload_authoritative = _describe_background_tasks(background_tasks)
    queued_notification = _has_queued_task_notification(entries)
    pending_sources: list[str] = []
    if payload_non_teammate:
        pending_sources.append("background_tasks")
    if last_async:
        pending_sources.append("last_tool")
    if host_reported_remainder and not payload_authoritative:
        pending_sources.append("transcript")
    if unreported_remainder:
        pending_sources.append("transcript_unreported")
    if queued_notification:
        pending_sources.append("queued_notification")
    if pending_observation:
        pending_sources.append("agents_server_observation")
    source = "+".join(pending_sources) if pending_sources else "none"
    background = bool(payload_non_teammate or (host_reported_remainder and not payload_authoritative) or unreported_remainder)
    pending = background or last_async or queued_notification or pending_observation
    last_tool = _describe_last_tool_use(last_tool_use)
    _emit_debug(
        pending,
        last_tool,
        launched,
        completed,
        payload_valid=payload_valid,
        payload_non_teammate=payload_non_teammate,
        payload_authoritative=payload_authoritative,
        source=source,
    )
    append_stop_log(
        session_id,
        "is_pending_async_work_result",
        {
            "result": pending,
            "last_tool": last_tool,
            "launched": len(launched),
            "pending": len(remainder),
            "pending_unreported": len(unreported_remainder),
            "pending_ids": ",".join(sorted(remainder)[:3]) if remainder else "-",
            "payload_valid": payload_valid,
            "payload_non_teammate": payload_non_teammate,
            "payload_authoritative": payload_authoritative,
            "pending_observation": pending_observation,
            "source": source,
        },
    )
    _PENDING_ASYNC_WORK_CACHE.clear()
    status = "pending-background" if background else "pending" if pending else "complete"
    _PENDING_ASYNC_WORK_CACHE[cache_key] = status
    return status


def _emit_debug(
    result: bool,
    last_tool: str,
    launched: set[str],
    completed: set[str],
    *,
    payload_valid: int,
    payload_non_teammate: int,
    payload_authoritative: bool,
    source: str,
) -> None:
    raw = os.environ.get("AGENT_TOOLKIT_STOP_GATE_DEBUG", "")
    if raw.lower() not in _DEBUG_TRUTHY_VALUES:
        return
    remainder = launched - completed
    head_ids = ",".join(sorted(remainder)[:3]) if remainder else "-"
    print(
        f"_stop_gate result={result} last_tool={last_tool} "
        f"launched={len(launched)} pending={len(remainder)} pending_ids={head_ids} "
        f"payload_valid={payload_valid} payload_non_teammate={payload_non_teammate} "
        f"payload_authoritative={payload_authoritative} source={source}",
        file=sys.stderr,
    )


def _last_tool_use_is_async_wait(last_tool_use: dict | None) -> bool:
    if last_tool_use is None:
        return False
    name = last_tool_use.get("name", "")
    if name in _ASYNC_WAIT_TOOLS:
        return True
    if name == "Bash":
        tool_input = last_tool_use.get("input")
        if isinstance(tool_input, dict) and tool_input.get("run_in_background") is True:
            return True
    return False


def _describe_last_tool_use(last_tool_use: dict | None) -> str:
    if last_tool_use is None:
        return "-"
    name = last_tool_use.get("name", "")
    if name == "Bash":
        tool_input = last_tool_use.get("input")
        bg = isinstance(tool_input, dict) and tool_input.get("run_in_background") is True
        return f"Bash(bg={bg})"
    return name or "-"
