import json
import pathlib
from typing import NamedTuple

from agent_toolkit._common import session_record_paths

_TAIL_BYTES = 256 * 1024


class ContextUsage(NamedTuple):
    tokens: int | None = None
    compacted_at: int = 0


def context_usage(
    session_id: str, engine: str, transcript_path: str | None, *, codex_turn_id: str | None = None
) -> ContextUsage:
    if engine not in {"claude", "codex"}:
        return ContextUsage()
    path = pathlib.Path(transcript_path) if transcript_path else None
    if path is not None and (not path.is_absolute() or not _matches(path, session_id, engine)):
        return ContextUsage()
    if path is None:
        paths = (
            session_record_paths.find_claude_records(session_id)
            if engine == "claude"
            else session_record_paths.find_codex_records(session_id)
        )
        if len(paths) != 1:
            return ContextUsage()
        path = paths[0]
    try:
        with path.open("rb") as stream:
            offset = max(0, stream.seek(0, 2) - _TAIL_BYTES)
            stream.seek(max(0, offset - 1))
            starts_with_line = offset == 0 or stream.read(1) == b"\n"
            stream.seek(offset)
            data = stream.read(_TAIL_BYTES)
    except OSError:
        return ContextUsage()
    lines = data.splitlines(keepends=True)
    position = offset + len(data)
    tokens = None
    sampled = False
    matched_turn = codex_turn_id is None
    compact_type = b"compact_boundary" if engine == "claude" else b"compacted"
    for line in reversed(lines if starts_with_line else lines[1:]):
        position -= len(line)
        turn_record = not matched_turn and any(key in line for key in (b"turn_context", b"task_started", b"token_usage_record"))
        if sampled and compact_type not in line and not turn_record:
            continue
        try:
            entry = json.loads(line)
        except UnicodeError, ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if engine == "claude":
            if entry.get("isSidechain") or entry.get("sessionId", session_id) != session_id:
                continue
            if entry.get("type") == "system" and entry.get("subtype") == "compact_boundary":
                return ContextUsage(tokens, position + 1)
            if not sampled and entry.get("type") == "assistant" and entry.get("sessionId") == session_id:
                message = entry.get("message")
                if isinstance(message, dict):
                    tokens = _claude_tokens(message.get("usage"))
                sampled = True
        else:
            payload = entry.get("payload")
            if not matched_turn and isinstance(payload, dict):
                kind = entry.get("type")
                if (
                    kind == "turn_context"
                    or (kind == "event_msg" and payload.get("type") == "task_started")
                    or (kind == "token_usage_record" and payload.get("session_id") == session_id)
                ):
                    if payload.get("turn_id") != codex_turn_id:
                        return ContextUsage()
                    matched_turn = True
            if entry.get("type") == "compacted":
                return ContextUsage(tokens, position + 1) if matched_turn else ContextUsage()
            if sampled or not isinstance(payload, dict):
                continue
            # Codexはツール完了時点でtoken_countをまだ記録していないことがある。  # pyfltr: allow-comment
            if entry.get("type") == "token_usage_record" and payload.get("session_id") == session_id:
                tokens = _usage_sum(payload.get("usage"), ("input_tokens", "output_tokens"))
                sampled = True
            elif entry.get("type") == "event_msg" and payload.get("type") == "token_count":
                info = payload.get("info")
                last_usage = info.get("last_token_usage") if isinstance(info, dict) else None
                tokens = _usage_sum(last_usage, ("input_tokens", "output_tokens"))
                sampled = True
    return ContextUsage(tokens) if matched_turn else ContextUsage()


def _matches(path: pathlib.Path, session_id: str, engine: str) -> bool:
    if engine == "claude":
        return path.name == f"{session_id}.jsonl"
    return path.name.startswith("rollout-") and path.name.endswith(f"-{session_id}.jsonl")


def _claude_tokens(usage: object) -> int | None:
    return _usage_sum(usage, ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"))


def _usage_sum(usage: object, keys: tuple[str, ...]) -> int | None:
    if not isinstance(usage, dict) or "input_tokens" not in usage:
        return None
    values = tuple(usage.get(key, 0) for key in keys)
    if any(type(value) is not int or value < 0 for value in values):
        return None
    return sum(values) or None
