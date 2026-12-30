from __future__ import annotations

import urllib.parse

import markdown_it
import markdown_it.rules_core


def _is_external_url(href: str) -> bool:
    lowered = href.strip().lower()
    return lowered.startswith(("http://", "https://"))


def _has_destination(href: str) -> bool:
    return href.startswith(("/", "?")) or bool(urllib.parse.urlsplit(href).scheme)


def plugin(md: markdown_it.MarkdownIt) -> None:
    md.core.ruler.push("link_destinations", _mark_links)


def _mark_links(state: markdown_it.rules_core.StateCore) -> None:
    """相対パスと`#`のリンクは、元のファイルの場所や見出しのIDがない画面では開けず、押すと読んでいた本文が閉じるため、文字にする。
    pyfltr: allow-comment(判断の理由)
    """
    for token in state.tokens:
        if token.type != "inline" or not token.children:
            continue
        kept = []
        dropping = False
        for child in token.children:
            if child.type == "link_close" and dropping:
                dropping = False
                continue
            if child.type == "link_open":
                href = str(child.attrGet("href") or "")
                if not _has_destination(href):
                    dropping = True
                    continue
                if _is_external_url(href):
                    child.attrSet("target", "_blank")
                    child.attrSet("rel", "noopener noreferrer")
            kept.append(child)
        token.children = kept
