import json
import pathlib
import re
from typing import NamedTuple

from agent_toolkit._common import json_lines, session_record_paths

_TAIL_BYTES = 256 * 1024
_AGENT_ID = re.compile(r"[A-Za-z0-9_-]+")


class ContextUsage(NamedTuple):
    tokens: int | None = None
    compacted_at: int = 0
    tail_start: int = 0
    checked_to: int = 0
    record: str = ""


def context_usage(
    session_id: str,
    engine: str,
    transcript_path: str | None,
    *,
    codex_turn_id: str | None = None,
    agent_id: str | None = None,
) -> ContextUsage:
    """`agent_id`はホストの組み込みの子の識別子。

    指定すると親の記録ではなく、その子の記録の、その子の行だけを読む。  pyfltr: allow-comment
    """
    if engine not in {"claude", "codex"}:
        return ContextUsage()
    path = pathlib.Path(transcript_path) if transcript_path else None
    if path is not None and (not path.is_absolute() or (agent_id is None and not _matches(path, session_id, engine))):
        return ContextUsage()
    if agent_id is not None:
        path = _child_record(session_id, engine, path, agent_id)
        if path is None:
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
    complete = data.rfind(b"\n") + 1
    if not complete:
        return ContextUsage()
    skip = 0 if starts_with_line else data.index(b"\n") + 1
    tail_start = offset + skip
    checked_to = offset + complete
    tokens, compacted_at = _latest(data[skip:complete], checked_to, session_id, engine, codex_turn_id, agent_id)
    return ContextUsage(tokens, compacted_at, tail_start, checked_to, str(path))


def _child_record(session_id: str, engine: str, parent: pathlib.Path | None, agent_id: str) -> pathlib.Path | None:
    """組み込みの子の記録の所在。

    Claude Codeのhookの`transcript_path`は子の中の発火でも親の記録を指し、子の記録はその横の
    `<会話ID>/subagents/agent-<agent_id>.jsonl`にある。
    Codexの子のhookの`transcript_path`は子自身のロールアウト記録で、`session_id`は親の会話IDである。
    使用量の行は`thread_id`で子を示す。  pyfltr: allow-comment
    """
    if _AGENT_ID.fullmatch(agent_id) is None:
        return None
    if engine == "claude":
        if parent is None or not _matches(parent, session_id, engine):
            return None
        path = parent.with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl"
        return path if path.is_file() else None
    if parent is not None:
        return parent if _matches(parent, agent_id, engine) else None
    paths = session_record_paths.find_codex_records(agent_id)
    return paths[0] if len(paths) == 1 else None


def _latest(
    data: bytes, position: int, session_id: str, engine: str, turn_id: str | None, agent_id: str | None
) -> tuple[int | None, int]:
    tokens = None
    sampled = False
    anchored = engine == "claude"
    compacted_at = 0
    offset = position - len(data)
    cursor = len(data)
    for line in reversed(json_lines.split_lines(data)):
        cursor = data.rfind(b"\n", 0, cursor - 1) + 1
        if sampled and anchored and _marker_word(engine) not in line:
            continue
        entry = _decode(line)
        if entry is None:
            continue
        if not compacted_at and _is_marker(entry, session_id, engine, agent_id):
            compacted_at = offset + cursor + 1
            if anchored:
                return tokens, compacted_at
            sampled = True
        if sampled and anchored:
            continue
        if engine == "claude":
            if (
                entry.get("type") == "assistant"
                and _own_claude(entry, session_id, agent_id)
                and entry.get("sessionId") == session_id
            ):
                message = entry.get("message")
                tokens = _claude_tokens(message.get("usage")) if isinstance(message, dict) else None
                sampled = True
            continue
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = entry.get("type")
        event = payload.get("type")
        if kind == "turn_context" or (kind == "event_msg" and event == "task_started"):
            current = payload.get("turn_id")
            if not sampled or not isinstance(current, str) or not current or (turn_id is not None and current != turn_id):
                return None, compacted_at
            if compacted_at:
                return tokens, compacted_at
            anchored = True
        elif (
            not sampled
            and kind == "token_usage_record"
            and (payload.get("session_id") == session_id if agent_id is None else payload.get("thread_id") == agent_id)
        ):
            observed = payload.get("turn_id")
            if isinstance(observed, str) and observed:
                if turn_id is not None and observed != turn_id:
                    return None, 0
                anchored = True
            tokens = _usage_sum(payload.get("usage"), ("input_tokens", "output_tokens"))
            sampled = True
        elif not sampled and kind == "event_msg" and event == "token_count":
            info = payload.get("info")
            last_usage = info.get("last_token_usage") if isinstance(info, dict) else None
            tokens = _usage_sum(last_usage, ("input_tokens", "output_tokens"))
            sampled = True
    return tokens if anchored else None, compacted_at


def compaction_in_gap(
    path: str, session_id: str, engine: str, start: int, end: int, *, agent_id: str | None = None
) -> int | None:
    position = start
    latest = 0
    word = _marker_word(engine)
    try:
        with pathlib.Path(path).open("rb") as stream:
            stream.seek(start)
            while position < end:
                line = stream.readline(end - position)
                if not line.endswith(b"\n"):
                    return None
                if word in line:
                    entry = _decode(line)
                    if entry is not None and _is_marker(entry, session_id, engine, agent_id):
                        latest = position + 1
                position += len(line)
    except OSError:
        return None
    return latest


def _decode(line: bytes) -> dict | None:
    try:
        entry = json.loads(line)
    except UnicodeError, ValueError:
        return None
    return entry if isinstance(entry, dict) else None


def _marker_word(engine: str) -> bytes:
    return b"compact_boundary" if engine == "claude" else b"compacted"


def _own_claude(entry: dict, session_id: str, agent_id: str | None) -> bool:
    if entry.get("sessionId", session_id) != session_id:
        return False
    if agent_id is None:
        return not entry.get("isSidechain")
    return bool(entry.get("isSidechain")) and entry.get("agentId") == agent_id


def _is_marker(entry: dict, session_id: str, engine: str, agent_id: str | None) -> bool:
    if engine == "claude":
        return (
            _own_claude(entry, session_id, agent_id)
            and entry.get("type") == "system"
            and entry.get("subtype") == "compact_boundary"
        )
    return entry.get("type") == "compacted"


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
