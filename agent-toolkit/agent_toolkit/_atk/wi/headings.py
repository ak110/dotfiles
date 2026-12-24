from markdown_it.token import Token

from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._common import markdown_headings
from agent_toolkit._common.markdown_headings import last_h2_section_items, last_h2_section_lines, parse_headings


def parse_h2_headings(text: str) -> list[tuple[Token, str]]:
    return parse_headings(frontmatter.normalize_newlines(text), 2)


def contains_h2(text: str) -> bool:
    return bool(parse_h2_headings(text))


def h2_sections(text: str) -> list[tuple[str, bool]]:
    return markdown_headings.h2_sections(text)


__all__ = ["contains_h2", "h2_sections", "last_h2_section_items", "last_h2_section_lines", "parse_h2_headings"]
