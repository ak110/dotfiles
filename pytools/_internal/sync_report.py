"""更新のロック外で終わる処理もあるため、同期報告の読み書きを別に直列化し、別の更新の記録を保護する。
`libexec/update_dotfiles.py`はPEP 723スクリプトとして`--no-project`で起動するため、
依存はそのスクリプトで使える`filelock`・`platformdirs`と標準ライブラリに限る。 pyfltr: allow-comment(判断の理由)
"""

import datetime
import functools
import json
import logging
import pathlib
from collections.abc import Callable
from typing import Literal, TypedDict

import filelock
import platformdirs
from agent_toolkit._common import json_file
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt

SCHEMA = 1
REPORT_PATH = pathlib.Path(platformdirs.user_state_dir("agent-toolkit", appauthor=False)) / "sync-report.json"
STDERR_TAIL_MAX_LINES = 20
STDERR_TAIL_MAX_CHARS = 2000

SyncStatus = Literal["running", "succeeded", "failed"]


class FailedStep(TypedDict):
    name: str
    reason: str | None
    detail: str | None


class PostApplyReport(TypedDict):
    updated: int
    skipped: int
    failed: int
    failed_steps: list[FailedStep]
    notices: list[str]


def now_text() -> str:
    return datetime.datetime.now().astimezone().isoformat()


def truncate_tail(text: str) -> str | None:
    return diagnostic_excerpt(text, tail_lines=STDERR_TAIL_MAX_LINES, tail_chars=STDERR_TAIL_MAX_CHARS) or None


def read() -> dict[str, object]:
    return json_file.read_object(REPORT_PATH) or {}


def _serialized[**P](write: Callable[P, None]) -> Callable[P, None]:
    @functools.wraps(write)
    def save(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            with filelock.FileLock(REPORT_PATH.with_suffix(".lock"), timeout=5, preserve_lock_file=True):
                write(*args, **kwargs)
        except OSError as error:
            logging.getLogger(__name__).warning("同期報告を保存できない: %s: %s", REPORT_PATH, error)

    return save


def _write(payload: dict[str, object]) -> None:
    atomic_write(REPORT_PATH, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


@_serialized
def write_start(run_id: str, started_at: str) -> None:
    _write(
        {
            "schema": SCHEMA,
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": None,
            "status": "running",
            "exit_code": None,
            "failed_stage": None,
            "stderr_tail": None,
            "post_apply": None,
        }
    )


def _report_for_update(run_id: str) -> dict[str, object] | None:
    current = read()
    if current.get("run_id") == run_id:
        return current
    if "status" in current or (not current and REPORT_PATH.exists()):
        return None
    return {"schema": SCHEMA, "run_id": run_id}


@_serialized
def write_finish(
    run_id: str,
    *,
    status: SyncStatus,
    exit_code: int,
    failed_stage: str | None,
    stderr_tail: str | None,
    finished_at: str,
    warnings: list[str] | None = None,
) -> None:
    payload = _report_for_update(run_id)
    if payload is None:
        return
    payload.setdefault("post_apply", None)
    payload.update(
        {
            "status": status,
            "exit_code": exit_code,
            "failed_stage": failed_stage,
            "stderr_tail": truncate_tail(stderr_tail) if stderr_tail else None,
            "finished_at": finished_at,
        }
    )
    if warnings:
        payload["warnings"] = warnings
    else:
        payload.pop("warnings", None)
    payload.setdefault("started_at", finished_at)
    _write(payload)


@_serialized
def write_post_apply(run_id: str, post_apply: PostApplyReport) -> None:
    payload = _report_for_update(run_id)
    if payload is None:
        return
    payload["post_apply"] = post_apply
    _write(payload)
