"""ツールの関数が、操作を頼んだ会話を受け取る口。  pyfltr: allow-comment"""

from __future__ import annotations

import contextvars
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_toolkit._agents_server.direct import Conversation

CURRENT: contextvars.ContextVar[Conversation] = contextvars.ContextVar("agents_direct_conversation")


def current() -> Conversation:
    """処理中の操作を頼んだ会話を返す。  pyfltr: allow-comment"""
    return CURRENT.get()
