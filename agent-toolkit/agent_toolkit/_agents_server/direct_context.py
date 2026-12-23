"""ツールの関数が、操作を頼んだ会話を受け取る口。  pyfltr: allow-comment"""

from __future__ import annotations

import contextvars
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_toolkit._agents_server.direct import Conversation

CURRENT: contextvars.ContextVar[Conversation | None] = contextvars.ContextVar("agents_direct_conversation", default=None)


def current() -> Conversation | None:
    """処理中の操作を頼んだ会話。管理サービスの中で動く操作ではNoneを返す。  pyfltr: allow-comment"""
    return CURRENT.get()
