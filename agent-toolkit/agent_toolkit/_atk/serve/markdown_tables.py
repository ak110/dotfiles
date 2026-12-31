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
_KEPT_SHARE = 0.75
_KEPT_EM = 9.0
# 英大文字・数字とコードの書体は、半角でも0.5文字分より広い。 pyfltr: allow-comment(外部制約)
_LATIN_EXTRA_EM = 0.05
_ESTIMATE_SLACK = 1.1
_FITTING = 0.8
_OVERFLOWING = 1.1
_LATIN = re.compile(r"[!-~]")
_WORD = re.compile(r"[!-,.-~]+")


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
    longest: list[float] = []
    words: list[float] = []
    cells: list[tuple[int, markdown_it.token.Token]] = []
    column = 0
    for index, token in enumerate(state.tokens):
        if token.type == "table_open":
            table, columns, longest, words, cells = token, [], [], [], []
        elif token.type == "tr_open":
            column = 0
        elif token.type in {"th_open", "td_open"}:
            text = "".join(child.content for child in state.tokens[index + 1].children or ())
            width = display_width(text) / 2
            token.attrSet("data-text", "short" if width <= _NOWRAP_EM else "medium" if width <= _LONG_EM else "long")
            if width <= _READABLE_EMS[0]:
                token.attrSet("data-brief", "")
            if column == len(columns):
                columns.append(0.0)
                longest.append(0.0)
                words.append(1.0)
            columns[column] = max(columns[column], width)
            longest[column] = max(longest[column], width + _LATIN_EXTRA_EM * len(_LATIN.findall(text)))
            words[column] = max(words[column], *(len(word) * (0.5 + _LATIN_EXTRA_EM) for word in _WORD.findall(text)), 0.0)
            cells.append((column, token))
            column += 1
        elif token.type == "table_close" and table is not None:
            table.meta["crowded"] = sum(columns) > _CROWDED_LINES * (_PHONE_EM - _CELL_PADDING_EM * len(columns))
            wrapped, scrolled = [], []
            for frame in _FRAME_EMS:
                available = frame - _CELL_PADDING_EM * len(columns)
                reserved = _reserved_widths(longest, available)
                laid = _laid_out(longest, available, reserved)
                if reserved and (
                    sum(words) <= _FITTING * available
                    or _readable_when_wrapped(longest, laid, _laid_out(longest, available, {}, words))
                ):
                    wrapped.append(str(frame))
                elif sum(words) > _OVERFLOWING * available:
                    scrolled.append(str(frame))
                for number, cell in cells:
                    if number in reserved:
                        cell.attrSet(f"data-fit-{frame}", str(reserved[number]))
            table.meta["frames"] = {"wrap": " ".join(wrapped), "scroll": " ".join(scrolled)}


def _reserved_widths(columns: list[float], available: float) -> dict[int, int]:
    """長い列に幅を取られて読みにくくなる列へ、短い列から順に、ほかの列を狭めすぎない範囲で幅を割り当てる。
    pyfltr: allow-comment(判断の理由)
    """
    natural = _laid_out(columns, available, {})
    reserved: dict[int, int] = {}
    for number in sorted(range(len(columns)), key=columns.__getitem__):
        for readable in _READABLE_EMS:
            width = min(columns[number], readable)
            if columns[number] > _LONG_EM or natural[number] >= width + 0.5:
                continue
            trial = reserved | {number: max(2, math.ceil(width))}
            laid = _laid_out(columns, available, trial)
            if sum(laid) <= available * _ESTIMATE_SLACK and all(
                laid[other] >= min(columns[other], _KEPT_EM, _KEPT_SHARE * natural[other])
                for other in range(len(columns))
                if other not in trial
            ):
                reserved = trial
                break
    return reserved


def _readable_when_wrapped(columns: list[float], laid: list[float], scrolled: list[float]) -> bool:
    """長い英数字を折らずに横スクロールさせていた表は、折ると、読めていた長い列が細くなり、表が何倍にも伸びることがある。
    pyfltr: allow-comment(判断の理由)
    """
    taller = _line_count(columns, laid) / _line_count(columns, scrolled)

    def keeps(readable: float) -> bool:
        return all(
            given >= min(width, readable, 0.8 * before) for width, given, before in zip(columns, laid, scrolled, strict=True)
        )

    return keeps(3.0) and taller <= 1.2 or keeps(5.0) and taller <= 1.85


def _line_count(columns: list[float], laid: list[float]) -> float:
    return max(1.0, *(width / given for width, given in zip(columns, laid, strict=True)))


def _laid_out(
    columns: list[float], available: float, reserved: dict[int, int], words: list[float] | None = None
) -> list[float]:
    """ブラウザーの表と同じく、最小の幅を配った残りを文字数の比で分ける。 pyfltr: allow-comment(外部制約)"""
    least = [
        reserved[number] + 0.5 if number in reserved else words[number] if words else 1.0 for number in range(len(columns))
    ]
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
    frames = "".join(f' data-{name}="{value}"' for name, value in tokens[index].meta["frames"].items() if value)
    return f'<div class="table-scroll"{crowded}{frames}>{renderer.renderToken(tokens, index, options, _env)}'


def _close(
    renderer: markdown_it.renderer.RendererHTML,
    tokens: collections.abc.Sequence[markdown_it.token.Token],
    index: int,
    options: markdown_it.utils.OptionsDict,
    _env: collections.abc.MutableMapping[str, typing.Any],
) -> str:
    return f"{renderer.renderToken(tokens, index, options, _env).rstrip()}</div>\n"
