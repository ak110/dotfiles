from __future__ import annotations

import enum
import json
import pathlib
from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._common import atomic_file, session_launchers, state_paths
from agent_toolkit._common.process_identity import ProcessPayload


def key(host: str, session_id: str) -> str:
    if host not in {"claude", "codex", "agy", "opencode"} or session_launchers.valid_launcher(session_id) is None:
        raise ValueError("振り返り対象のホストまたは会話IDが不正")
    return f"{host}-{session_id}"


def write(path: pathlib.Path, value: Mapping[str, object]) -> None:
    atomic_file.atomic_write(path, json.dumps(value, ensure_ascii=False) + "\n")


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


class BatchStatus(enum.StrEnum):
    RUNNING = "running"
    USAGE_LIMIT_PAUSED = "usage-limit-paused"
    FAILED = "failed"
    COMPLETED = "completed"
    RESOLVED = "resolved"


class _BatchFields(TypedDict):
    run_id: str
    targets: list[PendingTarget]
    manifest_path: NotRequired[str]
    prepared: NotRequired[list[dict[str, Any]]]
    started_at: NotRequired[str]
    target_repo: NotRequired[str]
    report_notes: NotRequired[str]
    hostname: NotRequired[str]
    launcher: NotRequired[Mapping[str, object] | None]
    launch_id: NotRequired[str | None]
    line_ids: NotRequired[list[str]]


class BatchInput(_BatchFields):
    status: NotRequired[Literal["running"]]


class _BatchRecord(_BatchFields):
    analysis_succeeded: NotRequired[bool]
    report_synced: NotRequired[bool]
    error: NotRequired[str | None]
    usage_resume_at: NotRequired[float | None]
    failure_version: NotRequired[str | None]
    exit_code: NotRequired[int | None]
    failure_source: NotRequired[dict[str, Any]]
    failure_diagnostics: NotRequired[dict[str, Any]]
    report_steps: NotRequired[list[dict[str, Any]]]
    failure_key: NotRequired[str | None]
    report_committed: NotRequired[bool]
    interrupted_retry: NotRequired[bool]
    processes: NotRequired[list[ProcessPayload]]
    process_identities: NotRequired[list[ProcessPayload]]


class ActiveBatch(_BatchRecord):
    status: BatchStatus


class SavedBatch(_BatchRecord):
    status: Literal["running", "usage-limit-paused", "failed", "completed", "resolved"]


class FailureUpdate(TypedDict):
    status: Literal[BatchStatus.FAILED]
    failure_key: str
    error: str
    failure_version: str | None
    exit_code: int | None


class PauseUpdate(TypedDict):
    status: Literal[BatchStatus.USAGE_LIMIT_PAUSED]
    usage_resume_at: float
    exit_code: int
