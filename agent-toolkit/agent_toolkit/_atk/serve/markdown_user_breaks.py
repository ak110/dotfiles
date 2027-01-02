from __future__ import annotations

import markdown_it
import markdown_it.rules_core

from agent_toolkit._atk.wi.user_text import WrittenLines

_KEY = "user_written_lines"


def render(md: markdown_it.MarkdownIt, text: str, written: tuple[WrittenLines, ...]) -> str:
    return md.render(text, {_KEY: written})


def plugin(md: markdown_it.MarkdownIt) -> None:
    """エージェントの文は1文ごとに改行して保存されるため、全体に`breaks`を使うと段落が行ごとに切れる。
    pyfltr: allow-comment(判断の理由)
    """
    md.core.ruler.push("user_breaks", _keep_user_breaks)


def _keep_user_breaks(state: markdown_it.rules_core.StateCore) -> None:
    written: tuple[WrittenLines, ...] = state.env.get(_KEY, ())
    if not written:
        return
    quotes = 0
    for token in state.tokens:
        if token.type == "blockquote_open":
            quotes += 1
        elif token.type == "blockquote_close":
            quotes -= 1
        if token.type != "inline" or token.map is None:
            continue
        line = token.map[0]
        lines = next((lines for lines in written if lines.start <= line < lines.end), None)
        if lines is None or lines.quotes_only and not quotes:
            continue
        for child in token.children or ():
            if child.type == "softbreak":
                child.type, child.tag = "hardbreak", "br"
