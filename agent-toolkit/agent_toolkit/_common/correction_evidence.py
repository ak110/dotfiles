import json
import os
import pathlib
import re
from collections.abc import Iterator

from agent_toolkit._common import transcript
from agent_toolkit._common.claude_turn import latest_human_turn_context
from agent_toolkit._common.completion_exit import delivered_messages
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.session_conversation_rows import CORRECTION_CATEGORY, interpretation_categories
lazy from agent_toolkit._common.markdown_headings import without_literal_blocks

_TAIL_BYTES = 1024 * 1024
_SOURCE_LOOKUP_BYTES = 16 * _TAIL_BYTES
CLAUDE_ORIGIN = re.compile(r"(?<![\w-])claude:([0-9a-zA-Z_.-]+):([1-9][0-9]{0,8})(?![0-9])")


def latest_turn(path: str) -> tuple[str, list[dict], str | None] | None:
    try:
        offset = max(0, os.stat(path).st_size - _TAIL_BYTES)
        raw = transcript.read_transcript_bytes(path, offset=offset)
        if raw is None:
            return None
        if offset:
            raw = raw.partition(b"\n")[2]
        # pyfltr: allow-comment -- 不完全な末尾を含む時点では、直前の書き込みの結果を否定できない。
        if not raw.endswith(b"\n"):
            return None
        lines = split_lines(raw.decode("utf-8"))
        if any(not isinstance(json.loads(line), dict) for line in lines):
            return None
        return latest_human_turn_context(lines)
    except OSError, ValueError, RecursionError:
        return None


def unquoted_lines(text: str) -> Iterator[str]:
    fence: str | None = None
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("~~~", "```")):
            marker = stripped[0]
            fence = marker if fence is None else None if fence == marker else fence
        elif fence is None and not stripped.startswith(">"):
            yield line


def message_blocks(entries: list[dict]) -> Iterator[tuple[int, dict, dict]]:
    for index, entry in enumerate(entries):
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict):
                yield index, entry, block


def classified(entries: list[dict], *, explicit: bool = False) -> bool:
    responses = [(index, text) for _, index, text in delivered_messages(entries)]
    responses.extend(
        (index, block["text"])
        for index, entry, block in message_blocks(entries)
        if entry.get("type") == "assistant" and block.get("type") == "text" and isinstance(block.get("text"), str)
    )
    ordered = sorted(responses, key=lambda item: item[0]) if explicit else sorted(responses)
    for _, response in reversed(ordered):
        lines = (
            reversed(without_literal_blocks(response, exclude_html=False, exclude_html_quotes=True).splitlines())
            if explicit
            else unquoted_lines(response)
        )
        for line in lines:
            if categories := interpretation_categories(line):
                return CORRECTION_CATEGORY in categories
    return False


def source_lines_match(transcript_path: str, human_id: str, numbers: set[int]) -> bool | None:
    try:
        with pathlib.Path(transcript_path).open("rb") as stream:
            remaining = _SOURCE_LOOKUP_BYTES
            for number in range(1, max(numbers) + 1):
                line = stream.readline(remaining + 1)
                remaining -= len(line)
                if not line:
                    return False
                if remaining <= 0:
                    return None
                if number in numbers:
                    record = json.loads(line)
                    if not isinstance(record, dict) or record.get("uuid") != human_id:
                        return False
    except OSError, ValueError, RecursionError:
        return None
    return True
