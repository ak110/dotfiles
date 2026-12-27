"""再開の消費履歴・接続選択・外部CLIの状態は別の寿命を持つため、ここへ複製しない。 pyfltr: allow-comment(判断の理由)"""

import asyncio
import contextvars
import dataclasses
import enum
from collections import deque
from typing import Any

from agent_toolkit._common import session_registry_state

USAGE_LIMIT_ERROR_TYPE = "usage_limit"
TERMINAL_STATUSES = session_registry_state.TERMINAL_STATUSES

HELD_RESULT_FINALIZED_KEY = "heldResultFinalized"


@dataclasses.dataclass(frozen=True)
class EffortResumePending:
    turn_seq: int


class TurnStart(enum.Enum):
    UNSENT = enum.auto()
    SENT = enum.auto()
    STARTED = enum.auto()
    AMBIGUOUS = enum.auto()
    REJECTED = enum.auto()


@dataclasses.dataclass
class CodexReplyStart:
    correlation: str
    notified_sent: bool = False
    notifications: deque[dict[str, Any]] = dataclasses.field(default_factory=lambda: deque(maxlen=256))


class TurnEnd(enum.Enum):
    IN_PROGRESS = enum.auto()
    FAILURE_PENDING = enum.auto()
    COMPLETED = enum.auto()


class TurnPhase(enum.Enum):
    RUNNING = enum.auto()
    AUTO_RESUMING = enum.auto()
    START_UNCONFIRMED = enum.auto()
    EFFORT_RESUMING = enum.auto()
    UNCLOSED = enum.auto()
    ENDED = enum.auto()


@dataclasses.dataclass(frozen=True)
class BackgroundWait:
    result: dict[str, Any]
    deadline: float | None
    children_only: bool = False


@dataclasses.dataclass(frozen=True)
class OverloadWait:
    result: dict[str, Any]
    resume_at: float


@dataclasses.dataclass(frozen=True)
class UsageLimitWait:
    result: dict[str, Any]
    resume_at: float
    check_at: float | None = None


@dataclasses.dataclass(frozen=True)
class ClaudeConnectionWait:
    result: dict[str, Any]


@dataclasses.dataclass(frozen=True)
class ResultContractWait:
    result: dict[str, Any]
    reason: str


@dataclasses.dataclass(frozen=True)
class RepeatedOutputWait:
    result: dict[str, Any]


@dataclasses.dataclass(frozen=True)
class InterruptedWait:
    result: dict[str, Any]


@dataclasses.dataclass(eq=False)
class AutoResume:
    turn_seq: int
    result: dict[str, Any] | None
    task: asyncio.Task[Any] | None = None
    cancelled: bool = False

    def cancel(self) -> None:
        self.cancelled = True
        if self.task is not None:
            self.task.cancel()


AUTO_RESUME: contextvars.ContextVar[AutoResume | None] = contextvars.ContextVar("auto_resume", default=None)


type ResultHold = (
    BackgroundWait
    | OverloadWait
    | UsageLimitWait
    | ClaudeConnectionWait
    | ResultContractWait
    | RepeatedOutputWait
    | InterruptedWait
)
