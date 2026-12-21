from __future__ import annotations

from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._plan.structure.constants import (
    PLAN_H2_PROGRESS,
    PLAN_PROGRESS_TABLE_HEADER,
)
from agent_toolkit._plan.structure.markdown import (
    _column_count_error,
    extract_headings,
    extract_tables,
    find_heading_index,
    heading_subtree_range,
    iter_markdown_body_lines,
    lines_within,
)

_PROGRESS_TABLE_FIX = (
    f"`## {PLAN_H2_PROGRESS}`見出しと、表頭（{list(PLAN_PROGRESS_TABLE_HEADER)}の列）だけの固定表を置いてから再実行する"
)


def progress_log_rows(content: str) -> list[tuple[str, str, str]]:
    """`## 進捗ログ`の固定表の内容行を出現順に返す。

    各行の3つの値は`PLAN_PROGRESS_TABLE_HEADER`の並びに対応する。
    節がない場合、固定表がない場合および列数の異なる行がある場合は`ValueError`を送出する。
    """
    body = list(iter_markdown_body_lines(content))
    headings = extract_headings(content)
    progress_index = find_heading_index(headings, 2, PLAN_H2_PROGRESS)
    if progress_index is None:
        raise ActionableError(f"`## {PLAN_H2_PROGRESS}`が無い", next_action=_PROGRESS_TABLE_FIX)
    start, end = heading_subtree_range(headings, progress_index)
    tables = [table for table in extract_tables(lines_within(body, start, end)) if table.header == PLAN_PROGRESS_TABLE_HEADER]
    if not tables:
        raise ActionableError(
            f"`## {PLAN_H2_PROGRESS}`に{list(PLAN_PROGRESS_TABLE_HEADER)}の固定表が無い", next_action=_PROGRESS_TABLE_FIX
        )
    rows: list[tuple[str, str, str]] = []
    for table in tables:
        for index, row in enumerate(table.rows):
            if len(row) != len(PLAN_PROGRESS_TABLE_HEADER):
                raise ValueError(
                    _column_count_error(
                        f"`## {PLAN_H2_PROGRESS}`の表",
                        len(PLAN_PROGRESS_TABLE_HEADER),
                        row,
                        table.row_location(index),
                    )
                )
            rows.append((row[0], row[1], row[2]))
    return rows
