"""終了した会話の移譲試行の間隔と、連続した失敗による自動再試行の停止。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from agent_toolkit._agents_server.service_state import UnsupportedStateEnum

# 未送信と確かめた失敗は条件が変わるまで直らず、移譲先の切替遅れとは上限を分ける。  pyfltr: allow-comment
_STOP_AFTER_UNSENT = 6
_STOP_AFTER = 12


class MoveIdentity(NamedTuple):
    turn_seq: int
    turn_id: str | None
    generation: str
    process: str
    instance: str | None


def move_identity(session: Any, target: Mapping[str, Any] | None) -> MoveIdentity:
    raw_generation = target.get("generation") if isinstance(target, Mapping) else None
    raw_process = target.get("process") if isinstance(target, Mapping) else None
    raw_instance = target.get("server_instance") if isinstance(target, Mapping) else None
    generation = raw_generation if isinstance(raw_generation, str) else ""
    process = raw_process if isinstance(raw_process, str) else ""
    instance = raw_instance if isinstance(raw_instance, str) and raw_instance else None
    return MoveIdentity(session.turn_seq, session.turn_id, generation, process, instance)


class UnsentMoveFailure(Exception):
    def __init__(self, original: UnsupportedStateEnum, identity: MoveIdentity) -> None:
        super().__init__(str(original))
        self.original = original
        self.identity = identity


class MoveBackoff(NamedTuple):
    failures: int
    next_at: float
    identity: MoveIdentity | None
    consecutive: int
    unsent_consecutive: int = 0
    stopped_now: bool = False

    @property
    def stopped(self) -> bool:
        return self.consecutive >= _STOP_AFTER or (self.identity is not None and self.unsent_consecutive >= _STOP_AFTER_UNSENT)

    @property
    def parked(self) -> bool:
        return self.stopped

    @property
    def delay(self) -> float:
        return delay_for(self.failures)


def delay_for(failures: int) -> float:
    return min(60.0, 5.0 * (2 ** min(failures - 1, 4)))


def now() -> float:
    return asyncio.get_running_loop().time()


def failed(
    previous: MoveBackoff | None, error: BaseException, current_time: float, identity: MoveIdentity | None
) -> MoveBackoff:
    """例外の型によらず、同じturnと移譲先で連続した失敗を数え、上限で自動再試行を止める。  pyfltr: allow-comment"""
    failures = 1 if previous is None else previous.failures + 1
    delay = delay_for(failures)
    effective = error.identity if isinstance(error, UnsentMoveFailure) else identity
    if effective is None:
        consecutive = 1 if previous is None else previous.consecutive + 1
        was_stopped = previous is not None and previous.stopped
        stopped = consecutive >= _STOP_AFTER
        return MoveBackoff(failures, current_time + delay, None, consecutive, 0, stopped and not was_stopped)
    same = previous is not None and previous.identity == effective
    was_stopped = bool(same and previous is not None and previous.stopped)
    consecutive = (previous.consecutive + 1) if same and previous is not None else 1
    unsent = (
        ((previous.unsent_consecutive + 1) if same and previous is not None else 1)
        if isinstance(error, UnsentMoveFailure)
        else 0
    )
    stopped = consecutive >= _STOP_AFTER or unsent >= _STOP_AFTER_UNSENT
    return MoveBackoff(failures, current_time + delay, effective, consecutive, unsent, stopped and not was_stopped)
