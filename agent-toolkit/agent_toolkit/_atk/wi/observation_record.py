from __future__ import annotations

import dataclasses
import datetime
import functools
import json
import re

import markdown_it

from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi.constants import OBSERVATION_RESUME_HEADING
from agent_toolkit._common.markdown_headings import normalize_newlines

END = "<!-- atk:observation-record:end -->"
RESULTS = "処理結果"
USER_COMMENT = "ユーザーコメント"
_MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": True, "linkify": False})
REFLECTION_FIELD = "観測先への反映"
REFLECTION_FORMAT = (
    '{"公開HEAD":"<公開済みHEADの完全OID>","反映確認時刻":"<時差付きISO 8601>",'
    '"結果":"<操作・結果の原本の所在と、観測したバージョンまたはコミット>"}'
)
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


@dataclasses.dataclass(frozen=True)
class Section:
    heading: str
    start: int
    body_start: int
    stop: int
    boundaries: tuple[int, ...]


def sections(text: str) -> list[Section]:
    return list(_sections(text))


@functools.lru_cache(maxsize=1024)
def _sections(text: str) -> tuple[Section, ...]:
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
    markers = [
        token.map[0] + offset
        for token in tokens
        if token.type == "html_block" and token.level == 0 and token.map is not None and token.content == END + "\n"
    ]
    total = len(source.split("\n"))
    return tuple(
        Section(name, start, body_start, stop, tuple(i for i in markers if body_start <= i < stop))
        for (start, body_start, name), stop in zip(heads, [row[0] for row in heads[1:]] + [total], strict=False)
    )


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


def reflection_problems(raw: str, now: float) -> list[str]:
    """`観測先への反映`の値の書式の誤りを返す。進捗点検と`atk wi edit --append`が共有する。  pyfltr: allow-comment

    `公開HEAD`が`実装commit`を含むかの判定はリポジトリを読むため、読む側だけが行う。
    """
    try:
        evidence = json.loads(raw)
    except ValueError:
        return ["JSONとして読めない"]
    if not isinstance(evidence, dict):
        return ["JSONのオブジェクトではない"]
    problems = []
    head = evidence.get("公開HEAD")
    if not isinstance(head, str) or not _OID.fullmatch(head):
        problems.append("`公開HEAD`が完全OID（40桁か64桁の小文字16進）ではない")
    stamp = evidence.get("反映確認時刻")
    try:
        parsed = datetime.datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        problems.append("`反映確認時刻`が時差付きのISO 8601ではない")
    elif parsed.timestamp() > now:
        problems.append("`反映確認時刻`が未来の時刻である")
    result = evidence.get("結果")
    if not isinstance(result, str) or not result.strip():
        problems.append("`結果`が空である")
    return problems


def appended_reflection_problems(message: str, now: float) -> list[str]:
    """追記する再開記録が持つ`観測先への反映`の書式の誤りを返す。欄のない再開記録は対象にしない。  pyfltr: allow-comment"""
    prefix = f"- {REFLECTION_FIELD}: "
    lines = normalize_newlines(message).split("\n")
    problems = []
    for section in records(message):
        values = [
            line.removeprefix(prefix).strip() for line in lines[section.body_start : section.stop] if line.startswith(prefix)
        ]
        if len(values) > 1:
            problems.append(f"`{REFLECTION_FIELD}`の行が{len(values)}行ある（1つの再開記録に1行だけ書く）")
        problems.extend(problem for value in values[:1] for problem in reflection_problems(value, now))
    return problems
