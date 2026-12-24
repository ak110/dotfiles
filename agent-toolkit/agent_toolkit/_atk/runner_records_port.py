from __future__ import annotations

import importlib
import pathlib
from typing import Any


def launch_records(state_root: pathlib.Path) -> dict[str, dict[str, Any]]:
    return importlib.import_module("agent_toolkit._agents_server.peer_sessions").launch_records(state_root)
