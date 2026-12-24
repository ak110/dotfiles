"""止める依頼が先に届いた会話を、開く直前に開かせないための検査。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import contextvars

STOPPED: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar("opening_stopped", default=None)
"""中断か破棄の依頼が届いた時に設定される事象。担当のプロセスが、起動・追送・交代の処理へ渡す。  pyfltr: allow-comment"""


class OpeningStopped(Exception):
    """会話を開く前に止める依頼が届いたため、開かなかった。  pyfltr: allow-comment"""


def check() -> None:
    stopped = STOPPED.get()
    if stopped is not None and stopped.is_set():
        raise OpeningStopped("会話を開く前に中断か破棄の依頼が届いたため、開いていない")
