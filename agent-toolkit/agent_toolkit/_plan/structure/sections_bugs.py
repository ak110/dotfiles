"""原因分析の記録（AWIの`## 原因分析`）の行頭語の解析と、`再発:`の行の検査。  pyfltr: allow-comment

記録の形は`agent-basics:bugfix`の`SKILL.md`「記録」が定める。
バグ単位ごとに`期待:`・`原因:`・`構造:`・`対策:`・`回帰防止:`・`類似見直し:`・`再発防止:`・`確認:`の行を置き、条件が成立したときだけ`再発:`の行を加える。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple

from agent_toolkit._common.prevention_kinds import (
    RECURRENCE_GUIDANCE,
    mentions_recurrence,
    recurrence_kind,
    recurrence_reason,
)
from agent_toolkit._plan.structure.constants import (
    CAUSE_RECORD_OPTIONAL_LABELS,
    CAUSE_RECORD_REQUIRED_LABELS,
    REQUEST_H2_QUOTATION,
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


def _recurrence_line_errors(lines: list[CauseRecordLine]) -> list[str]:
    recurrences = [line for line in lines if line.label == "再発" and line.text]
    errors = []
    for line in recurrences:
        if recurrence_kind(line.text) is None:
            errors.append(f"`再発:`の行が区分の語で始まらない（{RECURRENCE_GUIDANCE}）")
        elif not recurrence_reason(line.text):
            errors.append(f"`再発:`の行が区分の語だけで根拠が無い（{RECURRENCE_GUIDANCE}）")
    return errors


def findings_recurrence_errors(findings_content: str) -> list[str]:
    """`## 調査結果と判断根拠`に置いた`再発:`の行へ、原因分析の節と同じ判定を当てた違反を返す。

    原因が未確定の原稿はこの節にも`再発:`の行を置ける。
    区分の語と、その根拠を同じく求める。 pyfltr: allow-comment
    """
    return [f"`## 調査結果と判断根拠`: {error}" for error in _recurrence_line_errors(cause_record_lines(findings_content))]


def recurrence_quote_errors(cause_content: str, quote_content: str) -> list[str]:
    """ユーザーの原文が反復に触れるのに、原因分析に`再発:`の行がないときの違反を返す。 pyfltr: allow-comment"""
    if not mentions_recurrence(quote_content):
        return []
    if any(line.label == "再発" and line.text for line in cause_record_lines(cause_content)):
        return []
    return [
        f"`## {REQUEST_H2_QUOTATION}`が過去の指摘の反復の候補に当たるのに`再発:`の行が無い"
        f"（候補は語による検出で、反復とは限らない。同じ問題の再発かを確かめて書く。{RECURRENCE_GUIDANCE}）"
    ]
