from __future__ import annotations

import enum
from typing import TYPE_CHECKING, Any, Literal, TypedDict

if TYPE_CHECKING:
    from agent_toolkit._common.session_registry import SessionResolution

TERMINAL_STATUSES = frozenset({"completed", "failed", "interrupted"})
"""turnの終了状態。  pyfltr: allow-comment

agents_serverと、その外から待機記録の行を読む側（process-loopのスーパーバイザー）が共有する。
"""


RELEASED_RESUME_KEYS = {"codex": "codex_resume_info", "claude": "claude_resume_info"}
"""解放済みの記録が再開情報を置くエンジン別のキー。他のエンジンは`resume_info`に置く。  pyfltr: allow-comment

CodexとClaudeは旧版の読み手と共有する既存のキーを使う。
"""
RELEASED_INFO_KEYS = ("handoff_info", *RELEASED_RESUME_KEYS.values(), "resume_info")


RELEASED_IDENTITY_KEY = "released_identity"
"""解放した記録が、残ったCLIの照合のために作業ディレクトリとプロセスの一覧を保つキー。  pyfltr: allow-comment

再開情報も引継ぎ情報も無い会話の解放でも、`processes`と`cwd`を失わないようにする。
"""


class ReleasedIdentity(TypedDict):
    cwd: str | None
    processes: list[object]


def released_identity(payload: dict[str, Any]) -> ReleasedIdentity | None:
    """解放の前後の記録から、作業ディレクトリと記録したプロセスの一覧を取り出す。  pyfltr: allow-comment

    このキーを持たない古い解放の記録では、再開情報か引き継ぎ情報に残る元の記録から取り出す。
    """
    for source in (payload.get(RELEASED_IDENTITY_KEY), payload, *(payload.get(key) for key in RELEASED_INFO_KEYS)):
        if isinstance(source, dict) and isinstance(processes := source.get("processes"), list) and processes:
            cwd = source.get("cwd")
            return {"cwd": cwd if isinstance(cwd, str) else None, "processes": processes}
    return None


def released_source(payload: dict[str, Any]) -> Any:
    for key in RELEASED_INFO_KEYS:
        if key in payload:
            return payload[key]
    return payload


class PublicationState(enum.Enum):
    PENDING_STARTING = (False, "starting")
    PENDING_RUNNING = (False, "running")
    PENDING_COMPLETED = (False, "completed")
    PENDING_FAILED = (False, "failed")
    PENDING_INTERRUPTED = (False, "interrupted")
    RESULT_COMPLETED = (True, "completed")
    RESULT_FAILED = (True, "failed")
    RESULT_INTERRUPTED = (True, "interrupted")

    @property
    def terminal(self) -> bool:
        return self.value[0]

    @property
    def status(self) -> Literal["starting", "running", "completed", "failed", "interrupted"]:
        return self.value[1]

    @classmethod
    def from_status(cls, status: str, *, result_available: bool) -> PublicationState:
        if not isinstance(result_available, bool):
            raise TypeError("result_available must be a bool")
        return cls((result_available, status))


class Resolution(enum.StrEnum):
    TERMINAL = "terminal"
    RUNNING = "running"
    MISSING = "missing"
    UNREADABLE = "unreadable"
    RELEASED = "released"


class Phase(enum.StrEnum):
    """登録簿から分かる、担当の今のturnの区分。`SessionResolution.phase`だけが決める。  pyfltr: allow-comment

    - `RUNNING`: 終了の記録がなく、記録したプロセスが残っているか、プロセスの記録がない。
    - `RESUMING`: 終了の後に、生きているプロセスが次のturnの再開を予約している。
    - `ENDED`: 終了を記録した。
    - `INFERRED_END`: 終了の記録がなく、記録した全てのプロセスが消えたことから終了と推定した。
    - `EXPIRED`: 保持期限で解放した。`send_message`で続けられる場合がある。
    - `STOPPED`: 明示の停止で解放した。

    「終わったか」は用途ごとに受け入れる区分が違うため、1つの真偽にまとめない。
    課金の確定・削除・再開は推定の終了で進めると二重の実行や喪失になり、待機と掃除は推定も終了と扱わないと止まり続ける。
    """

    RUNNING = "running"
    RESUMING = "resuming"
    ENDED = "ended"
    INFERRED_END = "inferred_end"
    EXPIRED = "expired"
    STOPPED = "stopped"
    MISSING = "missing"
    UNREADABLE = "unreadable"


ACTIVE_PHASES = frozenset({Phase.RUNNING, Phase.RESUMING})
END_PHASES = frozenset({Phase.ENDED, Phase.INFERRED_END})
RELEASED_PHASES = frozenset({Phase.EXPIRED, Phase.STOPPED})


class RunningOwnership(enum.StrEnum):
    OWNED = "owned"
    """生存の印が有効な状態ファイルがsessionを載せている。所有サーバーが終了を公開する。"""
    OWNER_LOST = "owner_lost"
    """所有サーバーを失った実行中。生存の印が有効な状態ファイルが無く、記録プロセスのうち委譲先CLIが実在する。"""
    ORPHANED = "orphaned"
    """所有者も委譲先CLIもいない。記録プロセスを持たない旧形式の記録と、委譲先CLIが実在しない記録が該当する。"""


def resumable_after_release(resolution: SessionResolution, *, include_handoff: bool = False) -> bool:
    """解放済みの記録から、`send_message`で同じ会話を再開できるか。  pyfltr: allow-comment

    照会の表示と継続の判定で同じ条件を使う。
    """
    return resolution.resume_info is not None or (include_handoff and resolution.handoff_info is not None)
