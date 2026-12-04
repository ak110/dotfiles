from __future__ import annotations

import json
import pathlib
from typing import Any

from agent_toolkit._common import state_paths


def directory() -> pathlib.Path:
    return state_paths.state_dir() / "session-review"


def read(path: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"JSONオブジェクトでない: {path}")
    return value
