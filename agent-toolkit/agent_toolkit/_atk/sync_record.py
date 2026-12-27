from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import json
import os
import pathlib
import subprocess
import time
from collections.abc import Generator, Mapping
from types import EllipsisType
from typing import Any, Literal

import filelock

from agent_toolkit._atk import git_sync_diagnostics as _diagnostics
from agent_toolkit._common import network_failures, state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import command as _git

Step = Literal["fetch", "send"]
_SEVERITY = ("retry-pending", "failed", "recovery-required")
UNRESOLVED = frozenset(_SEVERITY)
_RECORD_LOCK_SECONDS = 30.0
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
    at: float | None = None,
    next_action: str | None = None,
    failures: Mapping[Step, Mapping[str, Any]] | None = None,
) -> None:
    value = {"state": state, "at": time.time() if at is None else at, "last_fetch": fetched_at, "reason": reason}
    if next_action is not None:
        value["next_action"] = next_action
    if failures is not None:
        value["failures"] = failures
    atomic_write(sync_path(notes).with_suffix(".json"), json.dumps(value))


def fetched(notes: pathlib.Path, *, unless_changed_from: dict[str, Any] | None = None) -> None:
    with _exclusive(notes):
        if unless_changed_from is not None and read(notes) != unless_changed_from:
            return
        failures = _failures(notes)
        failures.pop("fetch", None)
        _save(notes, failures, time.time())


def sent(notes: pathlib.Path, *, at_upstream: bool) -> None:
    with _exclusive(notes):
        failures = _failures(notes)
        failures.pop("send", None)
        if at_upstream:
            failures.pop("fetch", None)
        _save(notes, failures, last_fetch(notes))


def failed(
    notes: pathlib.Path,
    step: Step,
    error: Exception,
    *,
    retrying: bool = False,
    known_fetch: float | EllipsisType | None = ...,
    tip: str = "HEAD",
) -> str:
    with _exclusive(notes):
        failures = _failures(notes)
        # 通信の間にほかの同期が取得を終えていれば、残っているのは送信だけである。 pyfltr: allow-comment(判断の理由)
        if _needs_recovery(error):
            step = "fetch"
        elif step == "fetch" and known_fetch is not ... and last_fetch(notes) != known_fetch:
            step = "send"
        if step == "send" and _unsent(notes, tip) == 0:
            state = "synced"
        else:
            state = "retry-pending" if retrying else _failure_state(error)
            failures[step] = {"state": state, "at": time.time(), "reason": failure_reason(error, notes)}
            if isinstance(error, _diagnostics.UnsavedChangesError):
                failures[step]["next_action"] = error.overlap.next_action(notes)
        _save(notes, failures, last_fetch(notes))
        return state


@contextlib.contextmanager
def showing_failure(notes: pathlib.Path, step: Step) -> Generator[None]:
    try:
        yield
    except (subprocess.SubprocessError, _diagnostics.SharingUndecidedError) as error:
        mark_shown(notes, failure_reason(error, notes))
        with contextlib.suppress(OSError):
            failed(notes, step, error)
        raise


def mark_shown(notes: pathlib.Path, reason: str) -> None:
    _shown_reasons[notes.resolve()] = reason


def already_shown(notes: pathlib.Path, reason: str | None) -> bool:
    return reason is not None and _shown_reasons.get(notes.resolve()) == reason


def _exclusive(notes: pathlib.Path) -> filelock.BaseFileLock:
    # 作業ツリーのロックで守ると、ほかの操作が持ち続ける間、失敗を記録できない。 pyfltr: allow-comment(判断の理由)
    path = sync_path(notes).with_suffix(".record")
    path.parent.mkdir(parents=True, exist_ok=True)
    return filelock.FileLock(path, timeout=_RECORD_LOCK_SECONDS)


def _failures(notes: pathlib.Path) -> dict[Step, dict[str, Any]]:
    record = read(notes)
    failures = record.get("failures")
    if isinstance(failures, dict):
        return failures
    # 前のバージョンは失敗した段を残さないため、未送信が残る間は消えない送信の失敗とみなす。 pyfltr: allow-comment(判断の理由)
    if record.get("state") in UNRESOLVED:
        return {"send": {key: record.get(key) for key in ("state", "at", "reason", "next_action")}}
    return {}


def _save(notes: pathlib.Path, failures: dict[Step, dict[str, Any]], fetched_at: float | None) -> None:
    unsent = _unsent(notes)
    if unsent == 0:
        failures.pop("send", None)
    shown = max(failures.values(), key=lambda item: _SEVERITY.index(item["state"]), default={})
    write(
        notes,
        shown.get("state") or ("synced" if unsent == 0 else "pending"),
        fetched_at=fetched_at,
        reason=shown.get("reason"),
        at=shown.get("at"),
        next_action=shown.get("next_action"),
        failures=failures,
    )


def _unsent(notes: pathlib.Path, tip: str = "HEAD") -> int | None:
    # 通信が保持の期限を使い切った後も記録できるよう、期限を引き継がない。 pyfltr: allow-comment(判断の理由)
    query = functools.partial(_git.query, ["rev-list", "--count", f"@{{u}}..{tip}"], notes, timeout=10)
    try:
        count = contextvars.Context().run(query)
    except OSError, subprocess.SubprocessError:
        return None
    return int(count) if count and count.strip().isdecimal() else None


def _needs_recovery(error: Exception) -> bool:
    return isinstance(error, (_diagnostics.UnsavedChangesError, _diagnostics.RebaseInProgressError, ActionableError))


def _failure_state(error: Exception) -> str:
    if _needs_recovery(error):
        return "recovery-required"
    if isinstance(error, subprocess.CalledProcessError) and network_failures.is_transient_process_failure(
        error.returncode, _stderr(error)
    ):
        return "retry-pending"
    return "failed"


def failure_reason(error: Exception, notes: pathlib.Path) -> str:
    if isinstance(error, _diagnostics.UnsavedChangesError):
        return error.overlap.reason(notes)
    if isinstance(error, subprocess.CalledProcessError):
        return diagnostic_excerpt(_stderr(error) or str(error), tail_chars=650, collapse_whitespace=True).strip()
    if isinstance(error, subprocess.TimeoutExpired):
        return _diagnostics.git_timeout_reason(error)
    return str(error)


def _stderr(error: subprocess.CalledProcessError) -> str:
    raw = error.stderr
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw or ""
