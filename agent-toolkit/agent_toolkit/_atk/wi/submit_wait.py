from __future__ import annotations

import datetime
import json
import logging
import pathlib
from typing import Any

from agent_toolkit._atk import orchestrator
from agent_toolkit._common import private_directory, state_paths
from agent_toolkit._common.atomic_file import atomic_write

_LOG = logging.getLogger(__name__)


def path(run_id: str) -> pathlib.Path:
    return state_paths.state_dir() / "wi-submit" / "waits" / f"{run_id}.json"


def publish(
    run_id: str,
    submitters: list[str],
    candidate: str,
    usage_limit: orchestrator.UsageLimitState,
    resumes_at: float,
    log_path: pathlib.Path,
) -> None:
    target = path(run_id)
    record = {
        "candidate": candidate,
        "limit_type": usage_limit.limit_type,
        "resumes_at": datetime.datetime.fromtimestamp(resumes_at, datetime.UTC).isoformat(),
        "log_path": str(log_path),
        "submitters": submitters,
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True, mode=private_directory.MODE)
        atomic_write(target, json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as error:
        _LOG.warning("利用上限の解除待ちを記録できない: %s", error)


def clear(run_id: str) -> None:
    try:
        path(run_id).unlink(missing_ok=True)
    except OSError as error:
        _LOG.warning("利用上限の解除待ちの記録を消せない: %s", error)


def project(run_id: str, run: dict[str, Any]) -> dict[str, Any]:
    if run["status"] == "waiting":
        return {**run, "wait": {"reason": "exclusive_lock"}}
    if run["status"] != "running":
        return run
    try:
        wait = json.loads(path(run_id).read_text(encoding="utf-8"))
        if datetime.datetime.fromisoformat(wait["resumes_at"]) > datetime.datetime.now(datetime.UTC):
            wait.pop("submitters", None)
            return {**run, "status": "waiting", "wait": {"reason": "usage_limit", **wait}}
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, KeyError) as error:
        _LOG.warning("利用上限の解除待ちの記録を読めない: %s", error)
    return run
