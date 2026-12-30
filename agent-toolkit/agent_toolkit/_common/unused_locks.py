from __future__ import annotations

import contextlib
import os
import pathlib
from collections.abc import Callable, Generator

from agent_toolkit._common import file_lock


@contextlib.contextmanager
def locked(path: pathlib.Path, *, deadline: float | None = None) -> Generator[None]:
    """開いてから取得するまでに掃引が消した実体を使うと、同名の新しいロックと同時に入れる。
    pyfltr: allow-comment(判断の理由)
    """
    for _attempt in range(20):
        with path.open("a+b") as stream:
            if deadline is None:
                file_lock.acquire_lock(stream)
            else:
                file_lock.acquire_until(stream, deadline, target=str(path))
            try:
                if file_lock.still_at(stream, path):
                    yield
                    return
            finally:
                file_lock.release_lock(stream)
    raise OSError(f"ロック取得中にファイルの置換が続いた: {path}")


def remove_if_unused(lock: pathlib.Path, *, unused: Callable[[], bool]) -> bool:
    if lock.is_symlink() or not lock.is_file():
        return False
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
            if not file_lock.still_at(stream, lock) or not unused():
                return False
            if os.name != "nt":
                lock.unlink()
                return True
        finally:
            file_lock.release_lock(stream)
    # Windowsは他者が開いた場合、削除が共有違反で失敗する。 pyfltr: allow-comment(外部制約)
    lock.unlink()
    return True
