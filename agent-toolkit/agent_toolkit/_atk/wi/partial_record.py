from __future__ import annotations

import re

from agent_toolkit._atk.wi import section_ranges
from agent_toolkit._atk.wi.constants import PARTIAL_INTEGRATION_HEADING
from agent_toolkit._common.frontmatter import normalize_newlines

_HEAD = re.compile(r"- 統合commit: ([0-9a-f]{40}(?:[0-9a-f]{24})?)\s*")


def body(head: str) -> str:
    return f"## {PARTIAL_INTEGRATION_HEADING}\n\n- 統合commit: {head}\n"


def is_record(text: str) -> bool:
    return any(normalize_newlines(text).strip() == body(head).strip() for head in heads(text))


def without_records(text: str) -> str:
    lines = normalize_newlines(text).split("\n")
    for section in reversed(section_ranges.sections(text)):
        if section.heading == PARTIAL_INTEGRATION_HEADING:
            del lines[section.start : section.stop]
    return "\n".join(lines)


def heads(text: str) -> set[str]:
    if PARTIAL_INTEGRATION_HEADING not in text:
        return set()
    lines = normalize_newlines(text).split("\n")
    return {
        match[1]
        for section in section_ranges.sections(text)
        if section.heading == PARTIAL_INTEGRATION_HEADING
        for line in lines[section.body_start : section.stop]
        if (match := _HEAD.fullmatch(line))
    }
