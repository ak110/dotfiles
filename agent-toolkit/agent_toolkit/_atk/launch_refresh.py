"""起動の判定が古い利用枠の観測を取り直す処理。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from agent_toolkit._common import usage_observation, usage_settings
from agent_toolkit._common.async_operations import finish_task
lazy from agent_toolkit._atk import usage_refresh

_LOG = logging.getLogger("agent-toolkit.usage")

# 起動の判定が古い観測を取り直す処理。Claude・Codex・agyが共有し、失敗の扱いを製品ごとに変えない。  pyfltr: allow-comment
# 失敗の後は観測を新しいとみなす期間より短い間だけ取得を止める。  pyfltr: allow-comment
# 回線の弱い環境で起動のたびに取得を待たないためである。  pyfltr: allow-comment
LAUNCH_RETRY_SECONDS = 120.0
LAUNCH_REFRESH_ERRORS = (OSError, RuntimeError, ValueError, StopIteration, subprocess.TimeoutExpired)
_LAUNCH_PRODUCTS = {"claude": "Claude", "codex": "Codex", "agy": "agy"}
type _LaunchKey = tuple[str, str, str]


@dataclass
class _LaunchFlight:
    done: threading.Event = field(default_factory=threading.Event)
    refreshed: bool = False


@dataclass
class _AsyncLaunchFlight:
    task: asyncio.Task[bool]
    waiters: int = 0


_LAUNCH_GUARD = threading.Lock()
_LAUNCH_FAILED_AT: dict[_LaunchKey, float] = {}
_LAUNCH_SKIP_LOGGED: set[_LaunchKey] = set()
_LAUNCH_FLIGHTS: dict[_LaunchKey, _LaunchFlight] = {}
_ASYNC_LAUNCH_FLIGHTS: dict[tuple[asyncio.AbstractEventLoop, _LaunchKey], _AsyncLaunchFlight] = {}


def _launch_key(product: str) -> _LaunchKey | None:
    try:
        return product, str(usage_observation.state_dir()), usage_settings.context_id()
    except ValueError:
        return None


def _retrying(key: _LaunchKey) -> bool:
    failed_at = _LAUNCH_FAILED_AT.get(key)
    return failed_at is not None and time.monotonic() - failed_at < LAUNCH_RETRY_SECONDS


def _skip_retry(product: str, key: _LaunchKey) -> bool:
    """判定のたびに同じ行が並ばないよう、失敗1回につき最初の1回だけ記録する。  pyfltr: allow-comment"""
    with _LAUNCH_GUARD:
        logged = key in _LAUNCH_SKIP_LOGGED
        _LAUNCH_SKIP_LOGGED.add(key)
    if logged:
        return False
    _LOG.info(
        "%sの利用枠の取得に%g秒以内に失敗したため取り直さず、直近の観測で判定する",
        _LAUNCH_PRODUCTS.get(product, product),
        LAUNCH_RETRY_SECONDS,
    )
    return False


def _finish_launch_refresh(product: str, key: _LaunchKey | None, error: BaseException | None) -> bool:
    with _LAUNCH_GUARD:
        if key is not None:
            _LAUNCH_SKIP_LOGGED.discard(key)
            if error is None:
                _LAUNCH_FAILED_AT.pop(key, None)
            else:
                _LAUNCH_FAILED_AT[key] = time.monotonic()
    if error is not None:
        _LOG.warning(
            "%sの利用枠を取り直せないため、直近の観測で判定する（%g秒は取り直さない）: %s",
            _LAUNCH_PRODUCTS.get(product, product),
            LAUNCH_RETRY_SECONDS,
            error,
        )
    return error is None


def _fetch_for_launch(product: str, key: _LaunchKey | None, fetch: Callable[[], object]) -> bool:
    try:
        fetch()
    except LAUNCH_REFRESH_ERRORS as error:
        return _finish_launch_refresh(product, key, error)
    return _finish_launch_refresh(product, key, None)


async def _fetch_for_launch_async(product: str, key: _LaunchKey | None, fetch: Callable[[], Awaitable[object]]) -> bool:
    try:
        await fetch()
    except LAUNCH_REFRESH_ERRORS as error:
        return _finish_launch_refresh(product, key, error)
    return _finish_launch_refresh(product, key, None)


def refresh_for_launch(product: str, fetch: Callable[[], object]) -> bool:
    """起動の判定の前に古い観測を取り直し、取り直せたらTrueを返す（呼び出し側は観測を読み直す）。  pyfltr: allow-comment

    取り直せないときは呼び出し側が直近の観測で判定する。
    失敗から`LAUNCH_RETRY_SECONDS`の間は同じ製品の取得を試さず、同時の取り直しは1回の取得に合流する。
    画面でユーザーが押した再取得（`refresh_for_display`）はこの間隔を使わない。
    """
    if usage_refresh.refresh_disabled():
        return False
    key = _launch_key(product)
    if key is None:
        return _fetch_for_launch(product, None, fetch)
    with _LAUNCH_GUARD:
        retrying = _retrying(key)
        flight = None if retrying else _LAUNCH_FLIGHTS.get(key)
        owner = not retrying and flight is None
        if owner:
            flight = _LAUNCH_FLIGHTS[key] = _LaunchFlight()
    if retrying:
        return _skip_retry(product, key)
    assert flight is not None
    if not owner:
        flight.done.wait()
        return flight.refreshed
    try:
        flight.refreshed = _fetch_for_launch(product, key, fetch)
    finally:
        with _LAUNCH_GUARD:
            _LAUNCH_FLIGHTS.pop(key, None)
        flight.done.set()
    return flight.refreshed


async def refresh_for_launch_async(product: str, fetch: Callable[[], Awaitable[object]]) -> bool:
    """`refresh_for_launch`のイベントループ版。同じループの同時の取り直しを1つのtaskに合流させる。  pyfltr: allow-comment

    待つ側は個別に中断でき、最後に待つ側が中断したときだけ取得を止める。
    """
    if usage_refresh.refresh_disabled():
        return False
    key = _launch_key(product)
    if key is None:
        return await _fetch_for_launch_async(product, None, fetch)
    with _LAUNCH_GUARD:
        retrying = _retrying(key)
    if retrying:
        return _skip_retry(product, key)
    flight_key = (asyncio.get_running_loop(), key)
    flight = _ASYNC_LAUNCH_FLIGHTS.get(flight_key)
    if flight is None or flight.task.done():
        flight = _AsyncLaunchFlight(asyncio.create_task(_fetch_for_launch_async(product, key, fetch)))
        _ASYNC_LAUNCH_FLIGHTS[flight_key] = flight
    flight.waiters += 1
    try:
        return await asyncio.shield(flight.task)
    finally:
        flight.waiters -= 1
        if not flight.waiters:
            if _ASYNC_LAUNCH_FLIGHTS.get(flight_key) is flight:
                del _ASYNC_LAUNCH_FLIGHTS[flight_key]
            if not flight.task.done():
                flight.task.cancel()
                await finish_task(asyncio.gather(flight.task, return_exceptions=True))
