from __future__ import annotations

import contextvars
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_toolkit._agents_server.caller_conversation import CallerConversation
    from agent_toolkit._agents_server.direct import Conversation

CURRENT: contextvars.ContextVar[Conversation] = contextvars.ContextVar("agents_direct_conversation")


def current() -> Conversation:
    return CURRENT.get()


def caller() -> CallerConversation:
    return current().caller
