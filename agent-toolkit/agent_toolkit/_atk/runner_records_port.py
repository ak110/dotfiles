from __future__ import annotations

import datetime
import importlib
import pathlib
from contextlib import AbstractContextManager
from typing import Any


def launch_records(
    state_root: pathlib.Path,
    *,
    lanes: set[str] | None = None,
    legacy: set[str] | None = None,
    worktree: pathlib.Path | None = None,
    since: datetime.datetime | None = None,
) -> dict[str, dict[str, Any]]:
    return importlib.import_module("agent_toolkit._agents_server.peer_sessions").launch_records(
        state_root, lanes=lanes, legacy=legacy, worktree=worktree, since=since
    )


def vacancy(asker: str) -> AbstractContextManager[bool]:
    return importlib.import_module("agent_toolkit._agents_server.admission").vacancy(asker)


def refused_starts(asker: str) -> list[tuple[str, str]]:
    return importlib.import_module("agent_toolkit._agents_server.admission").refused_starts(asker)


def forget_declined_starts(asker: str) -> None:
    importlib.import_module("agent_toolkit._agents_server.admission").forget_declined_starts(asker)
