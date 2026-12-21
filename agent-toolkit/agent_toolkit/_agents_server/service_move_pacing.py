"""終了した会話の移譲試行の間隔と、連続した失敗の一時停止。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    import enum

    from agent_toolkit._agents_server.service_state import UnsupportedStateEnum

# 未送信と確かめた失敗は条件が変わるまで直らない。それ以外は移譲先の切替の遅れなどで直るため、長く試す。  pyfltr: allow-comment
_STOP_AFTER_UNSENT = 6
_STOP_AFTER = 12
PARK_SECONDS = 900.0


class MoveIdentity(NamedTuple):
    turn_seq: int
    turn_id: str | None
    generation: str
    process: str
    instance: str | None


def move_identity(session: Any, target: dict) -> MoveIdentity | None:
    generation, process, instance = target.get("generation"), target.get("process"), target.get("server_instance")
    if not isinstance(generation, str) or not generation or not isinstance(process, str) or not process:
        return None
    return MoveIdentity(session.turn_seq, session.turn_id, generation, process, instance if isinstance(instance, str) else None)


class UnsentMoveFailure(Exception):
    def __init__(self, original: UnsupportedStateEnum, identity: MoveIdentity) -> None:
        super().__init__(str(original))
        self.original = original
        self.identity = identity


class MoveBackoff(NamedTuple):
    failures: int
    next_at: float
    condition: tuple[MoveIdentity, type[enum.Enum] | None] | None
    consecutive: int

    @property
    def _limit(self) -> int:
        return _STOP_AFTER if self.condition is None or self.condition[1] is None else _STOP_AFTER_UNSENT

    @property
    def parked(self) -> bool:
        return self.condition is not None and self.consecutive >= self._limit

    @property
    def probe_at(self) -> float:
        return self.next_at - self.delay + PARK_SECONDS

    @property
    def stopped_now(self) -> bool:
        return self.parked and self.consecutive == self._limit

    @property
    def delay(self) -> float:
        return delay_for(self.failures)


def delay_for(failures: int) -> float:
    return min(60.0, 5.0 * (2 ** min(failures - 1, 4)))


def now() -> float:
    return asyncio.get_running_loop().time()


def failed(previous: MoveBackoff | None, error: BaseException, now: float, identity: MoveIdentity | None) -> MoveBackoff:
    """失敗の種類によらず、同じturnと移譲先で連続した失敗を数える。  pyfltr: allow-comment"""
    failures = 1 if previous is None else previous.failures + 1
    delay = delay_for(failures)
    if isinstance(error, UnsentMoveFailure):
        condition = error.identity, error.original.enum_type
    elif identity is not None:
        condition = identity, None
    else:
        return MoveBackoff(failures, now + delay, None, 0)
    count = 1 if previous is None or previous.condition != condition else previous.consecutive + 1
    return MoveBackoff(failures, now + delay, condition, count)
