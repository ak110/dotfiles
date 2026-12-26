import pathlib
import re

import pytest

_CONCEPTS = pathlib.Path(__file__).parent / "docs" / "development"
_RELATIVE_DATE = re.compile(r"[同翌前][日月年]|同じ[日月年]|昨日|今日|本日|当日")
_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,}).*?^[ \t]*\1[ \t]*$", re.MULTILINE | re.DOTALL)
_QUOTE_LINE = re.compile(r"^[ \t]*>.*$", re.MULTILINE)
_CODE = re.compile(r"`[^`\n]*`")
_QUOTED = re.compile(r"「[^「」]*」")


def _relative_dates(text: str) -> list[str]:
    for pattern in (_FENCE, _QUOTE_LINE, _CODE):
        text = pattern.sub(lambda match: "\n" * match[0].count("\n"), text)
    while (reduced := _QUOTED.sub(lambda match: "\n" * match[0].count("\n"), text)) != text:
        text = reduced
    return [
        f"{number}: {line.strip()}" for number, line in enumerate(text.splitlines(), start=1) if _RELATIVE_DATE.search(line)
    ]


def test_decision_records_use_absolute_dates() -> None:
    documents = sorted(_CONCEPTS.glob("concepts*.md"))
    assert documents
    found = [f"{path.name}:{line}" for path in documents for line in _relative_dates(path.read_text(encoding="utf-8"))]
    assert not found, "前に項目が入ると別の日を指すため、相対日付を、元の発話の日付（YYYY年M月D日）へ書き換える:\n" + "\n".join(
        found
    )


@pytest.mark.parametrize("word", ["同日", "同月26日", "同年", "前日", "翌日", "同じ日"])
def test_relative_date_in_prose_is_found(word: str) -> None:
    assert _relative_dates(f"- 決定の要旨（{word}のユーザーの発話「要望」）。") == [
        f"1: - 決定の要旨（{word}のユーザーの発話）。"
    ]


@pytest.mark.parametrize(
    "text",
    [
        "- 決定（2026年12月6日のユーザーの発話「同日の「前日」の話」）。",
        "> 翌日に直して",
        "```text\n同日の作業\n```",
        "  ```text\n  > 引用\n\n  同日の作業\n  ```",
        "`同日`という語を使わない。",
    ],
)
def test_quoted_words_are_kept(text: str) -> None:
    assert not _relative_dates(text)
