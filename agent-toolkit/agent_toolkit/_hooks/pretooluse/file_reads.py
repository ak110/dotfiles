from __future__ import annotations

import io
import pathlib

_SIZE_LIMIT = 10 << 20


def read_regular_file(path: pathlib.Path, limit: int = _SIZE_LIMIT) -> bytes | None:
    # `/proc`などは大きさを0と返すため、大きさを見ずに、読む量で止める。 pyfltr: allow-comment(外部制約)
    try:
        if not path.is_file():
            return None
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
    except OSError, ValueError:
        return None
    return data if len(data) <= limit else None


def read_regular_text(path: pathlib.Path, limit: int = _SIZE_LIMIT, *, errors: str = "strict") -> str | None:
    raw = read_regular_file(path, limit)
    if raw is None:
        return None
    try:
        return io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8", errors=errors).read()
    except UnicodeError:
        return None
