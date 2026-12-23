from __future__ import annotations

from dataclasses import dataclass
from typing import Any

ACCOUNT_CHANGED = frozenset({"account/updated", "account/login/completed"})
QUOTA_NOTIFICATION = "account/rateLimits/updated"


@dataclass(frozen=True)
class Position:
    generation: int
    sequence: int
    observed_at: float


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
