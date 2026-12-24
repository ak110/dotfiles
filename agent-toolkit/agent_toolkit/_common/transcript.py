import json
import os
import pathlib
import typing

from agent_toolkit._common import message_format
from agent_toolkit._common.agy_records import normalize_entries
from agent_toolkit._common.compaction_copies import RowHistory
from agent_toolkit._common.json_lines import split_joined_line, split_lines

SEND_TO_USER_TOOL_SUFFIX = "__send_to_user"


def queued_prompt_text(prompt: object) -> str | None:
    if isinstance(prompt, str):
        return prompt
    if not isinstance(prompt, list):
        return None
    return (
        "".join(
            block["text"]
            for block in prompt
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        )
        or None
    )


def queued_delegation_delivery(attachment: dict[str, typing.Any]) -> str | None:
    if (
        attachment.get("type") != "queued_command"
        or attachment.get("origin") is not None
        or attachment.get("commandMode") == "task-notification"
    ):
        return None
    prompt = queued_prompt_text(attachment.get("prompt"))
    return prompt if prompt is not None and message_format.delegation_delivery_body(prompt) is not None else None


def queued_message(attachment: object) -> tuple[str, bool] | None:
    """作業中に届いた、人の発話か委譲元の追送の本文と、委譲元の追送かを返す。 pyfltr: allow-comment(判断の理由)"""
    if not isinstance(attachment, dict):
        return None
    origin = attachment.get("origin")
    if (
        attachment.get("type") == "queued_command"
        and isinstance(origin, dict)
        and origin.get("kind") == "human"
        and attachment.get("commandMode") != "task-notification"
        and (prompt := queued_prompt_text(attachment.get("prompt"))) is not None
    ):
        return prompt, False
    delivery = queued_delegation_delivery(attachment)
    return None if delivery is None else (delivery, True)


def read_transcript_bytes(transcript_path: str, *, offset: int = 0) -> bytes | None:
    try:
        with pathlib.Path(transcript_path).open("rb") as stream:
            if offset:
                stream.seek(0, os.SEEK_END)
                if stream.tell() < offset:
                    return None
                stream.seek(offset)
            return stream.read()
    except OSError:
        return None


def _signature_metadata(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns


def read_transcript_tail_signature(path: str, *, max_bytes: int) -> tuple[tuple[int, int, int, int, int], bytes] | None:
    expected = _signature_metadata(os.stat(path))
    try:
        with pathlib.Path(path).open("rb") as stream:
            metadata = os.fstat(stream.fileno())
            before = _signature_metadata(metadata)
            if expected != before:
                return None
            size = min(metadata.st_size, max_bytes)
            stream.seek(metadata.st_size - size)
            tail = stream.read(size)
            if len(tail) == size and before == _signature_metadata(os.fstat(stream.fileno())) == _signature_metadata(
                os.stat(path)
            ):
                return before, tail
    except OSError, ValueError:
        return None
    return None


class TranscriptSnapshot(typing.NamedTuple):
    lines: list[str]
    entries_by_line: dict[int, dict]


def read_transcript_snapshot(transcript_path: str) -> TranscriptSnapshot | None:
    data = read_transcript_bytes(transcript_path)
    if data is None:
        return None
    lines: list[str] = []
    entries: list[dict] = []
    positions: list[int] = []
    history = RowHistory()
    for position, raw in enumerate(split_lines(data)):
        try:
            line = raw.decode("utf-8")
            entry = json.loads(line)
        except ValueError:
            joined = split_joined_line(raw)
            if joined is None:
                try:
                    lines.append(raw.decode("utf-8"))
                except UnicodeDecodeError:
                    lines.append("")
                continue
            start, entry = joined
            line = raw[start:].decode("utf-8")
        lines.append(line)
        if isinstance(entry, dict) and not history.repeats(entry):
            positions.append(position)
            entries.append(entry)
    normalized_entries = normalize_entries(entries, hook_view=True)
    for position, entry, normalized in zip(positions, entries, normalized_entries, strict=True):
        if normalized is not entry:
            lines[position] = json.dumps(normalized, ensure_ascii=False)
    return TranscriptSnapshot(lines, dict(zip(positions, normalized_entries, strict=True)))


def read_transcript_lines(transcript_path: str) -> list[str] | None:
    snapshot = read_transcript_snapshot(transcript_path)
    return None if snapshot is None else snapshot.lines


def read_transcript_entries(transcript_path: str) -> list[dict]:
    snapshot = read_transcript_snapshot(transcript_path)
    return [] if snapshot is None else list(snapshot.entries_by_line.values())


def visible_text_blocks(content: typing.Any) -> list[str]:
    """Assistant messageの`content`から、ユーザーへ届いた本文を出現順に返す。
    `text`ブロックに加えて、`send_to_user`の呼び出しの`message`を、その呼び出しの位置の本文として扱う。
    ツール呼び出しより前の地の文はAPIが要約へ置き換えることがあり、原文どおり届ける内容はこのツールの入力で運
    ぶためである。 pyfltr: allow-comment(外部制約)
    """
    if not isinstance(content, list):
        return []
    texts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif block.get("type") == "tool_use" and str(block.get("name", "")).endswith(SEND_TO_USER_TOOL_SUFFIX):
            tool_input = block.get("input")
            message = tool_input.get("message") if isinstance(tool_input, dict) else None
            if isinstance(message, str):
                texts.append(message)
    return texts
