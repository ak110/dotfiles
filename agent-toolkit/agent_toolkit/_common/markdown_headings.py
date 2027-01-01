from collections.abc import Callable
from html.parser import HTMLParser
from typing import NamedTuple

import markdown_it
from markdown_it.rules_inline import backtick, escape, image, link
from markdown_it.rules_inline.state_inline import StateInline
from markdown_it.token import Token

from agent_toolkit._common.frontmatter import normalize_newlines
from agent_toolkit._common.quotation_heading import current_heading

_MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": False, "linkify": False})
_LITERAL_BLOCK_MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": True, "linkify": False, "inline_definitions": True})


def _preserve_inline_text(
    parse: Callable[[StateInline, bool], bool],
) -> Callable[[StateInline, bool], bool]:
    def rule(state: StateInline, silent: bool) -> bool:
        start = state.pos
        if not parse(state, silent):
            return False
        if not silent:
            if parse in (image, link):
                start = state.md.helpers.parseLinkLabel(state, start + (parse is image), parse is link) + 1
            if "<" in state.src[start : state.pos]:
                state.env["literal_spans"].append((start, state.pos))
        return True

    return rule


_INLINE_MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": True, "linkify": False})
_INLINE_MARKDOWN.inline.ruler.at("backticks", _preserve_inline_text(backtick))
_INLINE_MARKDOWN.inline.ruler.at("escape", _preserve_inline_text(escape))
_INLINE_MARKDOWN.inline.ruler.at("link", _preserve_inline_text(link))
_INLINE_MARKDOWN.inline.ruler.at("image", _preserve_inline_text(image))


class _VisibleHtmlLines(HTMLParser):
    _LITERALS = {"pre", "code", "script", "style"}

    def __init__(self, line_count: int, *, exclude_html_quotes: bool) -> None:
        super().__init__(convert_charrefs=False)
        self._excluded = self._LITERALS | {"blockquote", "q"} if exclude_html_quotes else self._LITERALS
        self.lines = [""] * line_count
        self._literals: list[str] = []

    def in_literal_at(self, line: int) -> bool:
        position, _ = self.getpos()
        return bool(self._literals) or position < line

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._excluded:
            self._literals.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._literals and tag == self._literals[-1]:
            self._literals.pop()

    def feed_markdown_prose(self, text: str) -> None:
        if "<" not in text or not any(marker in text for marker in ("`", "\\", "](")):
            self.feed(text)
            return
        spans: list[tuple[int, int]] = []
        _INLINE_MARKDOWN.parseInline(text, {"literal_spans": spans})
        cursor = 0
        for start, end in sorted(spans):
            self.feed(text[cursor:start])
            literal = text[start:end]
            self.feed(literal if self._literals else literal.replace("<", "&#60;"))
            cursor = end
        self.feed(text[cursor:])

    def handle_charref(self, name: str) -> None:
        if name == "60":
            self.handle_data("<")

    def handle_data(self, data: str) -> None:
        if not self._literals:
            start, _ = self.getpos()
            for index, part in enumerate(data.split("\n"), start - 1):
                if part and index < len(self.lines):
                    self.lines[index] += part


def _visible_html_prose(
    lines: list[str],
    literals: list[tuple[int, int]],
    prose: list[tuple[int, int]],
    *,
    exclude_html_quotes: bool,
) -> list[str]:
    reader = _VisibleHtmlLines(len(lines), exclude_html_quotes=exclude_html_quotes)
    cursor = 0
    regions = [(start, end, False) for start, end in literals] + [(start, end, True) for start, end in prose]
    for start, end, visible in sorted(regions, key=lambda region: (region[0], region[2], -region[1])):
        if end <= cursor:
            continue
        start = max(start, cursor)
        reader.feed("\n".join(lines[cursor:start]) + ("\n" if cursor < start else ""))
        if visible or reader.in_literal_at(start + 1):
            reader.feed_markdown_prose("\n".join(lines[start:end]) + "\n")
        else:
            reader.feed("\n" * (end - start))
        cursor = end
    reader.feed("\n".join(lines[cursor:]))
    reader.close()
    visible = reader.lines
    for token in _MARKDOWN.parse("\n".join(visible)):
        if token.type == "fence" and token.map is not None:
            start, end = token.map
            visible[start:end] = [""] * (end - start)
    return visible


