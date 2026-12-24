"""WIの本文の`##`の節の位置を返す。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import functools
import re

import markdown_it

from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._common.markdown_headings import normalize_newlines

_MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": True, "linkify": False})


@dataclasses.dataclass(frozen=True)
class Section:
    heading: str
    start: int
    body_start: int
    stop: int


@functools.lru_cache(maxsize=1024)
def sections(text: str) -> tuple[Section, ...]:
    """一覧1回が同じ本文を何度も調べるため、解析を本文ごとに1回にする。  pyfltr: allow-comment"""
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
    stops = [start for start, _, _ in heads[1:]] + [len(source.split("\n"))]
    return tuple(Section(name, start, body_start, stop) for (start, body_start, name), stop in zip(heads, stops, strict=False))


def line_segments(text: str) -> list[str]:
    return re.findall(r"[^\r\n]*(?:\r\n?|\n)|[^\r\n]+$", text)
