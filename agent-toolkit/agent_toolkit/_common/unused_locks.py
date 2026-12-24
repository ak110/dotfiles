"""使用中のロックは取得できないため残す。
POSIXは取得したまま消し、同じパスを待つ主体が消えたinodeを掴む区間を作らない。
Windowsは開いているファイルを消せないため、解放して閉じた後に消す。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import os
import pathlib
import shutil
from collections.abc import Callable

from agent_toolkit._common import file_lock


def remove_if_unused(lock: pathlib.Path, *, unused: Callable[[], bool], target: pathlib.Path | None = None) -> bool:
    removed = target if target is not None else lock
    try:
        stream = lock.open("r+b")
    except FileNotFoundError:
        return False
    with stream:
        try:
            file_lock.acquire_lock(stream, blocking=False)
        except OSError:
            return False
        try:
            if not unused():
                return False
            if os.name != "nt":
                _remove(removed)
                return True
        finally:
            file_lock.release_lock(stream)
    _remove(removed)
    return True


def _remove(path: pathlib.Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)
