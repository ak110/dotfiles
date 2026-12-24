import pathlib
import typing

from agent_toolkit._atk.wi import frontmatter

type ParsedFrontmatter = tuple[dict[str, typing.Any], str] | None


class EntryText(str):
    parsed: ParsedFrontmatter

    def __new__(cls, text: str) -> EntryText:
        return cls.from_parsed(text, frontmatter.parse_frontmatter(text))

    @classmethod
    def from_parsed(cls, text: str, parsed: ParsedFrontmatter) -> EntryText:
        instance = super().__new__(cls, text)
        instance.parsed = parsed
        return instance


def parse_frontmatter(text: str) -> ParsedFrontmatter:
    return text.parsed if isinstance(text, EntryText) else frontmatter.parse_frontmatter(text)


class EntryTexts:
    def __init__(self) -> None:
        self._texts: dict[pathlib.Path, EntryText] = {}

    def read(self, path: pathlib.Path) -> EntryText:
        text = path.read_text(encoding="utf-8")
        previous = self._texts.get(path)
        if previous is not None and previous == text:
            return previous
        current = EntryText(text)
        self._texts[path] = current
        return current
