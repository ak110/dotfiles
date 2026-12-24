import contextlib
import hashlib
import json
import pathlib
import typing
lazy import collections.abc

from agent_toolkit._common import json_file
lazy from agent_toolkit._common import state_paths
lazy from agent_toolkit._common import transcript as _transcript
lazy from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._hooks.background_tasks_constants import _TASK_NOTIFICATION_RE
lazy from agent_toolkit._hooks.background_tasks_launches import (
    _collect_agent_tool_use_ids,
    _collect_mcp_background_task_id_tool_use_ids,
    _collect_mcp_tool_use_ids,
    _collect_monitor_task_ids,
    _collect_sendmessage_tool_use_ids,
    _collect_task_id_tool_use_ids,
    _extract_agent_launch_id,
    _extract_sendmessage_bg_resume_id,
    collect_background_task_id_tool_use_ids,
)
lazy from agent_toolkit._hooks.background_tasks_notifications import (
    _extract_queue_operation_notification_ids,
    _extract_task_notification_ids,
    _extract_task_stop_ids,
    _resolve_task_notification_ids,
)
lazy from agent_toolkit._hooks.transcript_scan import entry_in_scan_scope, extract_tool_result_id


def _read_child_transcript_entries(transcript_path: str) -> list[dict] | None:
    lines = _transcript.read_transcript_lines(transcript_path)
    if lines is None:
        return None
    entries: list[dict] = []
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError, ValueError:
            return None
        if not isinstance(entry, dict):
            return None
        entries.append(entry)
    return entries


def describe_pending_background_entries(
    entries: list[dict],
    session_id: str | None = None,
    *,
    include_sidechain: bool = False,
    kinds: collections.abc.Collection[str] = ("agent", "bash", "sendmessage", "mcp"),
    transcript_path: str | None = None,
) -> tuple[set[str], set[str], set[str]]:
    launched: set[str] = set()
    completed: set[str] = set()
    host_reported_launched: set[str] = set()
    sendmessage_ids = _collect_sendmessage_tool_use_ids(entries, include_sidechain=include_sidechain)
    agent_ids = _collect_agent_tool_use_ids(entries, include_sidechain=include_sidechain)
    mcp_ids = _collect_mcp_tool_use_ids(entries, include_sidechain=include_sidechain)
    mcp_background_tasks = _collect_mcp_background_task_id_tool_use_ids(
        entries,
        mcp_ids,
        include_sidechain=include_sidechain,
    )
    task_id_map = _collect_task_id_tool_use_ids(entries, include_sidechain=include_sidechain)
    background_task_id_map = collect_background_task_id_tool_use_ids(
        entries,
        include_sidechain=include_sidechain,
    )
    for task_id, tool_use_ids in mcp_background_tasks.items():
        task_id_map.setdefault(task_id, set()).update({task_id, *tool_use_ids})
    if "agent" in kinds and not include_sidechain:
        nested_launched, nested_task_id_map = _collect_nested_agent_launches(transcript_path)
        launched.update(nested_launched)
        host_reported_launched.update(nested_launched)
        for task_id, tool_use_ids in nested_task_id_map.items():
            task_id_map.setdefault(task_id, set()).update(tool_use_ids)
    monitor_task_ids = _collect_monitor_task_ids(entries, include_sidechain=include_sidechain)
    for entry in entries:
        if not entry_in_scan_scope(entry, include_sidechain=include_sidechain):
            continue
        entry_type = entry.get("type")
        if entry_type == "user":
            message = entry.get("message")
            if not isinstance(message, dict):
                continue
            tool_use_result = entry.get("toolUseResult")
            agent_launch_id = (
                _extract_agent_launch_id(message, tool_use_result, agent_ids)
                if isinstance(tool_use_result, dict) and "agent" in kinds
                else None
            )
            if agent_launch_id is not None:
                launched.add(agent_launch_id)
                host_reported_launched.add(agent_launch_id)
            elif (
                isinstance(tool_use_result, dict)
                and isinstance(tool_use_result.get("backgroundTaskId"), str)
                and "bash" in kinds
            ):
                tool_use_id = extract_tool_result_id(message)
                if tool_use_id is not None:
                    launched.add(tool_use_id)
                    host_reported_launched.add(tool_use_id)
            elif "sendmessage" in kinds:
                resumed_id = _extract_sendmessage_bg_resume_id(message, tool_use_result, sendmessage_ids)
                if resumed_id is not None:
                    launched.add(resumed_id)
                    host_reported_launched.add(resumed_id)
            if isinstance(tool_use_result, dict):
                completed.update(
                    _extract_task_stop_ids(
                        message,
                        tool_use_result,
                        background_task_id_map,
                        task_id_map,
                        session_id,
                    )
                )
            completed.update(
                _extract_task_notification_ids(
                    message,
                    task_id_map,
                    session_id=session_id,
                    monitor_task_ids=monitor_task_ids,
                )
            )
        elif entry_type == "attachment":
            # Claude Code 2.1系以降、background task完了通知はattachmentエントリ経由で記録される。
            # pyfltr: allow-comment(外部制約)
            attachment = entry.get("attachment")
            if not isinstance(attachment, dict):
                continue
            if attachment.get("commandMode") != "task-notification":
                continue
            prompt = attachment.get("prompt")
            if not isinstance(prompt, str):
                continue
            for notification in _TASK_NOTIFICATION_RE.findall(prompt):
                completed.update(
                    _resolve_task_notification_ids(
                        notification,
                        task_id_map,
                        session_id,
                        monitor_task_ids=monitor_task_ids,
                    )
                )
        else:
            completed.update(
                _extract_queue_operation_notification_ids(
                    entry,
                    task_id_map,
                    session_id=session_id,
                    monitor_task_ids=monitor_task_ids,
                )
            )
    if "mcp" in kinds:
        launched.update(mcp_background_tasks)
    return launched, completed, host_reported_launched


