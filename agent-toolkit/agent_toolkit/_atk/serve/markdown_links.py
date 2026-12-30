from __future__ import annotations

import urllib.parse

import markdown_it
import markdown_it.rules_core


def _is_external_url(href: str) -> bool:
    lowered = href.strip().lower()
    return lowered.startswith(("http://", "https://"))


def plugin(md: markdown_it.MarkdownIt) -> None:
    md.core.ruler.push("link_destinations", _mark_links)


def _mark_links(state: markdown_it.rules_core.StateCore) -> None:
    """ファイルのパスや`#`のリンクは、画面に行き先がなく、押すと読んでいた本文が閉じるため、行き先を添えた文字にする。
    pyfltr: allow-comment(判断の理由)
    """
    for token in state.tokens:
        if token.type != "inline" or not token.children:
            continue
        to_text = False
        for child in token.children:
            if child.type == "link_close" and to_text:
                child.tag = "span"
                to_text = False
            if child.type != "link_open":
                continue
            href = str(child.attrGet("href") or "")
            if _is_external_url(href):
                child.attrSet("target", "_blank")
                child.attrSet("rel", "noopener noreferrer")
            elif not href.lower().startswith("mailto:"):
                child.tag = "span"
                child.attrs = {"title": urllib.parse.unquote(href)}
                to_text = True
