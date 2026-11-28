from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any

ACCOUNT_CHANGED = frozenset({"account/updated", "account/login/completed"})
QUOTA_NOTIFICATION = "account/rateLimits/updated"
QUOTA_READS = frozenset({"account/read", "account/rateLimits/read"})


@dataclass(frozen=True)
class Position:
    generation: int
    sequence: int
    observed_at: float

    def wire(self) -> list[int | float]:
        return [self.generation, self.sequence, self.observed_at]

    @classmethod
    def from_wire(cls, value: object) -> Position | None:
        if not isinstance(value, list) or len(value) != 3:
            return None
        generation, sequence, observed_at = value
        if (
            not isinstance(generation, int)
            or isinstance(generation, bool)
            or not isinstance(sequence, int)
            or isinstance(sequence, bool)
            or min(generation, sequence) < 0
            or not isinstance(observed_at, (int, float))
            or isinstance(observed_at, bool)
            or not -sys.float_info.max <= observed_at <= sys.float_info.max
        ):
            return None
        return cls(generation, sequence, observed_at)


@dataclass(frozen=True)
class Read:
    result: dict[str, Any]
    started: Position | None = None
    completed: Position | None = None


def completed_pair(account: Read | None, limits: Read | None) -> Position | None:
    if account is None or limits is None:
        return None
    start, checked = account.started, account.completed
    limits_start, completed = limits.started, limits.completed
    if (
        start is not None
        and checked is not None
        and limits_start is not None
        and completed is not None
        and start.generation == checked.generation == limits_start.generation == completed.generation
        and start.sequence < checked.sequence <= limits_start.sequence < completed.sequence
    ):
        return completed
    return None


@dataclass(frozen=True)
class Binding:
    account: str
    contract: str
    completed: Position
    weekly_id: str | None
    activity_since: float | None = None

    def accepts(self, position: Position) -> bool:
        return self.completed.generation == position.generation and self.completed.sequence < position.sequence


@dataclass(frozen=True)
class Notification:
    position: Position
    params: dict[str, Any]
