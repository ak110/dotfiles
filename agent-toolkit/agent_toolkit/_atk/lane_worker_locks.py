"""このファイルの有無を、取得後にロックの実体を照合するバージョンかどうかの判定に使う。
改名や移動をする時は`_CHECKS_IDENTITY`も合わせて直す。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import re
from collections.abc import Generator

from agent_toolkit._atk import lane_records, running_versions
from agent_toolkit._common import state_paths, unused_locks
from agent_toolkit._common.process_identity import recorded_processes

_CHECKS_IDENTITY = pathlib.PurePath("agent_toolkit", "_atk", "lane_worker_locks.py")
_LOCK = re.compile(r"[0-9a-f]{32}\.lock")


def _directory() -> pathlib.Path:
    return state_paths.state_dir() / "lane-workers"


def reservation(record_path: pathlib.Path) -> pathlib.Path:
    return _directory() / f"{hashlib.sha256(str(record_path).encode()).hexdigest()[:32]}.json"


@contextlib.contextmanager
def locked(path: pathlib.Path) -> Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(".lock")
    with unused_locks.locked(lock):
        os.utime(lock)
        yield


def sweep(cutoff: float) -> None:
    root = _directory()
    if root.is_symlink() or root.is_junction() or not root.is_dir():
        return
    locks = [lock for lock in root.glob("*.lock") if _LOCK.fullmatch(lock.name) and _expired(lock, cutoff)]
    # 照合しない旧バージョンは、開いてから取得するまでに消されたロックでも排他を得たとみなす。
    # 新しいバージョンが作り直したロックと同時に入れるため、動いている間は消さない。 pyfltr: allow-comment(判断の理由)
    if not locks or not running_versions.all_support(lambda _version, plugin: (plugin / _CHECKS_IDENTITY).is_file()):
        return
    for lock in locks:
        with contextlib.suppress(OSError):
            unused_locks.remove_if_unused(lock, unused=lambda lock=lock: _release_finished(lock, cutoff))


def _expired(path: pathlib.Path, cutoff: float) -> bool:
    try:
        return path.stat().st_mtime < cutoff
    except FileNotFoundError:
        return False


def _release_finished(lock: pathlib.Path, cutoff: float) -> bool:
    path = lock.with_suffix(".json")
    if not _expired(lock, cutoff) or any(reservation(record) == path for record in lane_records.lanes_root().glob("*/*.json")):
        return False
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except ValueError:
        held = None
    if isinstance(held, dict) and any(process.exists() for process in recorded_processes(held)):
        return False
    path.unlink()
    return True
