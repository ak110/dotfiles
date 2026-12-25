from __future__ import annotations

import json
import pathlib
from typing import Any

from agent_toolkit._common import json_file, state_paths
from agent_toolkit._common.process_identity import ProcessIdentity
lazy from agent_toolkit._common import agents_db

NAME = "state.json"
HEARTBEAT = "runner.json"


def supervisor_directory(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return (state_root or state_paths.state_dir()) / "process-loop" / "supervisor"


def supervisor_of(state: dict[str, Any] | None) -> str | None:
    supervisor = None if state is None else state.get("supervisor_id")
    return supervisor if isinstance(supervisor, str) and supervisor else None


def read(directory: pathlib.Path) -> dict[str, Any] | None:
    try:
        return read_strict(directory)
    except OSError, ValueError:
        return None


def read_strict(directory: pathlib.Path) -> dict[str, Any] | None:
    try:
        value = json.loads((directory / NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"{NAME}の形式が違う")
    return value


def current(directory: pathlib.Path, session_id: str | None) -> dict[str, Any] | None:
    state = read(directory)
    if not session_id or state is None or (orchestrator := state.get("orchestrator")) is None:
        return None
    if orchestrator == session_id:
        return state
    if agents_db.is_agent_id(orchestrator) and agents_db.seat(session_id, directory.parent.parent) == orchestrator:
        return state
    return None


def read_heartbeat(directory: pathlib.Path) -> dict[str, Any] | None:
    return json_file.read_object(directory / HEARTBEAT)


def is_running(directory: pathlib.Path) -> bool:
    process = (read_heartbeat(directory) or {}).get("process")
    try:
        return ProcessIdentity.parse(process).exists()
    except ValueError:
        return False


def supervisor_state() -> tuple[str | None, bool]:
    directory = supervisor_directory()
    return supervisor_of(read(directory)), is_running(directory)
