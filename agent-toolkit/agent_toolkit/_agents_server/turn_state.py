"""turnの開始受理段階と、終了結果を保留する排他的な理由。

再開の消費履歴・接続選択・外部CLIの状態は別の寿命を持つため、ここへ複製しない。
"""

import dataclasses
import enum
import time
from collections import deque
from typing import Any

from agent_toolkit._common import session_registry_state

USAGE_LIMIT_ERROR_TYPE = "usage_limit"
TERMINAL_STATUSES = session_registry_state.TERMINAL_STATUSES

HELD_RESULT_FINALIZED_KEY = "heldResultFinalized"
"""再開turnの結果ではなく、元の待機表明を確定したときに`error`へ付ける項目名。"""


@dataclasses.dataclass(frozen=True)
class EffortResumePending:
    turn_seq: int


@dataclasses.dataclass(frozen=True)
class EffortResumeRunning:
    pass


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
    """turnの終了段階。対話入力の失敗後も、実行中turnの終了観測を待つ場合を区別する。"""

    IN_PROGRESS = enum.auto()
    FAILURE_PENDING = enum.auto()
    COMPLETED = enum.auto()


class TurnPhase(enum.Enum):
    """管理サービスが持つturnの終わりの区分。`SessionState.phase`だけが決める。  pyfltr: allow-comment

    - `AUTO_RESUMING`: 終了の結果を保留し、自動で再開する予定がある。
    - `START_UNCONFIRMED`: turnの開始が受理されたかを確かめられない。
    - `EFFORT_RESUMING`: effortの変更のため、同じ作業を再開する。
    - `UNCLOSED`: 終了の状態になったが、turnの完了をまだ観測していない。

    登録簿だけから決める区分は`session_registry_state.Phase`が持つ。
    """

    RUNNING = enum.auto()
    AUTO_RESUMING = enum.auto()
    START_UNCONFIRMED = enum.auto()
    EFFORT_RESUMING = enum.auto()
    UNCLOSED = enum.auto()
    ENDED = enum.auto()


@dataclasses.dataclass(frozen=True)
class BackgroundWait:
    """子・背景処理の完了を待つ結果。期限は対象の寿命からだけ定める。"""

    result: dict[str, Any]
    deadline: float | None


@dataclasses.dataclass(frozen=True)
class OverloadWait:
    """過負荷の再試行を予定した結果。連鎖の履歴はsessionが別に所有する。"""

    result: dict[str, Any]
    resume_at: float


@dataclasses.dataclass(frozen=True)
class UsageLimitWait:
    result: dict[str, Any]
    resume_at: float
    since: float = dataclasses.field(default_factory=time.time)
    """待ち始めた時刻（epoch秒）。これより後の利用枠の観測だけを、回復の根拠にする。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class ClaudeConnectionWait:
    """選択済みのClaude接続で再開するまで保留する結果。"""

    result: dict[str, Any]


@dataclasses.dataclass(frozen=True)
class CodexProviderWait:
    """選択済みのCodex providerで再開するまで保留する結果。"""

    result: dict[str, Any]


@dataclasses.dataclass(frozen=True)
class ResultContractWait:
    result: dict[str, Any]
    reason: str


@dataclasses.dataclass(frozen=True)
class InterruptedWait:
    result: dict[str, Any]


type ResultHold = (
    BackgroundWait
    | OverloadWait
    | UsageLimitWait
    | ClaudeConnectionWait
    | CodexProviderWait
    | ResultContractWait
    | InterruptedWait
)
