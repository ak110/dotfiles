import json
import pathlib
import typing


def read_object(path: pathlib.Path) -> dict[str, typing.Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None
