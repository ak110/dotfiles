from __future__ import annotations

import collections.abc
import math
import typing

import markdown_it
import markdown_it.renderer
import markdown_it.rules_core
import markdown_it.token
import markdown_it.utils

from agent_toolkit._atk.wi.formatters import display_width

_NOWRAP_EM = 3.0
_LONG_EM = 20.0

# スマホ（幅390px）の本文は約18.5文字分、セル1つの左右の余白は約1.5文字分ある。 pyfltr: allow-comment(判断の理由)
_PHONE_EM = 18.5
_CELL_PADDING_EM = 1.5
_CROWDED_LINES = 2.5

# PC（幅1280px）の本文は約53文字分ある。 pyfltr: allow-comment(判断の理由)
_DESKTOP_EM = 53.0
_READABLE_EMS = (6, 4)
_KEPT_SHARE = 0.7


def plugin(md: markdown_it.MarkdownIt) -> None:
    """スマホの幅で列が1文字分まで縮まないよう、文字数から決めた印を付ける。CSSだけでは、短い列を広げずに長い列だけを
    広げられない。 pyfltr: allow-comment(判断の理由)
    """
    md.core.ruler.push("table_widths", _mark_widths)
    md.add_render_rule("table_open", _open)
    md.add_render_rule("table_close", _close)


def _mark_widths(state: markdown_it.rules_core.StateCore) -> None:
    table: markdown_it.token.Token | None = None
    columns: list[float] = []
    cells: list[tuple[int, markdown_it.token.Token]] = []
    column = 0
    for index, token in enumerate(state.tokens):
        if token.type == "table_open":
            table, columns, cells = token, [], []
        elif token.type == "tr_open":
            column = 0
        elif token.type in {"th_open", "td_open"}:
            width = display_width("".join(child.content for child in state.tokens[index + 1].children or ())) / 2
            token.attrSet("data-text", "short" if width <= _NOWRAP_EM else "medium" if width <= _LONG_EM else "long")
            if column == len(columns):
                columns.append(0.0)
            columns[column] = max(columns[column], width)
            cells.append((column, token))
            column += 1
        elif token.type == "table_close" and table is not None:
            table.meta["crowded"] = sum(columns) > _CROWDED_LINES * (_PHONE_EM - _CELL_PADDING_EM * len(columns))
            reserved = _reserved_widths(columns)
            for number, cell in cells:
                if number in reserved:
                    cell.attrSet("data-fit", str(reserved[number]))


def _reserved_widths(columns: list[float]) -> dict[int, int]:
    """長い列に幅を取られて読みにくくなる列へ、長い列を狭めすぎない範囲で、2文字刻みの幅を割り当てる。
    pyfltr: allow-comment(判断の理由)
    """
    available = _DESKTOP_EM - _CELL_PADDING_EM * len(columns)
    total = sum(columns)
    if available <= 0 or not total:
        return {}
    for readable in _READABLE_EMS:
        reserved = {
            number: max(2, math.ceil(min(width, readable) / 2) * 2)
            for number, width in enumerate(columns)
            if width <= _LONG_EM and available * width / total < min(width, readable) + 0.5
        }
        others = available * sum(width for number, width in enumerate(columns) if number not in reserved) / total
        if available - sum(reserved.values()) >= _KEPT_SHARE * others:
            return reserved
    return {}


def _open(
    renderer: markdown_it.renderer.RendererHTML,
    tokens: collections.abc.Sequence[markdown_it.token.Token],
    index: int,
    options: markdown_it.utils.OptionsDict,
    _env: collections.abc.MutableMapping[str, typing.Any],
) -> str:
    crowded = " data-crowded" if tokens[index].meta.get("crowded") else ""
    return f'<div class="table-scroll"{crowded}>{renderer.renderToken(tokens, index, options, _env)}'


def _close(
    renderer: markdown_it.renderer.RendererHTML,
    tokens: collections.abc.Sequence[markdown_it.token.Token],
    index: int,
    options: markdown_it.utils.OptionsDict,
    _env: collections.abc.MutableMapping[str, typing.Any],
) -> str:
    return f"{renderer.renderToken(tokens, index, options, _env).rstrip()}</div>\n"
