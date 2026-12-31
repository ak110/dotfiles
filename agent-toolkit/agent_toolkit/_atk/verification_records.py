from __future__ import annotations

import json
import pathlib


def problem(path: pathlib.Path, candidate: str) -> str:
    expected = {
        **{"git_head": candidate, "git_status": [], "child_exit_code": 0, "wrapper_exit_code": 0},
        **{"timed_out": False, "signal": None, "failure": None},
    }
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError("JSONのオブジェクトではない")
    except (OSError, ValueError) as error:
        return str(error)
    return "、".join(
        f"{key}は{record.get(key, 'なし')}（要る値: {value}）"
        for key, value in expected.items()
        if key not in record or record[key] != value
    )
