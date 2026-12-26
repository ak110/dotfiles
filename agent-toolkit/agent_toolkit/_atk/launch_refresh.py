from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass, field
from typing import Literal

from agent_toolkit._common import usage_observation, usage_settings
from agent_toolkit._common.async_operations import finish_task
lazy from agent_toolkit._atk import usage_refresh

_LOG = logging.getLogger("agent-toolkit.usage")

# 失敗の後は観測を新しいとみなす期間より短い間だけ取得を止める。
# 回線の弱い環境で起動のたびに取得を待たないためである。 pyfltr: allow-comment(判断の理由)
LAUNCH_RETRY_SECONDS = 120.0
LAUNCH_REFRESH_ERRORS = (OSError, RuntimeError, ValueError, StopIteration, subprocess.TimeoutExpired)
_LAUNCH_PRODUCTS = {"claude": "Claude", "codex": "Codex", "agy": "agy"}
type _LaunchKey = tuple[str, str, str]

# 観測が古いほど、その間に使った分を見落として止めるべき起動を通すため、待たずに使う観測の古さを限る。
# 5時間の枠より十分短く、起動の続く間の観測の間隔より長い値にした。 pyfltr: allow-comment(判断の理由)
RECENT_SECONDS = 3600.0
type Waiting = Literal["wait", "leave", "background"]
_WAITING: contextvars.ContextVar[Waiting] = contextvars.ContextVar("launch_refresh_waiting", default="wait")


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
_LATER: set[tuple[str, _LaunchKey | None]] = set()
_LAUNCH_FLIGHTS: dict[_LaunchKey, _LaunchFlight] = {}
_ASYNC_LAUNCH_FLIGHTS: dict[tuple[asyncio.AbstractEventLoop, _LaunchKey], _AsyncLaunchFlight] = {}


@contextlib.contextmanager
def waiting(mode: Waiting) -> Generator[None]:
    """起動してよいと直近の観測で決められる時に、取り直しをどうするかを決める。

    `leave`は、判定の後すぐに終わり、続けて担当のプロセスが同じ判定をする呼び出し元が使う。
    `background`は、ターンの間動き続ける担当のプロセスが使う。 pyfltr: allow-comment(判断の理由)
    """
    token = _WAITING.set(mode)
    try:
        yield
    finally:
        _WAITING.reset(token)


def usable_without_waiting(observed_at: object) -> bool:
    return (
        _WAITING.get() != "wait"
        and not usage_refresh.refresh_disabled()
        and isinstance(observed_at, (int, float))
        and 0 <= time.time() - observed_at <= RECENT_SECONDS
    )


def refresh_later(product: str, fetch: Callable[[], object]) -> None:
    if _WAITING.get() != "background" or usage_refresh.refresh_disabled():
        return
    key = _launch_key(product)
    with _LAUNCH_GUARD:
        if (product, key) in _LATER or key is not None and (_retrying(key) or key in _LAUNCH_FLIGHTS):
            return
        _LATER.add((product, key))

    def run() -> None:
        try:
            refresh_for_launch(product, fetch)
        finally:
            with _LAUNCH_GUARD:
                _LATER.discard((product, key))

    # 担当の終了を取得の終わりまで待たせないよう、daemonにする。 pyfltr: allow-comment(判断の理由)
    context = contextvars.copy_context()
    threading.Thread(target=context.run, args=(run,), name="usage-refresh", daemon=True).start()


def _launch_key(product: str) -> _LaunchKey | None:
    try:
        return product, str(usage_observation.state_dir()), usage_settings.context_id()
    except ValueError:
        return None


def _retrying(key: _LaunchKey) -> bool:
    failed_at = _LAUNCH_FAILED_AT.get(key)
    return failed_at is not None and time.monotonic() - failed_at < LAUNCH_RETRY_SECONDS


def _skip_retry(product: str, key: _LaunchKey) -> bool:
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
