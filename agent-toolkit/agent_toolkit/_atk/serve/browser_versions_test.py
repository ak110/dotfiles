import pathlib

import playwright.async_api
import pytest

from agent_toolkit._atk import service_versions as versions
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _serve,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = pytest.mark.browser


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_runtime_version_mismatch_does_not_add_a_banner(
    tmp_path: pathlib.Path, browser: playwright.async_api.Browser
) -> None:
    app = _browser_app(tmp_path, tmp_path)
    serve_app.register_version_routes(app, tmp_path, versions.RunningCode(tmp_path / "agent-toolkit"))
    mismatch = {"service": "atk serve", "status": "mismatch", "detail": "稼働バージョン: 2.310.1.100"}
    pending = {"service": "agents_server", "status": "mismatch", "detail": "公開バージョン: 2.310.2（世代 f9785bcc94d3）"}
    warnings = [mismatch, pending]

    async with _serve(app, browser) as (_context, page, port):

        async def versions_response(route: playwright.async_api.Route) -> None:
            await route.fulfill(json=warnings)

        await page.route("**/api/runtime-versions?view=browser", versions_response)
        await page.goto(f"http://127.0.0.1:{port}/")
        await playwright.async_api.expect(page.get_by_role("main", name="ワークアイテム一覧")).to_be_visible()
        await playwright.async_api.expect(page.locator("#runtime-version-status")).to_have_count(0)
