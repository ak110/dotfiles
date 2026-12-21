from __future__ import annotations

import pathlib
from collections.abc import Generator

_BLOCK_BYTES = 256 * 1024


def lines_from_end(path: pathlib.Path) -> Generator[bytes]:
    """改行で終わった行を新しい順に返す。書き込み途中の最終行は返さない。  pyfltr: allow-comment"""
    with path.open("rb", buffering=0) as stream:
        position = stream.seek(0, 2)
        pending = b""
        complete = False
        while position:
            size = min(_BLOCK_BYTES, position)
            position -= size
            stream.seek(position)
            head, *lines = (stream.read(size) + pending).split(b"\n")
            if lines:
                yield from reversed(lines if complete else lines[:-1])
                complete = True
            pending = head
        if complete:
            yield pending
