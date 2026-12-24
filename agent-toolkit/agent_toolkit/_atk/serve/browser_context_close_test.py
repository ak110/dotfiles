import asyncio

import playwright.async_api
import pytest

from agent_toolkit._testing.serve_browser_support import _browser_fixture  # noqa: F401
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_route_in_flight_at_close_does_not_fail_the_next_operation(browser: playwright.async_api.Browser) -> None:
    received = asyncio.Event()
    release = asyncio.Event()

    async def hold(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.set()
        await release.wait()
        writer.close()

    async def forward(route: playwright.async_api.Route) -> None:
        await route.fulfill(response=await route.fetch())

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        context = await browser.new_context()
        page = await context.new_page()
        await page.route("**/held", forward)
        await page.evaluate(f"void fetch('http://127.0.0.1:{port}/held', {{mode: 'no-cors'}}).catch(() => null)")
        await received.wait()
        await context.close()
        following = await browser.new_context()
        await following.new_page()
    finally:
        release.set()
        server.close()
