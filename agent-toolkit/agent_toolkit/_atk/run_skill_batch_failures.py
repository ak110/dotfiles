from __future__ import annotations

import logging
import pathlib
from collections.abc import Mapping
from typing import Any, TypedDict
lazy import datetime
lazy import hashlib
lazy import json
lazy import re
lazy import subprocess
lazy import uuid
lazy from collections.abc import Callable

from agent_toolkit._common import plugin_manifest
lazy from agent_toolkit._atk import (
    run_skill_batch_evidence,
    run_skill_batch_lines,
)
lazy from agent_toolkit._atk.wi import add, frontmatter, layout, sync
lazy from agent_toolkit._atk.wi.constants import (
    WI_STATE_ADOPTED,
    WI_STATE_HOLD,
    WI_STATE_INBOX,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
    WI_TYPE_AWI,
)
lazy from agent_toolkit._common import (
    private_notes,
    session_review,
    session_review_lines,
    session_review_storage,
)
lazy from agent_toolkit._git import command as git_command

_LOG = logging.getLogger(__name__)
PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]
FAILURE_SOURCE = "session-review"
_ACTIVE_FAILURE_STATES = frozenset({WI_STATE_INBOX, WI_STATE_PROCESSING, WI_STATE_HOLD})


def failure_entry(failure_key: str, states: frozenset[str]) -> tuple[pathlib.Path, dict[str, Any]] | None:
    root = private_notes.default_private_notes()
    for path in layout.iter_entry_paths(root):
        if path.is_file():
            parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
            if parsed is not None:
                data, _body = parsed
                if (
                    data.get("type") == WI_TYPE_AWI
                    and data.get("session_review_failure_key") == failure_key
                    and data.get("state") in states
                ):
                    return path, data
    return None


def failure_blocks(key: str, *, same_version: bool) -> bool:
    if failure_entry(key, _ACTIVE_FAILURE_STATES) is not None:
        return True
    if failure_entry(key, frozenset({WI_STATE_ADOPTED, WI_STATE_REJECTED})) is not None:
        session_review.failure_reported(key, reported=False)
        return False
    return same_version


def target_blocked(target: session_review_storage.PendingTarget) -> bool:
    key = target.get("failure_key")
    if not isinstance(key, str) or not key:
        return False
    version = run_skill_batch_evidence.plugin_version(PLUGIN_ROOT)
    failed_version = session_review.failure_version(target, version)
    return failure_blocks(key, same_version=failed_version == version)


def lines_blocked() -> bool:
    failure = session_review_lines.load().get("failure")
    if failure is None:
        return False
    version = run_skill_batch_evidence.plugin_version(PLUGIN_ROOT)
    return failure_blocks(failure["key"], same_version=failure["version"] == version)


def unreported_lines_failure() -> str | None:
    failure = session_review_lines.load().get("failure")
    return failure["key"] if failure is not None and not failure["reported"] else None


def lines_due(*, now: float) -> bool:
    return unreported_lines_failure() is not None or run_skill_batch_lines.due(now=now) and not lines_blocked()


def plugin_repository() -> str:
    return plugin_manifest.required_text(PLUGIN_ROOT, "repository")


class FailureDiagnostics(TypedDict, total=False):
    report_sync: dict[str, Any]
    interruptions: list[run_skill_batch_evidence.Interruption]


def fail_batch(
    manifest: Mapping[str, Any],
    path: pathlib.Path,
    reason: str,
    *,
    exit_code: int | None = None,
    diagnostics: FailureDiagnostics | None = None,
) -> None:
    signature: list[Any] = [reason.split(":", 1)[0]]
    if signature[0].startswith("run-skill-exit-"):
        signature.append(sorted(item["key"] for item in manifest["targets"]))
    else:
        normalized = re.sub(r"[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", "<run-id>", reason)
        normalized = re.sub(r"\d{4}-\d\d-\d\dT[0-9:.+-]+Z?", "<timestamp>", normalized)
        signature.append(normalized)
    failure_key = hashlib.sha256(json.dumps(signature, ensure_ascii=False).encode()).hexdigest()
    writer = session_review.BatchWriter(path)
    version = run_skill_batch_evidence.plugin_version(PLUGIN_ROOT)
    failed_batch = writer.fail(
        failure_key,
        reason,
        version=version,
        source=dict(run_skill_batch_evidence.plugin_source(PLUGIN_ROOT, version)),
        exit_code=exit_code,
        diagnostics=dict(diagnostics) if diagnostics is not None else None,
    )
    sync_diagnostic = (failed_batch.get("failure_diagnostics") or {}).get("report_sync", {})
    defer_push = sync_diagnostic.get("reason") in {
        "報告の回復を保留",
        "報告の回復に失敗",
        "報告用UWIのcommitがリモートへ未到達",
    }
    saved = save_failure_report(
        failure_key,
        lambda: run_skill_batch_evidence.failure_message(failure_key, reason, dict(failed_batch), plugin_repository()),
        defer_push=defer_push,
    )
    writer.report_failure(synced=saved)


def save_failure_report(failure_key: str, message: Callable[[], str], *, defer_push: bool = False) -> bool:
    existing = failure_entry(failure_key, _ACTIVE_FAILURE_STATES)
    saved = False
    if existing is not None:
        report_path, _data = existing
        try:
            notes = private_notes.default_private_notes()
            with sync.repo_lock(notes, timeout=30):
                relative = report_path.relative_to(notes).as_posix()
                if defer_push:
                    return git_command.optional_stdout(["show", f"@{{u}}:{relative}"], notes) is not None
                sync.commit_and_push(notes, "chore: 振り返りの失敗報告を同期", [relative])
            saved = True
        except OSError, ValueError, RuntimeError, subprocess.SubprocessError:
            _LOG.exception("既存の失敗報告を同期できない。Git同期の診断を直してから次回の起動で再同期する: %s", report_path)
    elif session_review.failure_reported(failure_key):
        saved = True
    else:
        try:
            add.add_entries(
                private_notes.default_private_notes(),
                messages=[message()],
                target_repo=plugin_repository(),
                source=FAILURE_SOURCE,
                now=datetime.datetime.now(datetime.UTC),
                storage=sync.Storage(local_only=defer_push),
            )
            saved = not defer_push
        except OSError, ValueError, subprocess.SubprocessError:
            _LOG.exception("振り返りの失敗報告を保存できない。WI保存先を直してから次回の起動で再試行する: %s", failure_key)
            saved = False
    if saved:
        session_review.failure_reported(failure_key, reported=True)
    return saved


def fail_preparation(
    runs: pathlib.Path, target_repo: str, failed: list[tuple[session_review_storage.PendingTarget, str]]
) -> None:
    run_id = uuid.uuid4().hex
    path = runs / f"{run_id}.json"
    initial: session_review_storage.BatchInput = {
        "run_id": run_id,
        "manifest_path": str(path),
        "status": "running",
        "started_at": session_review.timestamp(),
        "targets": [target for target, _ in failed],
        "target_repo": target_repo,
        "prepared": [],
    }
    manifest = dict(initial)
    session_review.BatchWriter(path).create(initial)
    fail_batch(manifest, path, "prepare-or-state: " + "; ".join(reason for _, reason in failed))
