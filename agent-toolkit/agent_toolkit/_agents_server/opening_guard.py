from __future__ import annotations

import asyncio
import contextvars

STOPPED: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar("opening_stopped", default=None)


class OpeningStopped(Exception):
    pass


def check() -> None:
    stopped = STOPPED.get()
    if stopped is not None and stopped.is_set():
        raise OpeningStopped("会話を開く前に中断か破棄の依頼が届いたため、開いていない")
