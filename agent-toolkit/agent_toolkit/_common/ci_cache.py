from __future__ import annotations

import contextlib
from collections.abc import Generator

import filelock

from agent_toolkit._common import state_paths


def sweep_lock() -> filelock.ReadWriteLock:
    path = state_paths.lock_dir() / "ci-cache.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    return filelock.ReadWriteLock(path, timeout=60, is_singleton=False)


@contextlib.contextmanager
def in_use() -> Generator[None]:
    with sweep_lock().acquire_read():
        yield
