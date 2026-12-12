from __future__ import annotations

import contextlib
import hashlib
import json
import socket
import time
from collections.abc import Callable
from pathlib import Path

from agent_toolkit._common import file_lock, state_paths, usage_settings
from agent_toolkit._common.atomic_file import atomic_write

type Catalog = dict[str, list[str] | None]

_MAX_AGE = 3600


def state_dir() -> Path:
    return state_paths.state_dir()


def scope(engine: str, connection: str = "subscription", reference: str = "") -> str:
    try:
        profile = usage_settings.read_metadata(engine)
    except OSError, ValueError:
        profile = {}
    # プロバイダー名やキーをファイル名・除外記録に残さない。 pyfltr: allow-comment
    identity = [
        socket.gethostname(),
        usage_settings.context_id(),
        profile.get("account_key"),
        profile.get("account"),
        profile.get("billing_account"),
        connection,
        reference,
    ]
    return engine + "-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _path(engine: str) -> Path:
    if engine in {"codex", "agy"}:
        engine = scope(engine)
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


def save(engine: str, models: Catalog, *, started: float) -> None:
    from agent_toolkit._common import unavailable_candidates

    path = _path(engine)
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        atomic_write(path, json.dumps({"fetched_at": time.time(), "models": models}))
        unavailable_candidates.confirm_models(path.stem, models, started)


def get(engine: str, fetch: Callable[[], Catalog]) -> Catalog:
    if engine in {"codex", "agy"}:
        engine = scope(engine)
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
            started = time.time()
            current = fetch()
            if not current:
                raise ValueError("モデル一覧が空です")
            save(engine, current, started=started)
            return current
        finally:
            file_lock.release_lock(lock)
