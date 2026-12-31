"""不具合を持ち込んだAWIと見つかり方。原因を調べた担当が本文の行に書き、不備の率はこの行から数える。
後から別の担当が読み直して判定すると、未判定がたまって率を読めなくなる。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import NamedTuple

from agent_toolkit._atk import outcome
from agent_toolkit._atk.wi import frontmatter, prevention
from agent_toolkit._common import markdown_headings
from agent_toolkit._plan.structure import REQUEST_H2_CAUSE

INTRODUCED_BY = "持ち込んだAWI"
FOUND_BY = "見つかり方"
UNKNOWN = "不明"
NOT_DEFECT = "採用した変更の不備ではない"
USER = "ユーザーの指摘"
IN_USE = "使用中に発生"
INSPECTION = "点検"
FOUND_CHOICES = (USER, IN_USE, INSPECTION)
GUIDE = "agent-toolkit:draft-wi/SKILL.md「通常AWIの本文」"

_LINE = re.compile(rf"^[ \t*+`-]*({INTRODUCED_BY}|{FOUND_BY})[*`]*[:：](.*)$", re.MULTILINE)
_CAUSE = re.compile(rf"^ {{0,3}}#{{1,6}}[ \t]+{REQUEST_H2_CAUSE}(?:[ \t]+#+)?[ \t]*$", re.MULTILINE)
_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$", re.MULTILINE)
_NAME = re.compile(r"(?<!\d)(\d{8}-\d{6}-\d{3})(?!\d)")


class Origin(NamedTuple):
    names: frozenset[str]
    not_defect: bool
    unknown: bool
    found: frozenset[str]

    @property
    def written(self) -> bool:
        return bool(self.names or self.not_defect or self.unknown)


def read(body: str) -> Origin:
    """問題ごとに行があるので全部を合わせる。`不明`は、ほかの行で分かっていれば数えない。
    `不明`などの結論に理由として添えたAWI名は、持ち込んだAWIではない。 pyfltr: allow-comment(判断の理由)
    """
    values: dict[str, list[str]] = {INTRODUCED_BY: [], FOUND_BY: []}
    for key, value in _LINE.findall(body):
        values[key].append(value.strip(" \t*`。"))
    introduced = values[INTRODUCED_BY]
    named = [value for value in introduced if not value.startswith((UNKNOWN, NOT_DEFECT))]
    names = frozenset(f"{name}.md" for value in named for name in _NAME.findall(value))
    not_defect = not names and any(value.startswith(NOT_DEFECT) for value in introduced)
    unknown = not names and not not_defect and any(value.startswith(UNKNOWN) for value in introduced)
    found = frozenset(choice for value in values[FOUND_BY] for choice in FOUND_CHOICES if value.startswith(choice))
    return Origin(names, not_defect, unknown, found)


def expected(data: Mapping[str, object], body: str) -> bool:
    """実装の担当が登録した不具合も、渡した後は束ねた代表と同じ形になるため、記入があれば除かない。 pyfltr: allow-comment(判断の理由)"""
    if data.get("kind") != "bug" or data.get("source") == "revert" or frontmatter.is_observation(data):
        return False
    return read(body).written or not frontmatter.is_bundle(data)


def gap(data: Mapping[str, object], body: str) -> str | None:
    if not expected(data, body):
        return None
    origin = read(body)
    lacking = [
        key for key, written in ((INTRODUCED_BY, origin.written), (FOUND_BY, origin.found or origin.not_defect)) if not written
    ]
    return f"不具合のAWIに記入がない: {'・'.join(lacking)}" if lacking else None


def _draft_gaps(data: Mapping[str, object], body: str) -> list[tuple[str | None, str]]:
    if _CAUSE.search(body):
        if data.get("kind") == "feature":
            data = {**data, "kind": "bug"}
    elif not prevention.has_prevention(body):
        return []
    if not expected(data, body):
        return []

    # 原因分析の下では問題ごとに見出しと一組の行を書く。由来だけを補う追記は直前の分析に含める。
    # pyfltr: allow-comment(判断の理由)
    sections = re.split(r"(?=^ {0,3}#{1,6}[ \t]+)", body, flags=re.MULTILINE)
    problems: list[str] = []
    cause_level = 0
    introduction = False
    for section in sections:
        heading = re.match(r"^ {0,3}(#{1,6})[ \t]+", section)
        level = len(heading[1]) if heading else 0
        if level <= cause_level:
            cause_level = 0
        cause = _CAUSE.match(section)
        if cause:
            cause_level = level
        analysis = prevention.has_prevention(section) or (
            cause_level and re.search(r"^[ \t*+`-]*(?:期待|原因)[*`]*[:：]", section, re.MULTILINE)
        )
        if cause or analysis:
            if introduction and cause_level and not cause:
                problems.pop()
            problems.append(section)
            introduction = bool(cause and not analysis and not _LINE.search(section))
        elif problems:
            problems[-1] += section
    gaps: list[tuple[str | None, str]] = []
    for problem in problems:
        origin = read(problem)
        lacking = [key for key, written in ((INTRODUCED_BY, origin.written), (FOUND_BY, origin.found)) if not written]
        if lacking:
            heading = _HEADING.match(problem)
            gaps.append((heading[1] if heading else None, "・".join(lacking)))
    return gaps


def warn(name: str, data: Mapping[str, object], body: str, *, settling: bool = False, draft: str | None = None) -> None:
    """原因を確かめる前の原稿には求めない。 pyfltr: allow-comment(判断の理由)"""
    if not settling:
        if draft is not None:
            draft = markdown_headings.without_literal_blocks(draft)
        if draft and (_CAUSE.search(draft) or prevention.has_prevention(draft)):
            body = draft
        else:
            body = markdown_headings.without_literal_blocks(body)
    if settling and expected(data, body) and read(body).unknown:
        outcome.report_warning(
            f"{name}: `{INTRODUCED_BY}`が`{UNKNOWN}`のまま",
            next_action=f"実装で原因が分かっていれば、AWI名か`{NOT_DEFECT}`に直す。調べても分からなければ、このままでよい（{GUIDE}）",
        )
    gaps = [] if settling else _draft_gaps(data, body)
    headed = any(heading is not None for heading, _keys in gaps)
    if settling:
        lacking = gap(data, body)
    else:
        shown = [keys if heading is None else f"{keys}（見出し「{heading}」）" for heading, keys in gaps]
        lacking = f"不具合のAWIに記入がない: {'、'.join(shown)}" if shown else None
    if lacking is not None:
        place = "問題の見出しごとに1組ずつ、その見出しの下" if headed else "本文"
        outcome.report_warning(
            f"{name}: {lacking}",
            next_action=(
                f"原因を調べて分かったことを、{place}の`{INTRODUCED_BY}: <AWI名か`{UNKNOWN}`か`{NOT_DEFECT}`>`と"
                f"`{FOUND_BY}: <{'か'.join(FOUND_CHOICES)}>`の行に書く。週ごとの不備の率をこの行から数える（{GUIDE}）"
            ),
        )
