from collections.abc import Iterable
from typing import NamedTuple


class Content(NamedTuple):
    location: str
    text: str


class Match(NamedTuple):
    location: str
    term: str


def find_matches(contents: Iterable[Content], terms: Iterable[str]) -> list[Match]:
    patterns = {term: term.casefold() for term in terms if term}
    matches: dict[Match, None] = {}
    for location, text in contents:
        folded = text.casefold()
        for term, pattern in patterns.items():
            if pattern in folded:
                matches[Match(location, term)] = None
    return list(matches)
