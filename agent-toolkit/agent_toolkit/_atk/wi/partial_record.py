"""処理を続けるWIの途中成果を統合した記録の書式と読み取り。

`atk lane integrate`の最終化がWIの本文へ書き、統合前の検査と公開前の照合が読む。  pyfltr: allow-comment
"""

from __future__ import annotations

import re

from agent_toolkit._atk.wi import observation_record
from agent_toolkit._atk.wi.constants import PARTIAL_INTEGRATION_HEADING
from agent_toolkit._common.markdown_headings import normalize_newlines

_HEAD = re.compile(r"- 統合commit: ([0-9a-f]{40}(?:[0-9a-f]{24})?)\s*")


def body(head: str) -> str:
    return f"## {PARTIAL_INTEGRATION_HEADING}\n\n- 統合commit: {head}\n"


def heads(text: str) -> set[str]:
    """全ての記録が示す統合commitを返す。  pyfltr: allow-comment"""
    if PARTIAL_INTEGRATION_HEADING not in text:
        return set()
    lines = normalize_newlines(text).split("\n")
    return {
        match[1]
        for section in observation_record.sections(text)
        if section.heading == PARTIAL_INTEGRATION_HEADING
        for line in lines[section.body_start : section.stop]
        if (match := _HEAD.fullmatch(line))
    }


def count(text: str) -> int:
    if PARTIAL_INTEGRATION_HEADING not in text:
        return 0
    return sum(section.heading == PARTIAL_INTEGRATION_HEADING for section in observation_record.sections(text))


def follows_observation(text: str) -> bool:
    """最後の途中成果の記録が、再開記録より後に書かれたかを返す。  pyfltr: allow-comment"""
    value = observation_record.read(text)
    return count(text) > (value.partials if value is not None else 0)
