import asyncio
import math
import re
import sys
from collections.abc import Awaitable, Callable
from typing import Any

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import runtime as serve_runtime
from agent_toolkit._atk.serve import write_replay

plain = False
SEND_ATTEMPTS = 4
routed_responses = pytest.mark.plain_transport(
    "ブラウザーの要求をrouteで差し替えて、応答の遅れや失敗を作る。暗号化すると要求が1つの宛先への暗号文になり、差し替えが一致しない"
)


async def lose_answers(
    page: playwright.async_api.Page,
    url: str,
    count: int,
    *,
    handled: bool = True,
    before_loss: Callable[[], Awaitable[None]] | None = None,
) -> list[str]:
    sent: list[str] = []

    async def lose(route: playwright.async_api.Route) -> None:
        if route.request.method == "GET":
            await route.fallback()
            return
        sent.append(route.request.headers["x-atk-write-id"])
        if len(sent) > count:
            await route.fallback()
            return
        if handled:
            await route.fetch()
        if before_loss is not None and len(sent) == 1:
            await before_loss()
        await route.abort("connectionreset")

    await page.route(url, lose)
    return sent


async def wait_for_resend(sent: list[str]) -> None:
    """結果の表示の待ち時間に、保存の時間と送り直しまでの間を含めない。 pyfltr: allow-comment(判断の理由)"""
    async with asyncio.timeout(20):
        while len(sent) < 2:
            await asyncio.sleep(0.05)


def server_started_long_ago(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(write_replay, "_CLOCK_MARGIN_SECONDS", -math.inf)


async def wait_out_resends(page: playwright.async_api.Page, shown: playwright.async_api.Locator, text: str) -> None:
    async with asyncio.timeout(20):
        while text not in (await shown.text_content() or ""):
            await page.clock.run_for(5_000)


def apply(node: pytest.Item, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = node.get_closest_marker("plain_transport")
    if marker is not None and (len(marker.args) != 1 or not str(marker.args[0]).strip()):
        raise ValueError("plain_transportには、暗号化なしで動かす理由を1つ書く")
    monkeypatch.setattr(sys.modules[__name__], "plain", marker is not None)
    if node.get_closest_marker("lasting_failures") is None:
        monkeypatch.setattr(serve_runtime, "READ_NOTICE_SEC", 0.0)
    if marker is None:
        for owner in (playwright.async_api.Page, playwright.async_api.BrowserContext):
            monkeypatch.setattr(owner, "route", _external_route(owner.route))


def _external_route(original: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    async def route(self: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
        pattern = url.pattern.removeprefix("^") if isinstance(url, re.Pattern) else url
        if not isinstance(pattern, str) or not pattern.startswith("http") or pattern.startswith("http://127.0.0.1"):
            raise AssertionError(
                "暗号化した通信では、画面のサーバーへの要求が1つの宛先への暗号文になり、routeの差し替えが一致しない。"
                "応答をサーバーの側で用意するか、`@routed_responses`を付けて暗号化なしで動かす"
            )
        return await original(self, url, *args, **kwargs)

    return route
