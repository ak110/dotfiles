from __future__ import annotations

import bisect
import dataclasses
import datetime
import html
import json
import pathlib
import re
import typing

from agent_toolkit._atk import session_record_format
from agent_toolkit._common import display_time
from agent_toolkit._common.record_rows import is_sidechain
from agent_toolkit._common.transcript import queued_prompt_text

_TOOL_RESULT_MAX_CHARS = 2000


@dataclasses.dataclass(frozen=True)
class RecordMetadata:
    session_id: str
    title: str
    cwd: str | None
    branch: str | None
    started_at: str | None
    ended_at: str | None


def metadata_from_records(
    engine: str,
    records: list[dict[str, typing.Any]],
    session_id: str,
) -> RecordMetadata:
    cwd: str | None = None
    branch: str | None = None
    slug: str | None = None
    custom_title: str | None = None
    timestamps: list[str] = []
    for record in records:
        timestamp = record.get("timestamp")
        if isinstance(timestamp, str) and display_time.parse_or_utc(timestamp) is not None:
            timestamps.append(timestamp)
        if engine == "claude":
            cwd = cwd or _optional_text(record.get("cwd"))
            branch = branch or _optional_text(record.get("gitBranch"))
            slug = slug or _optional_text(record.get("slug"))
            if record.get("type") == "custom-title":
                custom_title = _optional_text(record.get("customTitle")) or custom_title
        elif engine == "codex":
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            if record.get("type") == "session_meta":
                cwd = cwd or _optional_text(payload.get("cwd"))
                custom_title = custom_title or _optional_text(payload.get("title"))
                git = payload.get("git")
                if isinstance(git, dict):
                    branch = branch or _optional_text(git.get("branch"))
            elif record.get("type") == "turn_context":
                cwd = cwd or _optional_text(payload.get("cwd"))
    ordered = sorted(
        timestamps, key=lambda value: display_time.parse_or_utc(value) or datetime.datetime.min.replace(tzinfo=datetime.UTC)
    )
    return RecordMetadata(
        session_id=session_id,
        title=custom_title or slug or session_id[:8],
        cwd=cwd,
        branch=branch,
        started_at=ordered[0] if ordered else None,
        ended_at=ordered[-1] if ordered else None,
    )


def render_session(
    engine: str,
    records: list[dict[str, typing.Any]],
    session_id: str,
    record_path: pathlib.Path,
    *,
    additional: typing.Sequence[tuple[pathlib.Path, list[dict[str, typing.Any]]]] = (),
    include_thinking: bool = False,
    include_subagents: bool = False,
    tool_details: bool = True,
) -> str:
    parts = [(record_path, records), *additional]
    metadata = metadata_from_records(engine, [row for _, rows in parts for row in rows] if additional else records, session_id)
    sources = [metadata_from_records(engine, rows, session_id) for _, rows in parts] if additional else [metadata]
    fields = {
        "プロジェクト": [item.cwd for item in sources],
        "ブランチ": [item.branch for item in sources],
        "タイトル": [item.title for item in sources],
    }
    common = {name: values[0] for name, values in fields.items() if len(set(values)) == 1}
    title = common.get("タイトル") or session_id[:8]
    lines = [f"# Session: {title}", "", "| 項目 | 値 |", "| --- | --- |"]
    for label, value in (
        ("セッションID", metadata.session_id),
        *common.items(),
        ("期間", _period(metadata.started_at, metadata.ended_at)),
    ):
        lines.append(f"| {label} | {_escape_cell(value or '記録なし')} |")
    lines.append("")
    level = 2 if len(common) == len(fields) else 3
    for index, (record_path, records) in enumerate(parts):
        if len(common) != len(fields):
            lines.extend(["---", "", f"## 記録 {index + 1}", ""])
        for name, values in fields.items():
            if name not in common:
                lines.extend([f"{name}: {_escape_cell(values[index] or '記録なし')}", ""])
        _render_events(
            lines,
            session_record_format.record_events(engine, _display_records(engine, records)),
            heading_level=level,
            include_thinking=include_thinking,
            tool_details=tool_details,
        )
        if include_subagents and engine == "claude":
            for item in session_record_format.claude_subagents(record_path) or []:
                raw_path = item.get("path")
                if not isinstance(raw_path, str):
                    continue
                child_path = pathlib.Path(raw_path)
                try:
                    child_records, _ = session_record_format.parse_records(child_path.read_bytes())
                except OSError:
                    continue
                description = _optional_text(item.get("description")) or _optional_text(item.get("agent_id")) or "Subagent"
                lines.extend([f"{'#' * level} Subagent: {description}", ""])
                agent_type = _optional_text(item.get("agent_type"))
                if agent_type:
                    lines.extend([f"Type: {agent_type}", ""])
                _render_events(
                    lines,
                    session_record_format.record_events(
                        "claude", _display_records("claude", child_records, is_subagent=True), subagent=True
                    ),
                    heading_level=level + 1,
                    include_thinking=include_thinking,
                    tool_details=tool_details,
                )
    return "\n".join(lines).rstrip() + "\n"


