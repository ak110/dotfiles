"""記録のプロセス識別子（`<pid>:<開始時刻>`）は書いたプロセスの名前空間での値で、別の名前空間の`/proc`では確かめ
られない。
2026-12-10、別の名前空間で動いた`update-dotfiles`の起動確認が、生きている常駐を終了と判定して受付を上書きした。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import hashlib
import os
import pathlib
from threading import Lock

if os.name != "nt":
    import fcntl

_DIRECTORY_NAME = "alive"
_directories: set[pathlib.Path] = set()
_directories_lock = Lock()


def marker(directory: pathlib.Path, identity: str) -> pathlib.Path:
    return directory / _DIRECTORY_NAME / f"{hashlib.sha256(identity.encode('utf-8')).hexdigest()}.lock"


def register(directory: pathlib.Path) -> None:
    with _directories_lock:
        _directories.add(directory)


def held(identity: object) -> bool:
    if os.name == "nt" or not isinstance(identity, str) or not identity:
        return False
    with _directories_lock:
        directories = tuple(_directories)
    return _held_in(directories, identity)


def held_in_namespace(directory: pathlib.Path, identity: str) -> bool:
    return os.name != "nt" and _held_in((directory,), identity, strict=True)


def owner_held(state_root: pathlib.Path, pid: int, start_id: str | None) -> bool:
    if os.name == "nt" or not isinstance(start_id, str) or not start_id.startswith("linux:"):
        return False
    return _held_in(service_directories(state_root), f"{pid}:{start_id.rsplit(':', 1)[-1]}")


def service_directories(state_root: pathlib.Path) -> tuple[pathlib.Path, ...]:
    try:
        return tuple(path for path in (state_root / "services").iterdir() if path.name.startswith("agents-server"))
    except FileNotFoundError:
        return ()


def _held_in(directories: tuple[pathlib.Path, ...], identity: str, *, strict: bool = False) -> bool:
    for directory in directories:
        try:
            handle = marker(directory, identity).open("rb")
        except FileNotFoundError:
            continue
        except OSError:
            if strict:
                raise
            continue
        with handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            except OSError:
                if strict:
                    raise
                continue
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return False
