from __future__ import annotations

import datetime
import json
import logging
import os
import pathlib
from typing import Any

from agent_toolkit._common import delegated_session, private_directory, state_paths
from agent_toolkit._common.atomic_file import atomic_write

_LOG = logging.getLogger(__name__)


def path(run_id: str) -> pathlib.Path:
    return state_paths.state_dir() / "wi-submit" / "waits" / f"{run_id}.json"


def publish(
    run_id: str,
    wait_id: str,
    submitters: list[str],
    resumes_at: float,
) -> None:
    target = path(run_id)
    record = {
        "id": wait_id,
        "resumes_at": datetime.datetime.fromtimestamp(resumes_at, datetime.UTC).isoformat(),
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


def tag_submitter(receipt: dict[str, Any]) -> None:
    if session_id := delegated_session.current_conversation_session_id(os.environ):
        receipt["submitter_session"] = session_id
