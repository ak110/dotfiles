"""画面の試験を、更新の届く時と応答の届く時を変えて動かす。

画面は、届いた通知でいつでも読み直して描き直す。
手元では応答が速く、試験は操作の前に描き終えたつもりのまま合格し、遅れたCIでだけ落ちる。
手元で変えた試験を動かす時に、同じ試験を別の順序でも動かして、CIへ送る前に見つける。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import urllib.parse
import weakref
from collections.abc import Generator
from typing import Any

import pytest

UPDATE_FIRST = "update-first"
SLOW_READS = "slow-reads"
ALL_ORDERS = "all"
AS_IS = "as-is"
WORKER_INPUT = "screen_orders"
_PARAMETER = "screen_order"
_ADVICE = {
    UPDATE_FIRST: "操作の直前と操作の間に、画面へ更新を届けた",
    SLOW_READS: "画面の読み取りの応答を遅らせた",
}
MARKER = "without_screen_order"

stale_screen = pytest.mark.without_screen_order(
    UPDATE_FIRST, "変更に気付く前の古い画面での操作を確かめる。先に更新を届けると、画面が最新になってから押す"
)
counted_reads = pytest.mark.without_screen_order(
    UPDATE_FIRST, "送った要求の数か種類を確かめる。更新を届けると、その読み直しの分も数に入る"
)

_OPERATIONS = ("check", "click", "fill", "focus", "press", "press_sequentially", "scroll_into_view_if_needed", "select_option")
_REDRAW_SECONDS = 0.4
_READ_SECONDS = 0.5

_current: str | None = None


def add_options(parser: pytest.Parser) -> None:
    parser.addoption(
        "--screen-orders",
        choices=(ALL_ORDERS, AS_IS),
        default=None,
        help="画面の試験を、更新と応答の届く順序を変えた2通りでも動かす（レーンでは既定で動かす）",
    )


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    node.workerinput[WORKER_INPUT] = node.config.option.screen_orders


def of(item: pytest.Item) -> str | None:
    order = item.callspec.params.get(_PARAMETER) if isinstance(item, pytest.Function) and hasattr(item, "callspec") else None
    return order if isinstance(order, str) else None


def case_targets(arg: str) -> list[str]:
    path, _, target = arg.partition("::")
    name, bracket, case = target.partition("[")
    if not bracket or not case.endswith("]") or any(case == f"{order}]" or case.startswith(f"{order}-") for order in _ADVICE):
        return [arg]
    return [arg, *(f"{path}::{name}[{order}-{case}" for order in _ADVICE)]


@pytest.hookimpl(tryfirst=True)
def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if metafunc.config.option.screen_orders != ALL_ORDERS or metafunc.definition.get_closest_marker("browser") is None:
        return
    metafunc.fixturenames.append(_PARAMETER)
    metafunc.parametrize(_PARAMETER, [pytest.param(None, id=pytest.HIDDEN_PARAM), *_ADVICE])


def _excluded_orders(item: pytest.Item) -> Generator[str]:
    for marker in item.iter_markers(MARKER):
        if len(marker.args) != 2 or marker.args[0] not in _ADVICE or not str(marker.args[1]).strip():
            raise pytest.UsageError(f"{item.nodeid}: {MARKER}には、動かさない順序（{'か'.join(_ADVICE)}）と理由を1つずつ書く")
        yield marker.args[0]


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    items[:] = [item for item in items if of(item) not in list(_excluded_orders(item))]


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Generator[None, object, object]:
    global _current
    _current = of(item)
    try:
        return (yield)
    finally:
        _current = None


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.failed and (order := of(item)):
        report.sections.append(
            (
                "順序を変えた実行",
                f"{_ADVICE[order]}。元の順序で合格していても、CIではこの順序が起きて不定期に落ちる。"
                "試験が待つ合図か、画面の描き直しを直す。変えていない試験と画面なら、試験の名前と失敗を委譲元へ伝える。",
            )
        )
    return report


def _after_update(operation: Any, app: Any) -> Any:
    from agent_toolkit._atk.serve import retained

    @functools.wraps(operation)
    async def run(*args: Any, **kwargs: Any) -> Any:
        # 描き直しの後に押す場合と、押している間に描き直す場合の両方を作る。 pyfltr: allow-comment(判断の理由)
        for seconds in (_REDRAW_SECONDS, 0):
            app.config["SERVE_STATE"].publish()
            await retained.for_app(app).publish("rate", "")
            await asyncio.sleep(seconds)
        return await operation(*args, **kwargs)

    return run


@contextlib.contextmanager
def applied(app: Any) -> Generator[None]:
    with pytest.MonkeyPatch.context() as patch:
        if _current == UPDATE_FIRST:
            import playwright.async_api

            for name in _OPERATIONS:
                operation = getattr(playwright.async_api.Locator, name)
                patch.setattr(playwright.async_api.Locator, name, _after_update(operation, app))
        elif _current == SLOW_READS:
            import playwright.async_api
            import quart

            def slow(method: str, path: str) -> bool:
                # 3秒以内に応答がないと接続を作り直す確認は、読み取りの遅れの対象から外す。 pyfltr: allow-comment(判断の理由)
                return method == "GET" and "/api/" in path and "events" not in path and "runtime-identity" not in path

            async def delay() -> None:
                if slow(quart.request.method, quart.request.path):
                    await asyncio.sleep(_READ_SECONDS)

            def slow_url(method: str, url: str) -> bool:
                return slow(method, urllib.parse.unquote(urllib.parse.urlsplit(url).path))

            fetched: weakref.WeakSet[playwright.async_api.Route] = weakref.WeakSet()
            fetch = playwright.async_api.Route.fetch
            fulfill = playwright.async_api.Route.fulfill

            async def fetch_real(route: playwright.async_api.Route, **kwargs: Any) -> playwright.async_api.APIResponse:
                response = await fetch(route, **kwargs)
                if slow_url(kwargs.get("method") or route.request.method, response.url):
                    fetched.add(route)
                return response

            async def fulfill_mock(route: playwright.async_api.Route, **kwargs: Any) -> None:
                request = route.request
                if route not in fetched and slow_url(request.method, request.url):
                    await asyncio.sleep(_READ_SECONDS)
                await fulfill(route, **kwargs)

            patch.setattr(playwright.async_api.Route, "fetch", fetch_real)
            patch.setattr(playwright.async_api.Route, "fulfill", fulfill_mock)
            app.before_request(delay)
        yield