def without_literal_blocks(text: str, *, exclude_html: bool = True, exclude_html_quotes: bool = False) -> str:
    normalized = normalize_newlines(text.removeprefix("\ufeff"))
    lines = normalized.split("\n")
    tokens = _LITERAL_BLOCK_MARKDOWN.parse(normalized)
    literals = [
        (token.map[0], token.map[1])
        for token in tokens
        if token.map is not None
        and (
            token.type in {"fence", "code_block", "blockquote_open"}
            or (not exclude_html and token.type == "definition")
            or (exclude_html and token.type == "html_block")
        )
    ]
    if not exclude_html:
        prose = [
            (token.map[0], token.map[1]) for token in tokens if token.map is not None and token.type in {"inline", "html_block"}
        ]
        return "\n".join(_visible_html_prose(lines, literals, prose, exclude_html_quotes=exclude_html_quotes))
    for start, end in literals:
        lines[start:end] = [""] * (end - start)
    return "\n".join(lines)


def parse_headings(text: str, level: int) -> list[tuple[Token, str]]:
    tokens = _MARKDOWN.parse(normalize_newlines(text.removeprefix("\ufeff")))
    headings: list[tuple[Token, str]] = []
    for index, token in enumerate(tokens[:-1]):
        if token.type != "heading_open" or token.tag != f"h{level}" or token.map is None:
            continue
        inline = tokens[index + 1]
        if inline.type == "inline":
            headings.append((token, current_heading(inline.content)))
    return headings


def top_level_atx_headings(text: str, level: int) -> list[tuple[Token, str]]:
    return [
        (token, content) for token, content in parse_headings(text, level) if token.level == 0 and token.markup == "#" * level
    ]


class AtxSection(NamedTuple):
    level: int
    name: str
    start: int
    content: int
    end: int


def atx_sections(text: str) -> list[AtxSection]:
    tokens = _MARKDOWN.parse(text)
    headings = [
        (int(token.tag[1:]), tokens[index + 1].content.strip(), *token.map)
        for index, token in enumerate(tokens)
        if token.type == "heading_open" and token.level == 0 and token.markup.startswith("#") and token.map is not None
    ]
    last = len(text.split("\n"))
    return [
        AtxSection(
            level,
            name,
            start,
            content,
            next((later[2] for later in headings[index + 1 :] if later[0] <= level), last),
        )
        for index, (level, name, start, content) in enumerate(headings)
    ]


def nest_headings(text: str, parent_level: int) -> str:
    lines = normalize_newlines(text).split("\n")
    headings = [
        (token, int(token.tag[1:]))
        for token in _MARKDOWN.parse("\n".join(lines))
        if token.type == "heading_open" and token.level == 0 and token.map is not None
    ]
    shift = parent_level + 1 - min((level for _, level in headings), default=parent_level + 1)
    if shift <= 0:
        return "\n".join(lines)
    for token, level in reversed(headings):
        assert token.map is not None
        start, end = token.map
        marker = "#" * min(level + shift, 6)
        if token.markup.startswith("#"):
            lines[start] = marker + lines[start].lstrip().removeprefix(token.markup)
        else:
            lines[start:end] = [f"{marker} {' '.join(line.strip() for line in lines[start : end - 1])}"]
    return "\n".join(lines)


def h2_section_bodies(text: str) -> list[tuple[str, list[str]]]:
    normalized = normalize_newlines(text)
    lines = normalized.split("\n")

    toplevel = top_level_atx_headings(normalized, 2)
    sections: list[tuple[str, list[str]]] = []
    for index, (token, content) in enumerate(toplevel):
        assert token.map is not None
        next_token = toplevel[index + 1][0] if index + 1 < len(toplevel) else None
        end = next_token.map[0] if next_token is not None and next_token.map is not None else len(lines)
        sections.append((content.strip(), lines[token.map[1] : end]))
    return sections


def h2_sections(text: str) -> list[tuple[str, bool]]:
    return [(name, any(line.strip() for line in body)) for name, body in h2_section_bodies(text)]


def last_h2_section_lines(text: str, name: str) -> list[str] | None:
    bodies = [body for heading, body in h2_section_bodies(text) if heading == name]
    return bodies[-1] if bodies else None


def last_h2_section_items(text: str, name: str) -> list[str]:
    lines = last_h2_section_lines(text, name) or []
    tokens = markdown_it.MarkdownIt().parse("\n".join(lines))
    items = [token for token in tokens if token.type == "list_item_open" and token.level == 1]
    if not items:
        items = [token for token in tokens if token.type == "paragraph_open" and token.level == 0]
    return ["\n".join(lines[token.map[0] : token.map[1]]).strip() for token in items if token.map is not None]
