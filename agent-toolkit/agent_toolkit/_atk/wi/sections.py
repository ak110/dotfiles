"""保存済みWIの本文からH1タイトルとH2の節を取り出す。

振り返りの候補抽出（WIの記入欄の是正、過去の同種記録）が、private-notesの全WIを短時間で読むために使う。
見出しはフェンス付きコードブロックの外にある行だけとし、逐語引用のフェンス内の`#`行で節を分けない。
"""

import collections.abc
import re
import sys
from typing import NotRequired, TypedDict

from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_REJECTED, WI_TYPE_UWI, normalized_wi_type
from agent_toolkit._atk.wi.formatters import body_summary, markdown_body_lines, uwi_body_summary, uwi_question_line
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
from agent_toolkit._common.quotation_heading import current_heading


def _lines(text: str) -> collections.abc.Iterator[tuple[str, bool]]:
    parsed = parse_frontmatter(text)
    return markdown_body_lines(parsed[1] if parsed is not None else text)


def h2_section_items(text: str) -> list[tuple[str, str]]:
    sections: list[tuple[str, str]] = []
    current: str | None = None
    lines: list[str] = []
    for line, outside in _lines(text):
        if outside and line.startswith("## "):
            if current is not None:
                sections.append((current, "\n".join(lines).strip("\n")))
            current, lines = current_heading(line[3:].strip()), []
        elif current is not None:
            lines.append(line)
    if current is not None:
        sections.append((current, "\n".join(lines).strip("\n")))
    return sections


def h2_sections(text: str) -> dict[str, str]:
    return dict(h2_section_items(text))


def title(text: str) -> str:
    parsed = parse_frontmatter(text)
    if parsed is not None and normalized_wi_type(parsed[0].get("type")) == WI_TYPE_UWI:
        return uwi_question_line(parsed[1]).removeprefix("# ").strip()
    for line, outside in markdown_body_lines(parsed[1] if parsed is not None else text):
        if outside and line.startswith("# "):
            return line[2:].strip()
    question = h2_sections(text).get("質問", "")
    return next((line.strip() for line in question.splitlines() if line.strip()), "")


class SummaryRecord(TypedDict):
    filename: str
    summary: str
    outcome: NotRequired[str]


def summary_record(filename: str, text: str, state: str, entry_type: str | None) -> SummaryRecord:
    summary = uwi_body_summary(text, sys.maxsize) if entry_type == WI_TYPE_UWI else body_summary(text, sys.maxsize)
    record: SummaryRecord = {"filename": filename, "summary": summary}
    if state in (WI_STATE_ADOPTED, WI_STATE_REJECTED):
        result = h2_sections(text).get("処理結果", "")
        note = ""
        for line, outside in markdown_body_lines(result):
            if outside and line.startswith("- 採否:"):
                note = ""
            elif outside and line.startswith("- メモ:"):
                note = line.removeprefix("- メモ:").strip()
        record["outcome"] = note[:120]
    return record


_COMMIT_LINE = re.compile(r"^- 対応commit: ([0-9a-f]{7,64})$", re.MULTILINE)


def adopted_commits(text: str) -> tuple[str, ...]:
    """採用の時に処理結果へ記録した実装commit（短縮OIDを含む）を返す。  pyfltr: allow-comment"""
    return tuple(dict.fromkeys(_COMMIT_LINE.findall(h2_sections(text).get("処理結果", ""))))
