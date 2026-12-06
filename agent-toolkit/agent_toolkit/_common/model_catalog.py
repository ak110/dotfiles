from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Callable
from pathlib import Path

from agent_toolkit._common import file_lock, state_paths
from agent_toolkit._common.atomic_file import atomic_write

type Catalog = dict[str, list[str] | None]

_MAX_AGE = 3600


def state_dir() -> Path:
    return state_paths.state_dir()


def _path(engine: str) -> Path:
    return state_dir() / "model-catalog" / f"{engine}.json"


def cached(engine: str) -> Catalog | None:
    try:
        payload = json.loads(_path(engine).read_text(encoding="utf-8"))
        age = time.time() - payload["fetched_at"]
        models = payload["models"]
        if (
            0 <= age < _MAX_AGE
            and isinstance(models, dict)
            and models
            and all(
                isinstance(name, str)
                and (levels is None or isinstance(levels, list) and all(isinstance(level, str) for level in levels))
                for name, levels in models.items()
            )
        ):
            return models
    except OSError, ValueError, KeyError, TypeError:
        pass
    return None


def get(engine: str, fetch: Callable[[], Catalog]) -> Catalog:
    current = cached(engine)
    if current is not None:
        return current
    path = _path(engine)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as lock:
        file_lock.acquire_lock(lock)
        try:
            current = cached(engine)
            if current is not None:
                return current
            current = fetch()
            if not current:
                raise ValueError("モデル一覧が空です")
            with contextlib.suppress(OSError):
                atomic_write(path, json.dumps({"fetched_at": time.time(), "models": current}))
            return current
        finally:
            file_lock.release_lock(lock)
