from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from typing import Any


async def run_sync_operation[T](
    operation: Callable[..., T],
    *args: Any,
    on_success: Callable[[T], None] | None = None,
    **kwargs: Any,
) -> T:
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    return await finish_task(task, on_success=on_success)


async def finish_task[T](task: asyncio.Future[T], *, on_success: Callable[[T], None] | None = None) -> T:
    cancelled = False
    try:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        result = task.result()
    except Exception:
        if cancelled:
            raise asyncio.CancelledError from None
        raise
    if on_success is not None:
        on_success(result)
    if cancelled:
        raise asyncio.CancelledError
    return result


async def cancel_all(tasks: Iterable[asyncio.Task[Any]]) -> list[BaseException]:
    pending = list(tasks)
    for task in pending:
        task.cancel()
    return failures(await asyncio.gather(*pending, return_exceptions=True))


def failures(outcomes: Iterable[object]) -> list[BaseException]:
    return [
        outcome
        for outcome in outcomes
        if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError)
    ]
