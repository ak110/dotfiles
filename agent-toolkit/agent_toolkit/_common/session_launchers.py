from __future__ import annotations

import json
import os
import pathlib
import re
import typing

lazy from agent_toolkit._common import agents_db, state_paths

LAUNCHER_KEY = "launcher_session_id"
SUPERVISOR_LABEL = "オーケストレーター"

_SESSION_ID_PATTERN = re.compile(r"[0-9A-Za-z_-]+")


def registry_directory(state_root: pathlib.Path) -> pathlib.Path:
    return state_root / "agents-server" / "sessions"


def valid_launcher(value: object) -> str | None:
    return value if isinstance(value, str) and _SESSION_ID_PATTERN.fullmatch(value) else None


def read_launcher(path: pathlib.Path, *, load: typing.Callable[[pathlib.Path], typing.Any] | None = None) -> str | None:
    try:
        payload: typing.Any = json.loads(path.read_text(encoding="utf-8")) if load is None else load(path)
    except OSError, UnicodeError, json.JSONDecodeError:
        return None
    return valid_launcher(payload.get(LAUNCHER_KEY)) if isinstance(payload, dict) else None


def launcher_of(session_id: str, *, state_root: pathlib.Path | None = None) -> str | None:
    root = state_paths.state_dir() if state_root is None else state_root
    if _SESSION_ID_PATTERN.fullmatch(session_id):
        launcher = read_launcher(registry_directory(root) / f"{session_id}.json")
        if launcher is not None:
            return launcher
    if (agent_id := agents_db.seat(session_id, root)) is None or not agents_db.exists(root):
        return None
    with agents_db.connect(root) as connection:
        selected = agents_db.agent(connection, agent_id)
        return None if selected is None else valid_launcher(selected["launcher"])


def launcher_reader(
    state_root: pathlib.Path | None, *, launched: list[agents_db.Launched] | None = None
) -> typing.Callable[[str], str | None]:
    if state_root is None:
        return lambda _session_id: None
    if launched is None:
        launched = agents_db.launched(state_root)
    runner = {conversation: agent.launcher for agent in launched for conversation in agent.conversations}
    directory = registry_directory(state_root)
    try:
        with os.scandir(directory) as entries:
            names = {entry.name for entry in entries}
    except OSError:
        names = set()

    def read(session_id: str) -> str | None:
        name = f"{session_id}.json"
        recorded = read_launcher(directory / name) if _SESSION_ID_PATTERN.fullmatch(session_id) and name in names else None
        return recorded or valid_launcher(runner.get(session_id))

    return read
