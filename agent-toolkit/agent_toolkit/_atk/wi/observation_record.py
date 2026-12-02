from __future__ import annotations

import dataclasses
import re

import markdown_it

from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi.constants import OBSERVATION_RESUME_HEADING
from agent_toolkit._common.markdown_headings import normalize_newlines

END = "<!-- atk:observation-record:end -->"
RESULTS = "処理結果"
USER_COMMENT = "ユーザーコメント"
_MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": True, "linkify": False})


@dataclasses.dataclass(frozen=True)
class Section:
    heading: str
    start: int
    body_start: int
    stop: int
    boundaries: tuple[int, ...]


def sections(text: str) -> list[Section]:
    source = normalize_newlines(text)
    parsed = frontmatter.parse_frontmatter(source)
    body = parsed[1] if parsed else source.removeprefix("\ufeff")
    offset = source[: len(source) - len(body)].count("\n")
    tokens = _MARKDOWN.parse(body)
    heads = [
        (token.map[0] + offset, token.map[1] + offset, tokens[index + 1].content.strip())
        for index, token in enumerate(tokens[:-1])
        if token.type == "heading_open" and token.level == 0 and token.markup == "##" and token.map is not None
    ]
    markers = [
        token.map[0] + offset
        for token in tokens
        if token.type == "html_block" and token.level == 0 and token.map is not None and token.content == END + "\n"
    ]
    total = len(source.split("\n"))
    return [
        Section(name, start, body_start, stop, tuple(i for i in markers if body_start <= i < stop))
        for (start, body_start, name), stop in zip(heads, [row[0] for row in heads[1:]] + [total], strict=False)
    ]


def records(text: str) -> list[Section]:
    if OBSERVATION_RESUME_HEADING not in text:
        return []
    return [section for section in sections(text) if section.heading == OBSERVATION_RESUME_HEADING]


def latest_lines(text: str) -> list[str] | None:
    result = records(text)
    if not result:
        return None
    section = result[-1]
    if len(section.boundaries) > 1:
        return []
    stop = section.boundaries[0] if section.boundaries else section.stop
    return normalize_newlines(text).split("\n")[section.body_start : stop]


def line_segments(text: str) -> list[str]:
    return re.findall(r"[^\r\n]*(?:\r\n?|\n)|[^\r\n]+$", text)


def for_display(text: str) -> str:
    all_records = records(text)
    if not all_records or len(all_records[-1].boundaries) != 1:
        return text
    lines = line_segments(text)
    del lines[all_records[-1].boundaries[0]]
    return "".join(lines)
