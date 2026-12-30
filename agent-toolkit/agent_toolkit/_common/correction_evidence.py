import os
import pathlib
import re
from collections.abc import Iterator

from agent_toolkit._common.claude_turn import human_prompt_text
from agent_toolkit._common.completion_exit import delivered_messages
from agent_toolkit._common.record_rows import decode_row, is_sidechain, original_id, recorded_before
from agent_toolkit._common.session_conversation_rows import (
    CORRECTION_CATEGORY,
    interpretation_categories,
    item_interpretation_categories,
)
lazy from agent_toolkit._common.markdown_headings import without_literal_blocks

_TAIL_BYTES = 1024 * 1024
_SOURCE_LOOKUP_BYTES = 16 * _TAIL_BYTES
CLAUDE_ORIGIN = re.compile(r"(?<![\w-])claude:([0-9a-zA-Z_.-]+):([1-9][0-9]{0,8})(?![0-9])", re.ASCII)
_UNDERSTANDING_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s+)?(?:\*\*)?発話の理解(?:[（(][^）)\n]{1,40}[）)])?(?:です[。.]?)?[：:]?(?:\*\*)?(?:[（(][^）)\n]{1,40}[）)])?[：:]?\s*$"
)
_SECTION_BOUNDARY = re.compile(r"^\s*(?:#{1,6}\s+\S|\*\*[^*\n]+\*\*[：:]?\s*$|-{3,}\s*$)")


def _reverse_lines(path: str) -> Iterator[bytes]:
    with pathlib.Path(path).open("rb") as stream:
        end = stream.seek(0, os.SEEK_END)
        size = _TAIL_BYTES
        partial = b""
        first = True
        while end:
            start = max(0, end - size)
            stream.seek(start)
            chunk = stream.read(end - start)
            if len(chunk) != end - start or (first and not chunk.endswith(b"\n")):
                raise ValueError("セッション記録が途中で途切れています")
            lines = (chunk + partial).split(b"\n")
            if first:
                lines.pop()
                first = False
            partial = lines[0]
            yield from reversed(lines[1:])
            end = start
            size *= 2
        if partial:
            yield partial


def latest_turn(path: str) -> tuple[str, list[dict], str | None] | None:
    entries: list[dict] = []
    try:
        for line in _reverse_lines(path):
            entry = decode_row(line)
            if entry is None or is_sidechain(entry) or recorded_before(path, entry):
                continue
            if (prompt := human_prompt_text(entry)) is not None:
                value = entry.get("uuid")
                entries.reverse()
                return prompt, entries, value if isinstance(value, str) and value else None
            entries.append(entry)
    except OSError, ValueError, RecursionError:
        return None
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


def _categories_in_response(response: str, *, explicit: bool) -> tuple[str, ...]:
    if explicit:
        raw_lines = without_literal_blocks(response, exclude_html=False, exclude_html_quotes=True).splitlines()
        lines = [line for line in raw_lines if not line.lstrip().startswith(">")]
    else:
        lines = list(unquoted_lines(response))
    heading_indices = [idx for idx, line in enumerate(lines) if _UNDERSTANDING_HEADING.fullmatch(line)]
    if heading_indices:
        start = heading_indices[-1] + 1
        found: list[str] = []
        for line in lines[start:]:
            if _SECTION_BOUNDARY.match(line):
                break
            if categories := interpretation_categories(line) or item_interpretation_categories(line):
                found.extend(categories)
        if found:
            return tuple(found)
    scan = reversed(lines) if explicit else lines
    for line in scan:
        if categories := interpretation_categories(line):
            return categories
    return ()


def understanding_categories(text: str) -> tuple[str, ...] | None:
    if not any(_UNDERSTANDING_HEADING.fullmatch(line) for line in unquoted_lines(text)):
        return None
    return _categories_in_response(text, explicit=False)


def classified(entries: list[dict], *, explicit: bool = False) -> bool:
    responses = [(index, text) for _, index, text in delivered_messages(entries)]
    responses.extend(
        (index, block["text"])
        for index, entry, block in message_blocks(entries)
        if entry.get("type") == "assistant" and block.get("type") == "text" and isinstance(block.get("text"), str)
    )
    ordered = sorted(responses, key=lambda item: item[0]) if explicit else sorted(responses)
    for _, response in reversed(ordered):
        if categories := _categories_in_response(response, explicit=explicit):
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
                    record = decode_row(line)
                    if record is None or human_id not in (record.get("uuid"), original_id(record)):
                        return False
    except OSError, ValueError, RecursionError:
        return None
    return True
