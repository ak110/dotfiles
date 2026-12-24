from __future__ import annotations

import contextlib
import pathlib
import time

from agent_toolkit._common.atomic_file import atomic_write


def claim(record: pathlib.Path, *, interval_seconds: float, now: float | None = None) -> bool:
    """同時に終了した複数のプロセスがそろって処理しないよう、処理の前に記録する。 pyfltr: allow-comment(判断の理由)"""
    current = time.time() if now is None else now
    try:
        last = float(record.read_text(encoding="ascii"))
    except OSError, ValueError:
        last = None
    if last is not None and 0 <= current - last < interval_seconds:
        return False
    with contextlib.suppress(OSError):
        record.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(record, f"{current!r}\n")
    return True
