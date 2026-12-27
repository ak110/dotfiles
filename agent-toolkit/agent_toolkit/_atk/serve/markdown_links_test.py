from __future__ import annotations

import pytest

from agent_toolkit._atk.serve import wi_presentation
from agent_toolkit._atk.serve.plans import rendering


@pytest.mark.parametrize("href", ["https://example.org/docs", "http://example.org/path?a=1#top"])
def test_external_markdown_links_open_in_new_window(href: str) -> None:
    text = f"[外部]({href})"
    for rendered in (wi_presentation.MARKDOWN.render(text), rendering.markdown_to_html(text)):
        assert f'href="{href}"' in rendered
        assert 'target="_blank"' in rendered
        assert 'rel="noopener noreferrer"' in rendered


@pytest.mark.parametrize("href", ["/sessions", "./guide.md", "#section-1"])
def test_internal_markdown_links_stay_in_same_window(href: str) -> None:
    text = f"[内部]({href})"
    for rendered in (wi_presentation.MARKDOWN.render(text), rendering.markdown_to_html(text)):
        assert f'href="{href}"' in rendered
        assert 'target="_blank"' not in rendered
        assert 'rel="noopener noreferrer"' not in rendered
