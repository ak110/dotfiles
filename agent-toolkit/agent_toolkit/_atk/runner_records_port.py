from __future__ import annotations

import importlib
import pathlib
from contextlib import AbstractContextManager
from typing import Any


def launch_records(state_root: pathlib.Path) -> dict[str, dict[str, Any]]:
    return importlib.import_module("agent_toolkit._agents_server.peer_sessions").launch_records(state_root)


def vacancy(asker: str) -> AbstractContextManager[bool]:
    return importlib.import_module("agent_toolkit._agents_server.admission").vacancy(asker)
