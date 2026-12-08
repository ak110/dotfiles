import json
from urllib.parse import urlencode

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import sessions_models
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401  # pylint: disable=unused-import
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401  # pylint: disable=unused-import

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
async def test_large_session_shows_latest_events_and_omission(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    (record,) = (screen_harness.root.parent / "claude" / "projects").glob("*/*.jsonl")
    with record.open("ab") as stream:
        stream.write(b" " * 4096 + b"\n")
        stream.write(
            json.dumps({"type": "user", "message": {"content": "末尾の最新発話"}}, ensure_ascii=False).encode() + b"\n"
        )
    monkeypatch.setattr(sessions_models, "DETAIL_RECORD_BYTES", 1024)
    page = screen_harness.page
    query = urlencode({"host": "browser-test", "engine": "claude", "path": record.as_posix()})
    await page.goto(screen_harness.base_url + "/sessions?" + query)
    expect = playwright.async_api.expect
    await expect(page.locator("#detail .event")).to_contain_text("末尾の最新発話")
    await expect(page.locator("#detail .session-omitted")).to_have_text("これより前の記録は省略しています")
    await expect(page.locator("#detail .notice-warning")).to_have_count(0)
    assert await page.locator("#session-conversation").is_checked()
    await expect(page.locator("#detail")).not_to_contain_text("記録が見つかりません")