def _display_records(
    engine: str,
    records: list[dict[str, typing.Any]],
    *,
    is_subagent: bool = False,
) -> list[dict[str, typing.Any]]:
    if engine != "claude":
        return records
    absorbed = _absorbed_enqueues(records)
    selected: list[dict[str, typing.Any]] = []
    for index, record in enumerate(records):
        if is_sidechain(record) and not is_subagent:
            continue
        if record.get("type") == "user" and record.get("isMeta"):
            continue
        if record.get("type") == "queue-operation":
            content = record.get("content")
            if record.get("operation") != "enqueue" or not isinstance(content, str) or content.startswith("<"):
                continue
            if index not in absorbed:
                selected.append({"type": "user", "timestamp": record.get("timestamp"), "message": {"content": content}})
            continue
        selected.append(record)
    selected.sort(key=lambda item: display_time.iso_sort_key(_optional_text(item.get("timestamp"))))
    return selected


def _queue_scope(record: dict[str, typing.Any]) -> tuple[str | None, bool]:
    return _optional_text(record.get("sessionId")), is_sidechain(record)


def _human_queued_attachment(delivery: dict[str, typing.Any]) -> dict[str, typing.Any] | None:
    if delivery.get("type") != "attachment":
        return None
    attachment = delivery.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
        return None
    origin = attachment.get("origin")
    if isinstance(origin, dict) and origin.get("kind") == "human" and attachment.get("commandMode") != "task-notification":
        return attachment
    return None


@dataclasses.dataclass
class _QueueCandidates:
    enqueues: list[int] = dataclasses.field(default_factory=list)
    uncertain_removals: list[int] = dataclasses.field(default_factory=list)

    def clear(self) -> None:
        self.enqueues.clear()
        self.uncertain_removals.clear()

    def remove_unknown(self, index: int) -> None:
        if self.enqueues:
            self.uncertain_removals.append(index)
            if len(self.enqueues) == len(self.uncertain_removals):
                self.clear()

    def remove_known(self, position: int) -> None:
        self.enqueues.pop(position)
        for count in range(len(self.uncertain_removals), 0, -1):
            if bisect.bisect_left(self.enqueues, self.uncertain_removals[count - 1]) == count:
                del self.enqueues[:count]
                del self.uncertain_removals[:count]
                break


def _absorbed_enqueues(records: list[dict[str, typing.Any]]) -> set[int]:
    deliveries: dict[tuple[tuple[str | None, bool], bool, str], list[int]] = {}
    for index, record in enumerate(records):
        if (attachment := _human_queued_attachment(record)) is not None:
            delivery_id = _optional_text(attachment.get("delivery_id"))
            if identity := delivery_id or _optional_text(attachment.get("source_uuid")):
                deliveries.setdefault((_queue_scope(record), delivery_id is not None, identity), []).append(index)

    pending: dict[tuple[str | None, bool], _QueueCandidates] = {}
    used_deliveries: set[int] = set()
    absorbed: set[int] = set()
    for index, record in enumerate(records):
        if record.get("type") != "queue-operation":
            continue
        scope = _queue_scope(record)
        state = pending.get(scope)
        if state is None:
            pending[scope] = state = _QueueCandidates()
        queue = state.enqueues
        operation = record.get("operation")
        if operation == "enqueue":
            queue.append(index)
            continue
        if operation not in ("remove", "popAll", "popOne", "dequeue"):
            continue

        matched_index = None
        delivered = False
        prompt = None
        reason = record.get("reason")
        delivery_id = _optional_text(record.get("deliveryId"))
        identity = delivery_id or _optional_text(record.get("commandUuid"))
        if operation == "remove" and reason == "absorbed_mid_turn":
            if identity is not None:
                matches = deliveries.get((scope, delivery_id is not None, identity), [])
                if len(matches) == 1:
                    matched_index = matches[0]
            elif index + 1 < len(records) and _queue_scope(records[index + 1]) == scope:
                matched_index = index + 1
            if (
                matched_index is not None
                and matched_index not in used_deliveries
                and (attachment := _human_queued_attachment(records[matched_index])) is not None
                and (identity is not None or not (attachment.get("delivery_id") or attachment.get("source_uuid")))
            ):
                prompt = queued_prompt_text(attachment.get("prompt"))
                delivered = True
                used_deliveries.add(matched_index)

        content = record.get("content")
        if not isinstance(content, (str, list)):
            if identity is not None and delivered:
                for position, queued_index in enumerate(queue):
                    if not isinstance(records[queued_index].get("content"), (str, list)):
                        state.remove_known(position)
                        break
                continue
            if operation == "remove" and reason == "dropped_by_hook":
                state.remove_unknown(index)
                continue
            queued = [records[queued_index].get("content") for queued_index in queue]
            candidates = [item for item in queued if prompt is not None and queued_prompt_text(item) == prompt]
            if identity is not None or len(candidates) != 1 or any(not isinstance(item, (str, list)) for item in queued):
                if operation != "remove":
                    state.clear()
                continue
            content = candidates[0]

        for position, queued_index in enumerate(queue):
            if records[queued_index].get("content") != content:
                continue
            if (
                state.uncertain_removals
                and queued_index < state.uncertain_removals[-1]
                and any(records[other].get("content") == content for other in queue[position + 1 :])
            ):
                state.remove_unknown(index)
                break
            state.remove_known(position)
            if isinstance(content, str) and content == prompt and matched_index is not None and queued_index < matched_index:
                absorbed.add(queued_index)
            break
    return absorbed


