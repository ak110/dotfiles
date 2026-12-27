from __future__ import annotations

import markdown_it
import markdown_it.rules_core


def _is_external_url(href: str) -> bool:
    lowered = href.strip().lower()
    return lowered.startswith(("http://", "https://"))


def plugin(md: markdown_it.MarkdownIt) -> None:
    md.core.ruler.push("external_links", _mark_external_links)


def _mark_external_links(state: markdown_it.rules_core.StateCore) -> None:
    for token in state.tokens:
        if token.type != "inline" or not token.children:
            continue
        for child in token.children:
            if child.type != "link_open":
                continue
            href = child.attrGet("href")
            if not isinstance(href, str) or not _is_external_url(href):
                continue
            child.attrSet("target", "_blank")
            child.attrSet("rel", "noopener noreferrer")
