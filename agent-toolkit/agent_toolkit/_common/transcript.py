import os
import pathlib
import typing

from agent_toolkit._common import message_format, record_operations, record_rows
from agent_toolkit._common.agy_records import normalize_entries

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


_SCHEDULING_TOOLS = frozenset({"CronCreate", "ScheduleWakeup"})


def scheduled_prompt(transcript_path: str, prompt: str) -> bool:
    """`prompt`が、この会話で予約した文か。

    予約の実行の記録（`scheduled_task_fire`）は、`UserPromptSubmit`のフックが動く時点ではまだ書かれていない
    （2.1.358で確認）。このため、先に記録される予約の呼び出しと比べる。 pyfltr: allow-comment(外部制約)
    """
    data = read_transcript_bytes(transcript_path) if prompt.strip() else None
    if data is None or not any(name.encode() in data for name in _SCHEDULING_TOOLS):
        return False
    return any(
        call.name in _SCHEDULING_TOOLS
        and isinstance(call.input, dict)
        and isinstance(planned := call.input.get("prompt"), str)
        and planned.strip() == prompt.strip()
        for line in data.split(b"\n")
        if any(name.encode() in line for name in _SCHEDULING_TOOLS) and (entry := record_rows.decode_row(line)) is not None
        for call in record_operations.tool_calls(entry)
    )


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
    entries: list[dict]
    broken: int


def read_transcript_snapshot(transcript_path: str) -> TranscriptSnapshot | None:
    data = read_transcript_bytes(transcript_path)
    if data is None:
        return None
    skipped: list[record_rows.Skipped] = []
    entries = [row.entry for row in record_rows.rows(data, history=record_rows.RowHistory(), skipped=skipped)]
    return TranscriptSnapshot(normalize_entries(entries, hook_view=True), record_rows.lost(skipped))


def read_transcript_entries(transcript_path: str) -> list[dict]:
    snapshot = read_transcript_snapshot(transcript_path)
    return [] if snapshot is None else snapshot.entries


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
