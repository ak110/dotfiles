"""画面のメディアクエリーの幅・高さの境界をレンジ構文に限る。

旧記法（`min-width`など）は並行するブランチから繰り返し入り、手作業の点検では防げなかったため、全ファイルを検査する。
pyfltr: allow-comment(判断の理由)
"""

import pathlib
import re

_STATIC = pathlib.Path(__file__).with_name("static")
_CONDITION = re.compile(r"(?:@media|@container)[^{]*|matchMedia\(\s*([\"'`])[^\"'`]*\1")
_LEGACY = re.compile(r"\b(?:min|max)-(?:width|height)\s*:")


def legacy_conditions(text: str) -> list[str]:
    return [found.group(0) for found in _CONDITION.finditer(text) if _LEGACY.search(found.group(0))]


def test_static_media_conditions_use_range_syntax() -> None:
    found = {
        path.name: legacy
        for path in sorted([*_STATIC.glob("*.css"), *_STATIC.glob("*.js")])
        if (legacy := legacy_conditions(path.read_text(encoding="utf-8")))
    }
    assert not found


def test_detects_legacy_media_condition_but_not_declarations() -> None:
    assert legacy_conditions("@media (max-width: 30rem) { a { max-width: 1px; } }") == ["@media (max-width: 30rem) "]
    assert legacy_conditions('matchMedia("(min-width: 48rem)")') == ['matchMedia("(min-width: 48rem)"']
    assert not legacy_conditions("@media (width <= 30rem) { a { max-width: 1px; min-height: 0; } }")
