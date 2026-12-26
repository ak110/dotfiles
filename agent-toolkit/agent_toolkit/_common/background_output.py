from __future__ import annotations

import pathlib
import re

_OUTPUT_PATH_RE = re.compile(r"Output is being written to:\s*([^\r\n]+?\.output(?![A-Za-z0-9_])|\S+)", re.IGNORECASE)


def output_paths(text: str) -> list[str]:
    paths = [match[1].rstrip(".,;:)") for match in _OUTPUT_PATH_RE.finditer(text)]
    return [path for path in paths if pathlib.PurePosixPath(path).is_absolute() or pathlib.PureWindowsPath(path).is_absolute()]
