import sys

import playwright.async_api
import pytest

from agent_toolkit._testing import browser_evidence, browser_fonts
from agent_toolkit._testing.serve_browser_layout_support import measure_all


@pytest.mark.browser
@pytest.mark.skipif(sys.platform != "linux", reason="fontconfigでフォントを固定するのはLinuxだけ")
@pytest.mark.asyncio(loop_scope="session")
async def test_generic_fonts_have_the_same_width_across_locales(
    monkeypatch: pytest.MonkeyPatch, shared_serve_browser: playwright.async_api.Browser
) -> None:
    fonts = browser_evidence.fonts_root()
    widths = []
    for locale, language in (("ja_JP.UTF-8", "ja"), ("C.UTF-8", "en")):
        monkeypatch.setenv("LANG", locale)
        monkeypatch.setenv("FC_LANG", language)
        async with await shared_serve_browser.browser_type.launch(env={**browser_fonts.chromium_environment(fonts)}) as browser:
            page = await browser.new_page()
            await page.set_content(
                "".join(
                    f'<span style="font: 17px {family}">/home/aki/projects/pytilpack 設定</span><br>'
                    for family in ("system-ui", "sans-serif", "monospace", "serif")
                )
            )
            widths.append(await measure_all(page.locator("span"), "items => items.map(item => item.offsetWidth)"))
    assert widths[0] == widths[1]
    assert widths[0][0] == widths[0][1] < widths[0][2]
