"""終了した会話の移譲試行の間隔と、未送信と確認できた失敗の記録。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    import enum

    from agent_toolkit._agents_server.service_state import UnsupportedStateEnum

_STOP_AFTER = 6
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
    definite: tuple[MoveIdentity, type[enum.Enum]] | None
    consecutive: int

    @property
    def parked(self) -> bool:
        return self.consecutive >= _STOP_AFTER

    @property
    def probe_at(self) -> float:
        return self.next_at - self.delay + PARK_SECONDS

    @property
    def stopped_now(self) -> bool:
        return self.consecutive == _STOP_AFTER

    @property
    def delay(self) -> float:
        return delay_for(self.failures)


def delay_for(failures: int) -> float:
    return min(60.0, 5.0 * (2 ** min(failures - 1, 4)))


def now() -> float:
    return asyncio.get_running_loop().time()


def failed(previous: MoveBackoff | None, error: BaseException, now: float) -> MoveBackoff:
    failures = 1 if previous is None else previous.failures + 1
    delay = delay_for(failures)
    if not isinstance(error, UnsentMoveFailure):
        return MoveBackoff(failures, now + delay, None, 0)
    definite = error.identity, error.original.enum_type
    count = 1 if previous is None or previous.definite != definite else previous.consecutive + 1
    return MoveBackoff(failures, now + delay, definite, count)
