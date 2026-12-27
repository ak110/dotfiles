import contextlib
import re
import sys
from collections.abc import Awaitable, Callable, Generator
from typing import Any

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import runtime as serve_runtime

plain = False
routed_responses = pytest.mark.plain_transport(
    "ブラウザーの要求をrouteで差し替えて、応答の遅れや失敗を作る。暗号化すると要求が1つの宛先への暗号文になり、差し替えが一致しない"
)


@contextlib.contextmanager
def applied(node: pytest.Item) -> Generator[None]:
    marker = node.get_closest_marker("plain_transport")
    if marker is not None and (len(marker.args) != 1 or not str(marker.args[0]).strip()):
        raise ValueError("plain_transportには、暗号化なしで動かす理由を1つ書く")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys.modules[__name__], "plain", marker is not None)
        if node.get_closest_marker("lasting_failures") is None:
            patch.setattr(serve_runtime, "READ_NOTICE_SEC", 0.0)
        if marker is None:
            for owner in (playwright.async_api.Page, playwright.async_api.BrowserContext):
                patch.setattr(owner, "route", _external_route(owner.route))
        yield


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
