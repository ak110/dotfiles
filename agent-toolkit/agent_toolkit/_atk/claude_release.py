from __future__ import annotations

import logging
import sqlite3
from typing import Protocol

from agent_toolkit._atk import claude_connection_plan, launch_admission_port

_LOG = logging.getLogger(__name__)


class Clock(Protocol):
    def time(self) -> float: ...

    def sleep(self, seconds: float, /) -> None: ...


def recovered(block: claude_connection_plan.Block, model_type: str) -> bool:
    if block.limit is None or block.reason != "usage_limit":
        return False
    if block.limit.limit_type is not None and not block.limit.is_wait_target:
        return False
    try:
        return launch_admission_port.admissions().claude_usage_recovered(block.limit.limit_type, block.since, model_type)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        _LOG.warning("claude_recovery_check_failed error=%s", type(error).__name__)
        return False


def wait(block: claude_connection_plan.Block, clock: Clock, model_type: str) -> None:
    assert block.retry_at is not None
    remaining = block.retry_at - clock.time()
    while remaining > 0:
        step = min(claude_connection_plan.CHECK_SECONDS, remaining)
        clock.sleep(step)
        remaining = min(remaining - step, block.retry_at - clock.time())
        if remaining > 0 and recovered(block, model_type):
            return
