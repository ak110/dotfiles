"""原因分析の記録（AWIの`## 原因分析`）の行頭語の解析。  pyfltr: allow-comment

記録の形は`agent-basics:bugfix`の`SKILL.md`「記録」が定める。
バグ単位ごとに`期待:`・`原因:`・`構造:`・`対策:`・`回帰防止:`・`再発防止:`・`確認:`の行を置く。
`類似見直し:`の行は任意で、`再発:`の行は条件が成立したときだけ加える。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple

from agent_toolkit._plan.structure.constants import (
    CAUSE_RECORD_OPTIONAL_LABELS,
    CAUSE_RECORD_REQUIRED_LABELS,
)
from agent_toolkit._plan.structure.markdown import iter_markdown_body_lines

_CAUSE_RECORD_LABELS: dict[str, str] = {**CAUSE_RECORD_REQUIRED_LABELS, **CAUSE_RECORD_OPTIONAL_LABELS}


_SAVED_LABEL_ALIASES = {"処置": "対策", "広がり": "類似見直し"}
_MATCHED_LABELS = {*_CAUSE_RECORD_LABELS, *_SAVED_LABEL_ALIASES}

_CAUSE_RECORD_LINE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:\*\*)?(?P<label>"
    + "|".join(re.escape(label) for label in sorted(_MATCHED_LABELS, key=len, reverse=True))
    + r")(?:\*\*)?\s*[:：](?:\*\*)?(?P<text>.*)$"
)

_EMPTY_TEXT_CHARS = " \t\u3000*_`~"


class CauseRecordLine(NamedTuple):
    lineno: int
    label: str
    text: str


def cause_record_lines(content: str) -> list[CauseRecordLine]:
    return _match_record_lines(iter_markdown_body_lines(content))


def _match_record_lines(lines: Iterable[tuple[int, str]]) -> list[CauseRecordLine]:
    return [
        CauseRecordLine(lineno, match["label"], match["text"].strip(_EMPTY_TEXT_CHARS))
        for lineno, line in lines
        if (match := _CAUSE_RECORD_LINE.match(line)) is not None
    ]
