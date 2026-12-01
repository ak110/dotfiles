from __future__ import annotations

import asyncio
import time
import typing
from typing import Any

from agent_toolkit._agents_server import turn_state
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import SessionState, utc_now
from agent_toolkit._atk.usage_limit_policy import should_wait
from agent_toolkit._common import codex_usage_limit

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.codex_manager_contract import CodexManager


class CodexResetMixin:
    def _hold_usage_limit_failure(
        self: CodexManager, session: SessionState, limit: codex_usage_limit.UsageLimitState | None
    ) -> bool:
        if session.status != "failed" or limit is None:
            return False
        error = {
            **(session.error if isinstance(session.error, dict) else {}),
            "codexErrorInfo": "usageLimitExceeded",
            "usageLimit": {"type": limit.limit_type, "resetsAt": limit.resets_at_iso()},
        }
        session.error = error
        wait = should_wait("codex", limit.limit_type)
        if session.interrupt_requested or not wait:
            return False
        delay = limit.delay_seconds(time.time())
        session.hold_result(
            turn_state.UsageLimitWait(
                {"status": session.status, "agent_message": session.agent_message, "error": error},
                asyncio.get_running_loop().time() + delay,
            )
        )
        session.advance_usage_limit_retry()
        session.api_error = {
            "type": "usage_limit",
            "limit_type": limit.limit_type,
            "resets_at": limit.resets_at_iso(),
            "first_at": session.usage_limit_first_at,
            "last_at": utc_now(),
            "count": session.usage_limit_wait_count,
        }
        session.status = "running"
        return True

    @staticmethod
    async def _read_usage_limit_failure(session: SessionState, error: Any) -> codex_usage_limit.UsageLimitState | None:
        if not isinstance(error, dict) or error.get("codexErrorInfo") != "usageLimitExceeded":
            return None
        limit = await run_file_operation(codex_usage_limit.from_thread, session.session_id)
        return limit or codex_usage_limit.UsageLimitState(None)