def _render_events(
    lines: list[str],
    events: list[session_record_format.SessionEvent],
    *,
    heading_level: int,
    include_thinking: bool,
    tool_details: bool,
) -> None:
    results: dict[str, list[str]] = {}
    for event in events:
        if event.kind == "tool_result" and event.call_id and event.text:
            results.setdefault(event.call_id, []).append(event.text)
    role: str | None = None
    message_id: str | None = None
    turn: list[session_record_format.SessionEvent] = []
    for event in events:
        if event.kind == "user":
            next_role = "Human"
        elif event.kind in {"assistant", "thinking", "tool_call"}:
            if event.kind == "thinking" and not include_thinking:
                continue
            next_role = "Assistant"
        else:
            continue
        if role is not None and (next_role != role or next_role == "Assistant" and event.message_id != message_id):
            _render_turn(lines, role, turn, results, heading_level=heading_level, tool_details=tool_details)
            turn = []
        role = next_role
        message_id = event.message_id
        turn.append(event)
    if role is not None:
        _render_turn(lines, role, turn, results, heading_level=heading_level, tool_details=tool_details)


def _render_turn(
    lines: list[str],
    role: str,
    events: list[session_record_format.SessionEvent],
    results: dict[str, list[str]],
    *,
    heading_level: int,
    tool_details: bool,
) -> None:
    lines.extend(["---", "", f"{'#' * heading_level} {role}", ""])
    for event in events:
        if event.kind in {"user", "assistant"} and event.text:
            lines.extend([event.text, ""])
        elif event.kind == "thinking" and event.text:
            lines.extend(["<details>", "<summary>Thinking</summary>", "", event.text, "", "</details>", ""])
        elif event.kind == "tool_call":
            _render_tool_call(lines, event, results.get(event.call_id or "", []), tool_details=tool_details)


def _render_tool_call(
    lines: list[str],
    event: session_record_format.SessionEvent,
    results: list[str],
    *,
    tool_details: bool,
) -> None:
    raw_input = event.detail.get("input") if event.detail else None
    summary = _tool_summary(event.name or "Unknown", raw_input)
    if not tool_details:
        lines.extend([f"> Tool: {summary}", ""])
        return
    lines.extend(["<details>", f"<summary>Tool: {html.escape(summary)}</summary>", ""])
    if raw_input is not None:
        input_text = json.dumps(raw_input, ensure_ascii=False, indent=2) if not isinstance(raw_input, str) else raw_input
        lines.extend([*_fenced(input_text, "json"), ""])
    if results:
        result_text = "\n".join(results)
        if len(result_text) > _TOOL_RESULT_MAX_CHARS:
            result_text = result_text[:_TOOL_RESULT_MAX_CHARS] + "\n\n...（以下省略）"
        lines.extend(["**Result:**", "", *_fenced(result_text), ""])
    lines.extend(["</details>", ""])


def _tool_summary(name: str, raw_input: typing.Any) -> str:
    parsed = raw_input
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except json.JSONDecodeError:
            parsed = {}
    inputs = parsed if isinstance(parsed, dict) else {}
    keys = {
        "Bash": "command",
        "Read": "file_path",
        "Write": "file_path",
        "Edit": "file_path",
        "Grep": "pattern",
        "Glob": "pattern",
        "Agent": "description",
        "Skill": "skill",
        "TaskCreate": "subject",
        "TaskUpdate": "taskId",
    }
    value = inputs.get(keys.get(name, ""))
    if not isinstance(value, str):
        return name
    value = " ".join(value.split())
    if name == "Bash" and len(value) > 80:
        value = value[:77] + "..."
    if name in {"Agent", "TaskCreate"}:
        return f"{name} — {value}"
    prefix = "#" if name == "TaskUpdate" else ""
    return f"{name} — `{prefix}{value}`"


def _fenced(value: str, language: str = "") -> list[str]:
    longest = max((len(run) for run in re.findall(r"`+", value)), default=0)
    fence = "`" * max(3, longest + 1)
    return [f"{fence}{language}", value, fence]


def _period(started_at: str | None, ended_at: str | None) -> str | None:
    if started_at is None:
        return None
    start = _format_timestamp(started_at)
    end = _format_timestamp(ended_at) if ended_at else start
    return f"{start} 〜 {end}"


def _format_timestamp(value: str) -> str:
    parsed = display_time.parse_or_utc(value)
    return display_time.format_display_time(parsed, seconds=True) if parsed is not None else value


def _optional_text(value: typing.Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _escape_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\r", " ").replace("\n", " ")
