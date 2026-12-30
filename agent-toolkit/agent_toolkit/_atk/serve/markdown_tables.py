from __future__ import annotations

import collections.abc
import math
import re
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

# 本文の幅（文字数）の区切り。`static/app_markdown.css`の`@container`と合わせる。 pyfltr: allow-comment(連動先)
_FRAME_EMS = (30, 38, 47)
_READABLE_EMS = (6, 4)
_KEPT_SHARE = 0.7
_KEPT_EM = 10.0
# 英大文字・数字とコードの書体は、半角でも0.5文字分より広い。 pyfltr: allow-comment(外部制約)
_LATIN_EXTRA_EM = 0.05
_ESTIMATE_SLACK = 1.1
_UNBROKEN = re.compile(r"[!-,.0-~]+[-/]*")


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
    words: list[float] = []
    longest: list[float] = []
    cells: list[tuple[int, markdown_it.token.Token]] = []
    column = 0
    for index, token in enumerate(state.tokens):
        if token.type == "table_open":
            table, columns, words, longest, cells = token, [], [], [], []
        elif token.type == "tr_open":
            column = 0
        elif token.type in {"th_open", "td_open"}:
            text = "".join(child.content for child in state.tokens[index + 1].children or ())
            width = display_width(text) / 2
            token.attrSet("data-text", "short" if width <= _NOWRAP_EM else "medium" if width <= _LONG_EM else "long")
            if column == len(columns):
                columns.append(0.0)
                longest.append(0.0)
                words.append(1.0)
            columns[column] = max(columns[column], width)
            unbroken = [len(word) for word in _UNBROKEN.findall(text)]
            longest[column] = max(longest[column], width + _LATIN_EXTRA_EM * sum(unbroken))
            words[column] = max(words[column], (0.5 + _LATIN_EXTRA_EM) * max(unbroken, default=0))
            cells.append((column, token))
            column += 1
        elif token.type == "table_close" and table is not None:
            table.meta["crowded"] = sum(columns) > _CROWDED_LINES * (_PHONE_EM - _CELL_PADDING_EM * len(columns))
            for frame in _FRAME_EMS:
                reserved = _reserved_widths(longest, words, frame - _CELL_PADDING_EM * len(columns))
                for number, cell in cells:
                    if number in reserved:
                        cell.attrSet(f"data-fit-{frame}", str(reserved[number]))


def _reserved_widths(columns: list[float], words: list[float], available: float) -> dict[int, int]:
    """長い列に幅を取られて読みにくくなる列へ、短い列から順に、ほかの列を狭めすぎない範囲で幅を割り当てる。
    pyfltr: allow-comment(判断の理由)
    """
    natural = _laid_out(columns, words, available, {})
    reserved: dict[int, int] = {}
    for number in sorted(range(len(columns)), key=columns.__getitem__):
        for readable in _READABLE_EMS:
            width = min(columns[number], readable)
            if columns[number] > _LONG_EM or natural[number] >= width + 0.5:
                continue
            trial = reserved | {number: max(2, math.ceil(width))}
            laid = _laid_out(columns, words, available, trial)
            if sum(laid) <= available * _ESTIMATE_SLACK and all(
                laid[other] >= min(columns[other], _KEPT_EM, _KEPT_SHARE * natural[other])
                for other in range(len(columns))
                if other not in trial
            ):
                reserved = trial
                break
    return reserved


def _laid_out(columns: list[float], words: list[float], available: float, reserved: dict[int, int]) -> list[float]:
    """ブラウザーの表と同じく、最小の幅を配った残りを文字数の比で分ける。 pyfltr: allow-comment(外部制約)"""
    least = [max(word, reserved[number] + 0.5) if number in reserved else word for number, word in enumerate(words)]
    growth = [0.0 if number in reserved else max(0.0, width - least[number]) for number, width in enumerate(columns)]
    share = max(0.0, available - sum(least)) / (sum(growth) or 1.0)
    return [low + more * share for low, more in zip(least, growth, strict=True)]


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
