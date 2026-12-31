from __future__ import annotations

import dataclasses
import re

from agent_toolkit._atk.wi import filters, uwi_thread
from agent_toolkit._atk.wi.constants import DETAILED_KEY, WI_TYPE_AWI, WI_TYPE_UWI
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._atk.wi.user_comment import COMMENT_HEADING
from agent_toolkit._common import display_time, markdown_headings
from agent_toolkit._common.frontmatter import normalize_newlines

POST = "ユーザーの投稿"
COMMENT = "ユーザーコメント"
QUOTATION = "ユーザー発言の逐語引用"
UNCONFIRMED = "起票時の本文（書き手は未確認）"

_ANSWER_HEADING = "回答"
_QUESTION_HEADING = "質問"
_QUOTATION_HEADING = re.compile(r"ユーザー(?:発言|発話|指摘)の逐語引用(?:[（(].*[）)])?$")
_ADDED_AFTER_SUBMISSION = re.compile(
    r"処理結果$|追記[:：（(]|.*追記[）)]$|経緯[:：]|保留(?:記録.*)?$|再開情報|検証結果|追加調査|実測による"
    r"|列から戻した変更|実装と検証の結果|実装・検証・レビューの結果"
)
"""ツールと担当が起票の後に足す節。どれも末尾へ足すため、最初の1つから後ろを除く。
保存済みの`source`のないAWI 1,252件の見出しから拾った（2027年1月1日）。 pyfltr: allow-comment(判断の理由)
"""
_COMMENT_LINE = re.compile(r"^\s*<!--.*-->\s*$")


@dataclasses.dataclass(frozen=True)
class Utterance:
    kind: str
    text: str
    question: str | None = None
    at: str | None = None
    post_id: str | None = None

    def render(self, filename: str, state: str) -> str:
        heading = f"--- {filename} [{state}] {self.kind}"
        if self.at is not None:
            heading += f" {display_time.format_display_iso(self.at, seconds=True)}"
        if self.post_id is not None:
            heading += f"（ID: {self.post_id}）"
        question = [f"問い: {self.question}"] if self.question else []
        return "\n".join([heading, *question, self.text, ""])


def extract(text: str, entry_type: str | None) -> list[Utterance]:
    parsed = parse_frontmatter(text)
    metadata, body = parsed if parsed is not None else ({}, text)
    body = normalize_newlines(body)
    if (thread := uwi_thread.parse_or_none(body)) is not None:
        found = _from_thread(thread)
    else:
        found, rest = _from_sections(body, answers=entry_type == WI_TYPE_UWI)
        unwritten = filters.normalized_source(metadata.get("source")) is None and not metadata.get(DETAILED_KEY)
        if entry_type == WI_TYPE_AWI and unwritten:
            found.append(Utterance(UNCONFIRMED, _as_submitted(rest)))
    return [utterance for utterance in found if utterance.text]


def _from_thread(thread: uwi_thread.Thread) -> list[Utterance]:
    found: list[Utterance] = []
    question = thread.title
    for post in thread.posts:
        if post.author != uwi_thread.AUTHOR_USER:
            found += _from_sections(post.body)[0]
            question = post.question or question
        elif post.kind == uwi_thread.KIND_QUESTION:
            own = "\n\n".join(part for part in (post.question, post.body.strip()) if part)
            found.append(Utterance(POST, own, at=post.at, post_id=post.id))
            question = post.question or question
        else:
            found.append(Utterance(POST, post.body.strip(), question=question, at=post.at, post_id=post.id))
    return found + _from_sections(thread.tail)[0]


def _from_sections(body: str, *, answers: bool = False) -> tuple[list[Utterance], str]:
    if not answers and "逐語引用" not in body and COMMENT_HEADING not in body:
        return [], body
    lines = body.split("\n")
    found: list[Utterance] = []
    rest: list[str] = []
    cursor = 0
    for level, name, start, content, end in markdown_headings.atx_sections(body):
        if start < cursor:
            continue
        question = None
        if level == 2 and name == COMMENT_HEADING:
            kind = COMMENT
        elif level >= 2 and _QUOTATION_HEADING.search(name):
            kind = QUOTATION
        elif answers and level == 2 and name == _ANSWER_HEADING:
            kind, question = POST, _legacy_question(lines[:start])
        else:
            continue
        written = [line for line in lines[content:end] if not (kind == POST and _COMMENT_LINE.match(line))]
        found.append(Utterance(kind, "\n".join(written).strip(), question=question))
        rest += lines[cursor:start]
        cursor = end
    return found, "\n".join([*rest, *lines[cursor:]])


def _legacy_question(lines: list[str]) -> str | None:
    texts = (line.strip().lstrip("#").strip() for line in lines if not _COMMENT_LINE.match(line))
    return next((text for text in texts if text not in {"", _QUESTION_HEADING}), None)


def _as_submitted(body: str) -> str:
    end = next(
        (
            start
            for level, name, start, _content, _end in markdown_headings.atx_sections(body)
            if level == 2 and _ADDED_AFTER_SUBMISSION.match(name)
        ),
        None,
    )
    return "\n".join(body.split("\n")[:end]).strip()
