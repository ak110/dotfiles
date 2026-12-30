from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

_REPLACE_RETRY_DELAYS = (0.01, 0.02, 0.04, 0.08, 0.16)


def replace_file(source: str | Path, destination: Path, *, before_replace: Callable[[], None] | None = None) -> None:
    for attempt in range(len(_REPLACE_RETRY_DELAYS) + 1):
        if before_replace is not None:
            before_replace()
        try:
            os.replace(source, destination)
            return
        except OSError as error:
            if getattr(error, "winerror", None) not in (5, 32) or attempt == len(_REPLACE_RETRY_DELAYS):
                error.add_note(f"atomic replace source={source} destination={destination}")
                raise
            time.sleep(_REPLACE_RETRY_DELAYS[attempt])


def atomic_write(
    path: Path,
    content: str | bytes,
    *,
    fsync: bool = False,
    mode: int | None = None,
    before_replace: Callable[[], None] | None = None,
) -> None:
    data = content if isinstance(content, bytes) else content.encode("utf-8")
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with contextlib.ExitStack() as descriptors:
            descriptors.callback(os.close, fd)
            handle = os.fdopen(fd, "wb")
            descriptors.pop_all()
            with handle:
                handle.write(data)
                if fsync:
                    handle.flush()
                    os.fsync(handle.fileno())
        if mode is not None and sys.platform != "win32":
            os.chmod(tmp_name, mode)
        if before_replace is None:
            replace_file(tmp_name, path)
        else:
            replace_file(tmp_name, path, before_replace=before_replace)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
