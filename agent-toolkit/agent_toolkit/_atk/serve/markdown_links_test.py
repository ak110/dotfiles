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


def test_mail_links_stay_in_same_window() -> None:
    text = "[宛先](mailto:a@example.org)"
    for rendered in (wi_presentation.MARKDOWN.render(text), rendering.markdown_to_html(text)):
        assert '<a href="mailto:a@example.org">宛先</a>' in rendered


@pytest.mark.parametrize(
    "href", ["guide.md", "./guide.md#top", "../plans/a.md", "#section-1", "/home/user/task.py:6", "task.py:6", "C:/work/a.md"]
)
def test_links_without_a_destination_on_the_screen_become_text(href: str) -> None:
    text = f"前 [**案内**の文]({href}) 後 [外部](https://example.org)"
    for rendered in (wi_presentation.MARKDOWN.render(text), rendering.markdown_to_html(text)):
        assert f'前 <span title="{href}"><strong>案内</strong>の文</span> 後 <a' in rendered
        assert rendered.count("<a ") == rendered.count("</a>") == 1
