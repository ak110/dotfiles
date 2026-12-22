"""スーパーバイザーの記録（`state.json`・`runner.json`）の読み取りと、今のオーケストレーターかの判定。  pyfltr: allow-comment

書くのはスーパーバイザーだけで、他の部品（CLI・画面）は読むだけにする。
読み手と判定をここに1つにまとめ、記録の形を変えたときに読み手ごとの解釈がずれないようにする。
"""

from __future__ import annotations

import json
import pathlib
from typing import Any

from agent_toolkit._common.process_identity import ProcessIdentity

NAME = "state.json"
HEARTBEAT = "runner.json"


def read(directory: pathlib.Path) -> dict[str, Any] | None:
    """`directory`（`process-loop/supervisor`）の記録。ないか読めないときはNone。  pyfltr: allow-comment"""
    try:
        return read_strict(directory)
    except OSError, ValueError:
        return None


def read_strict(directory: pathlib.Path) -> dict[str, Any] | None:
    """記録。ない時だけNoneを返し、読めなければ`OSError`、内容が壊れていれば`ValueError`を送出する。  pyfltr: allow-comment"""
    try:
        value = json.loads((directory / NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"{NAME}の形式が違う")
    return value


def current(directory: pathlib.Path, session_id: str | None) -> dict[str, Any] | None:
    """`session_id`が今のオーケストレーターなら記録を、そうでなければNoneを返す。  pyfltr: allow-comment"""
    state = read(directory)
    if not session_id or state is None or state.get("orchestrator") != session_id:
        return None
    return state


def read_heartbeat(directory: pathlib.Path) -> dict[str, Any] | None:
    try:
        value = json.loads((directory / HEARTBEAT).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def is_running(directory: pathlib.Path) -> bool:
    process = (read_heartbeat(directory) or {}).get("process")
    try:
        return ProcessIdentity.parse(process).exists()
    except ValueError:
        return False
