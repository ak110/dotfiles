from __future__ import annotations

import enum
import json
import pathlib
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._common import state_paths


def directory() -> pathlib.Path:
    return state_paths.state_dir() / "session-review"


def read(path: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"JSONオブジェクトでない: {path}")
    return value


type PendingHost = Literal["claude", "codex", "opencode"]


class PendingTarget(TypedDict):
    generation: str
    key: str
    host: PendingHost
    session_id: str
    failure_key: NotRequired[str | None]
    failure_unreported: NotRequired[bool]
    failure_version: NotRequired[str | None]
    review_batch: NotRequired[bool]
    transcript_path: NotRequired[str | None]
    lane_parent_session_id: NotRequired[str]
    target_repo: NotRequired[str | None]
    cwd: NotRequired[str | None]
    started_at: NotRequired[str]
    updated_at: NotRequired[str]


class PreparedIdentity(TypedDict):
    host: str
    session_id: str
    generation: str | None


class Completion(TypedDict):
    session_id: str
    pending_count: int


class RecordedRange(TypedDict):
    path: str
    through_line: int
    after_line: int
    digest: str


class CollectedScope(TypedDict):
    version: Literal[1]
    records: dict[str, RecordedRange]
    transferred: NotRequired[dict[str, Any]]


class BatchStatus(enum.StrEnum):
    RUNNING = "running"
    USAGE_LIMIT_PAUSED = "usage-limit-paused"
    FAILED = "failed"
    COMPLETED = "completed"
    RESOLVED = "resolved"


class ActiveBatch(TypedDict):
    status: BatchStatus
    run_id: str
    targets: list[PendingTarget]
    prepared: NotRequired[list[dict[str, Any]]]
    analysis_succeeded: NotRequired[bool]
    report_synced: NotRequired[bool]
    error: NotRequired[str | None]
    usage_resume_at: NotRequired[float | None]
    failure_version: NotRequired[str | None]
    exit_code: NotRequired[int | None]
    failure_source: NotRequired[dict[str, Any]]
    failure_diagnostics: NotRequired[dict[str, Any]]
    report_steps: NotRequired[list[dict[str, Any]]]
