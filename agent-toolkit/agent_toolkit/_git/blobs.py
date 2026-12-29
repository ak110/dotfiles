from __future__ import annotations

import pathlib
from collections.abc import Sequence

from agent_toolkit._git import command


def read(repo: pathlib.Path, names: Sequence[str]) -> list[str | None]:
    if not names:
        return []
    data = command.run(["cat-file", "--batch"], repo, check=True, capture_output=True, input="\n".join(names).encode()).stdout
    texts: list[str | None] = []
    for _name in names:
        header, _, data = data.partition(b"\n")
        fields = header.split()
        if len(fields) != 3 or not fields[2].isdigit():
            texts.append(None)
            continue
        size = int(fields[2])
        texts.append(data[:size].decode("utf-8", errors="replace"))
        data = data[size + 1 :]
    return texts
