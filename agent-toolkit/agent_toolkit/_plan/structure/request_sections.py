"""要求を書く節（通常AWIの本文と、計画ファイルの要求を書く部分）の見出しの検査。

節の構成は`agent-toolkit:draft-wi/SKILL.md`「通常AWIの本文」が定める。
`atk wi add`・`atk wi edit`と計画の構造の検査が、同じ定義と同じ関数で判定する。
"""

from __future__ import annotations

from agent_toolkit._common import markdown_headings
from agent_toolkit._plan.structure.constants import (
    REQUEST_H2_LEGACY,
    REQUEST_H2_ORDER,
    REQUEST_H2_QUOTATION,
    REQUEST_H2_REQUIRED,
    REQUEST_H2_RESULT,
    REQUEST_H2_USER_COMMENT,
)

_READ_ORDER: tuple[str, ...] = (
    *REQUEST_H2_ORDER[:2],
    *REQUEST_H2_LEGACY,
    *REQUEST_H2_ORDER[2:],
)
"""順序の判定に使う並び。保存済みの旧形式AWIが持つ節を、当時の位置（`原因分析`の後ろ）で受け付ける。"""


def request_sections(text: str) -> list[tuple[str, bool]]:
    return markdown_headings.h2_sections(text)


def _is_legacy(sections: list[tuple[str, bool]], allow_legacy: bool) -> bool:
    return allow_legacy and any(name in REQUEST_H2_LEGACY for name, _ in sections)


def awi_body_problems(text: str, *, allow_legacy: bool = False, check_layout: bool = True) -> list[str]:
    sections = request_sections(text)
    problems = request_section_problems(sections, allow_legacy=allow_legacy, check_order=check_layout)
    if not _is_legacy(sections, allow_legacy):
        headings = markdown_headings.top_level_atx_headings(text, 1)
        if len(headings) != 1 or not headings[0][1].strip():
            problems.insert(0, f"H1には空でない見出しが1つ必要です（{len(headings)}件）")
    if check_layout and (nested := _nested_quotation_headings(text)):
        problems.append(
            f"{REQUEST_H2_QUOTATION}をH3以下の見出しに置いています（{'、'.join(nested)}）。"
            f"引用は出所を添えてH2「{REQUEST_H2_QUOTATION}」に置くか、"
            f"「## 追記: <主題>」の直下の「### {REQUEST_H2_QUOTATION}（追加）」に置いてください"
        )
    return problems


def _nested_quotation_headings(text: str) -> list[str]:
    children = [
        (token.map[0], level, content.strip())
        for level in range(2, 7)
        for token, content in markdown_headings.top_level_atx_headings(text, level)
        if token.map is not None
    ]
    appendix = False
    invalid: list[str] = []
    for _line, level, name in sorted(children):
        if level == 2:
            appendix = name.startswith("追記:")
        elif name.startswith(REQUEST_H2_QUOTATION) and not (
            appendix and level == 3 and name == f"{REQUEST_H2_QUOTATION}（追加）"
        ):
            invalid.append(name)
    return invalid


def request_section_problems(
    sections: list[tuple[str, bool]], *, allow_legacy: bool = False, check_order: bool = True
) -> list[str]:
    filled = {name for name, has_body in sections if has_body}
    appeared = [name for name, _has_body in sections if name in _READ_ORDER]
    problems: list[str] = []
    required = () if _is_legacy(sections, allow_legacy) else REQUEST_H2_REQUIRED
    if missing := [name for name in required if name not in filled]:
        problems.append(f"非空の必須節がありません: {'、'.join(missing)}")
    if empty := [
        name
        for name, has_body in sections
        if not has_body and name not in (*required, REQUEST_H2_USER_COMMENT, REQUEST_H2_RESULT)
    ]:
        problems.append(f"本文が空の節があります: {'、'.join(empty)}")
    order_indexes = [_READ_ORDER.index(name) for name in appeared]
    if check_order and order_indexes != sorted(order_indexes):
        problems.append(f"H2の順序が規定と異なります: {'、'.join(appeared)}")
    return problems
