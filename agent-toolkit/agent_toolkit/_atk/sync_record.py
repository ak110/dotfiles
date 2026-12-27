from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import subprocess
import time
from collections.abc import Generator
from types import EllipsisType
from typing import Any, Literal

from agent_toolkit._atk import git_sync_diagnostics as _diagnostics
from agent_toolkit._atk import git_sync_lock as _lock
from agent_toolkit._common import network_failures, state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt
from agent_toolkit._git import command as _git

Step = Literal["fetch", "send"]
UNRESOLVED = frozenset({"failed", "recovery-required", "retry-pending"})
_shown_reasons: dict[pathlib.Path, str] = {}


def sync_path(notes: pathlib.Path) -> pathlib.Path:
    key = hashlib.sha256(os.fsencode(notes.resolve())).hexdigest()
    return state_paths.state_dir() / "wi-sync" / key


def read(notes: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads(sync_path(notes).with_suffix(".json").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def last_fetch(notes: pathlib.Path) -> float | None:
    value = read(notes).get("last_fetch")
    return value if isinstance(value, (int, float)) else None


def write(
    notes: pathlib.Path,
    state: str,
    *,
    fetched_at: float | None,
    reason: str | None = None,
    step: Step | None = None,
    at: float | None = None,
) -> None:
    value = {
        "state": state,
        "at": time.time() if at is None else at,
        "last_fetch": fetched_at,
        "reason": reason,
        "step": step,
    }
    atomic_write(sync_path(notes).with_suffix(".json"), json.dumps(value))


def fetched(notes: pathlib.Path) -> None:
    _succeeded(notes, "fetch", time.time())


def sent(notes: pathlib.Path) -> None:
    _succeeded(notes, "send", last_fetch(notes))


def failed(
    notes: pathlib.Path,
    step: Step,
    error: Exception,
    *,
    retrying: bool = False,
    known_fetch: float | EllipsisType | None = ...,
) -> str:
    _lock.assert_repo_lock_held(notes)
    if isinstance(error, (_diagnostics.UnsavedChangesError, _diagnostics.RebaseInProgressError)):
        step = "fetch"
    previous = read(notes)
    fetched_at = last_fetch(notes)
    # 通信の間にほかの同期が成功していれば、先に始めた通信の失敗は今の状態を表さない。 pyfltr: allow-comment(判断の理由)
    if step == "fetch" and known_fetch is not ... and fetched_at != known_fetch:
        return str(previous.get("state"))
    if step == "send" and _unsent(notes) == 0:
        if previous.get("state") in UNRESOLVED and previous.get("step") == "fetch":
            return previous["state"]
        write(notes, "synced", fetched_at=fetched_at)
        return "synced"
    state = "retry-pending" if retrying else _failure_state(error)
    write(notes, state, fetched_at=fetched_at, reason=_reason(error), step=step)
    return state


@contextlib.contextmanager
def showing_failure(notes: pathlib.Path, step: Step) -> Generator[None]:
    try:
        yield
    except subprocess.SubprocessError as error:
        failed(notes, step, error)
        _shown_reasons[notes.resolve()] = _reason(error)
        raise


def already_shown(notes: pathlib.Path, reason: str | None) -> bool:
    return reason is not None and _shown_reasons.get(notes.resolve()) == reason


def _succeeded(notes: pathlib.Path, step: Step, fetched_at: float | None) -> None:
    _lock.assert_repo_lock_held(notes)
    previous = read(notes)
    unsent = _unsent(notes)
    # 前のバージョンの記録には失敗した段がないため、未送信が残る間は送信の失敗とみなす。 pyfltr: allow-comment(判断の理由)
    if previous.get("state") in UNRESOLVED and (previous.get("step") or "send") != step and unsent != 0:
        write(
            notes,
            previous["state"],
            fetched_at=fetched_at,
            reason=previous.get("reason"),
            step=previous.get("step"),
            at=previous.get("at"),
        )
    else:
        write(notes, "synced" if unsent == 0 else "pending", fetched_at=fetched_at)


def _unsent(notes: pathlib.Path) -> int | None:
    count = _git.optional_stdout(["rev-list", "--count", "@{u}..HEAD"], notes)
    return int(count) if count and count.strip().isdecimal() else None


def _failure_state(error: Exception) -> str:
    if isinstance(error, (_diagnostics.UnsavedChangesError, _diagnostics.RebaseInProgressError)):
        return "recovery-required"
    if isinstance(error, subprocess.CalledProcessError) and network_failures.is_transient_process_failure(
        error.returncode, _stderr(error)
    ):
        return "retry-pending"
    return "failed"


def _reason(error: Exception) -> str:
    if isinstance(error, _diagnostics.UnsavedChangesError):
        return _diagnostics.UNSAVED_CHANGES_REASON
    if isinstance(error, subprocess.CalledProcessError):
        return diagnostic_excerpt(_stderr(error) or str(error), tail_chars=650, collapse_whitespace=True).strip()
    return str(error)


def _stderr(error: subprocess.CalledProcessError) -> str:
    raw = error.stderr
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw or ""
