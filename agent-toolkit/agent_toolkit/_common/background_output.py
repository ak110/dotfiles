from __future__ import annotations

import pathlib
import re

_OUTPUT_PATH_RE = re.compile(r"Output is being written to:\s*(/\S+)", re.IGNORECASE)


def output_paths(text: str) -> list[str]:
    paths: list[str] = []
    for match in _OUTPUT_PATH_RE.finditer(text):
        path = match.group(1).rstrip(".,;:)")
        if pathlib.PurePath(path).is_absolute():
            paths.append(path)
    return paths
