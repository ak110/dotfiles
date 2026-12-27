from __future__ import annotations

import contextlib
import errno
import os
import pathlib
import sys
import time
import typing

from agent_toolkit._atk import outcome
from agent_toolkit._atk.managed_temp import paths
from agent_toolkit._common import file_lock

if sys.platform == "win32":
    import _winapi

    _FILE_ADD_FILE = 2
    _FILE_SHARE_READ_DELETE = 1 | 4
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
else:
    import fcntl

# 2026-12-27に2台で測った1日1回の掃引は55秒と491秒だった。 pyfltr: allow-comment(判断の理由)
_WAIT_SECONDS = 600.0
_WAIT_INTERVAL_SECONDS = 0.5


@contextlib.contextmanager
def _directory_lock(root: pathlib.Path) -> typing.Generator[bool]:
    if sys.platform == "win32":
        try:
            handle = _winapi.CreateFile(
                str(root), _FILE_ADD_FILE, _FILE_SHARE_READ_DELETE, 0, _winapi.OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS, 0
            )
        except OSError as error:
            if error.winerror != 32:  # ERROR_SHARING_VIOLATION pyfltr: allow-comment(外部制約)
                raise
            yield False
            return
        try:
            yield True
        finally:
            _winapi.CloseHandle(handle)
    else:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
        finally:
            os.close(fd)


@contextlib.contextmanager
def sweep_access(temp_root: pathlib.Path, state_root: pathlib.Path) -> typing.Generator[bool]:
    path = persistent_lock_path(state_root)
    with contextlib.ExitStack() as stack:
        try:
            handle = path.open("r+b")
        except FileNotFoundError:
            if not stack.enter_context(_directory_lock(temp_root)):
                yield False
                return
            try:
                paths.prepare_sweep_directory(state_root)
                handle = path.open("a+b")
            except OSError as error:
                if error.errno != errno.ENOSPC:
                    raise
                try:
                    handle = path.open("r+b")
                except FileNotFoundError:
                    yield True
                    return
        with handle:
            try:
                file_lock.acquire_lock(handle, blocking=False)
            except OSError as error:
                if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                yield False
                return
            try:
                yield True
            finally:
                file_lock.release_lock(handle)


@contextlib.contextmanager
def wait_sweep_access(temp_root: pathlib.Path, state_root: pathlib.Path) -> typing.Generator[bool]:
    deadline = time.monotonic() + _WAIT_SECONDS
    announced = False
    while True:
        with sweep_access(temp_root, state_root) as locked:
            if locked or time.monotonic() >= deadline:
                yield locked
                return
        if not announced:
            announced = True
            print(
                f"{outcome.INFO_PREFIX}managed-tempの掃引中。終了を最長{_WAIT_SECONDS:.0f}秒待つ", file=sys.stderr, flush=True
            )
        time.sleep(_WAIT_INTERVAL_SECONDS)


def persistent_lock_path(state_root: pathlib.Path) -> pathlib.Path:
    # 旧形式のプロセスと同じロックで排他するため、保存場所を変えない。 pyfltr: allow-comment(判断の理由)
    return state_root / ".sweep/pressure.lock"
