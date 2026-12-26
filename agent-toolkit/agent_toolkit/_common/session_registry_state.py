from __future__ import annotations

import enum
from typing import TYPE_CHECKING, Any, TypedDict

if TYPE_CHECKING:
    from agent_toolkit._common.session_registry import SessionResolution

TERMINAL_STATUSES = frozenset({"completed", "failed", "interrupted"})


RELEASED_RESUME_KEYS = {"codex": "codex_resume_info", "claude": "claude_resume_info"}
"""CodexとClaudeは旧バージョンの読み手と共有する既存のキーを使う。 pyfltr: allow-comment(判断の理由)"""
RELEASED_INFO_KEYS = ("handoff_info", *RELEASED_RESUME_KEYS.values(), "resume_info")


RELEASED_IDENTITY_KEY = "released_identity"


class ReleasedIdentity(TypedDict):
    cwd: str | None
    processes: list[object]


def released_identity(payload: dict[str, Any]) -> ReleasedIdentity | None:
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


class Resolution(enum.StrEnum):
    TERMINAL = "terminal"
    RUNNING = "running"
    MISSING = "missing"
    UNREADABLE = "unreadable"
    RELEASED = "released"


class Phase(enum.StrEnum):
    """「終わったか」は用途ごとに受け入れる区分が違うため、1つの真偽にまとめない。
    課金の確定・削除・再開は推定の終了で進めると二重の実行や喪失になり、待機と掃除は推定も終了と扱わないと止
    まり続ける。 pyfltr: allow-comment(判断の理由)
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
    OWNER_LOST = "owner_lost"
    ORPHANED = "orphaned"


def resumable_after_release(resolution: SessionResolution, *, include_handoff: bool = False) -> bool:
    return resolution.resume_info is not None or (include_handoff and resolution.handoff_info is not None)