def _collect_nested_agent_launches(
    transcript_path: str | None,
) -> tuple[set[str], dict[str, set[str]]]:
    """子ごとの結果は、子transcriptとmetadataのサイズ・更新時刻を鍵に保存し、変わった子だけを解析し直す。
    Stopごとにすべての子を解析すると、子の多い会話（子149件・207MB）でStop 1回にCPU約1.9秒を使っていた。
    pyfltr: allow-comment(判断の理由)
    """
    if not isinstance(transcript_path, str) or not transcript_path:
        return set(), {}
    subagents_dir = pathlib.Path(transcript_path).with_suffix("") / "subagents"
    try:
        child_paths = sorted(subagents_dir.glob("agent-*.jsonl"))
    except OSError:
        return set(), {}

    cache_path = nested_launch_cache_directory() / f"{hashlib.sha256(transcript_path.encode()).hexdigest()[:32]}.json"
    cached = json_file.read_object(cache_path) or {}
    current: dict[str, _ChildLaunches] = {}
    launched: set[str] = set()
    task_id_map: dict[str, set[str]] = {}
    for child_path in child_paths:
        metadata_path = child_path.with_name(f"{child_path.stem}.meta.json")
        try:
            stamp = [*_file_stamp(child_path), *_file_stamp(metadata_path)]
        except OSError:
            continue
        result = _cached_result(cached.get(child_path.name), stamp)
        if result is None:
            parsed = _child_agent_launches(child_path, metadata_path)
            if parsed is None:
                continue
            result = _ChildLaunches(stamp=stamp, launched=parsed[0], task_ids=parsed[1])
        current[child_path.name] = result
        launched.update(result["launched"])
        for agent_id, launch_ids in result["task_ids"].items():
            task_id_map.setdefault(agent_id, set()).update(launch_ids)
    if current != cached:
        with contextlib.suppress(OSError):
            atomic_write(cache_path, json.dumps(current, ensure_ascii=False))
    return launched, task_id_map


def nested_launch_cache_directory() -> pathlib.Path:
    return state_paths.state_dir() / "nested-agent-launches"


def sweep_nested_launch_caches(*, max_age_seconds: float, now: float) -> None:
    try:
        paths = tuple(nested_launch_cache_directory().glob("*.json"))
    except OSError:
        return
    for path in paths:
        with contextlib.suppress(OSError):
            if now - path.stat().st_mtime > max_age_seconds:
                path.unlink()


def _file_stamp(path: pathlib.Path) -> list[int]:
    metadata = path.stat()
    return [metadata.st_size, metadata.st_mtime_ns]


class _ChildLaunches(typing.TypedDict):
    stamp: list[int]
    launched: list[str]
    task_ids: dict[str, list[str]]


def _cached_result(value: object, stamp: list[int]) -> _ChildLaunches | None:
    if not isinstance(value, dict) or value.get("stamp") != stamp:
        return None
    launched, task_ids = value.get("launched"), value.get("task_ids")
    if (
        isinstance(launched, list)
        and all(isinstance(item, str) for item in launched)
        and isinstance(task_ids, dict)
        and all(isinstance(ids, list) and all(isinstance(item, str) for item in ids) for ids in task_ids.values())
    ):
        return _ChildLaunches(stamp=stamp, launched=launched, task_ids=task_ids)
    return None


def _child_agent_launches(
    child_path: pathlib.Path, metadata_path: pathlib.Path
) -> tuple[list[str], dict[str, list[str]]] | None:
    """metadataまたはtranscriptの読取失敗・破損は一時的な失敗の可能性があるため`None`を返し、呼び出し側は保存しない。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not _is_direct_subagent_metadata(metadata):
        return [], {}
    child_entries = _read_child_transcript_entries(str(child_path))
    if child_entries is None:
        return None
    if not child_entries:
        return [], {}
    agent_ids = _collect_agent_tool_use_ids(child_entries, include_sidechain=True)
    launched: set[str] = set()
    task_ids: dict[str, set[str]] = {}
    for entry in child_entries:
        if entry.get("type") != "user":
            continue
        tool_use_result = entry.get("toolUseResult")
        if not isinstance(tool_use_result, dict):
            continue
        message = entry.get("message")
        if not isinstance(message, dict):
            continue
        agent_launch_id = _extract_agent_launch_id(message, tool_use_result, agent_ids)
        if agent_launch_id is None:
            continue
        launched.add(agent_launch_id)
        agent_id = tool_use_result.get("agentId")
        if isinstance(agent_id, str) and agent_id:
            task_ids.setdefault(agent_id, set()).add(agent_launch_id)
    return sorted(launched), {key: sorted(value) for key, value in task_ids.items()}


def _is_direct_subagent_metadata(metadata: object) -> bool:
    if not isinstance(metadata, dict):
        return False
    parent_agent_id = metadata.get("parentAgentId")
    if parent_agent_id not in (None, ""):
        return False
    spawn_depth = metadata.get("spawnDepth")
    return isinstance(spawn_depth, int) and not isinstance(spawn_depth, bool) and spawn_depth == 1
