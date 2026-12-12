"""オーケストレーターが点検後に書く画面用の報告。遠隔ヘルパーも履歴を読む。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
from typing import Any

lazy from filelock import FileLock

from agent_toolkit._atk.loop import state_file
lazy from agent_toolkit._common.atomic_file import atomic_write

NAME = "report-history.json"
LIMIT = 20
TEXT_LIMIT = 8000


def read(directory: pathlib.Path) -> list[dict[str, Any]]:
    try:
        rows = json.loads((directory / NAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if (
        not isinstance(rows, list)
        or len(rows) > LIMIT
        or any(
            not isinstance(row, dict)
            or not isinstance(row.get("session"), str)
            or type(row.get("at")) is not int
            or not 0 < row["at"] <= 8_640_000_000_000
            or not isinstance(row.get("text"), str)
            or not 0 < len(row["text"]) <= TEXT_LIMIT
            for row in rows
        )
    ):
        raise ValueError("点検報告の履歴を読み取れない")
    return rows


def record(directory: pathlib.Path, session: str | None, at: int, text: str) -> None:
    if not 0 < len(text) <= TEXT_LIMIT:
        raise ValueError(f"点検報告は1～{TEXT_LIMIT}文字で指定する")
    # pyfltr: allow-comment 所有を確かめる前に報告同士を直列化し、旧会話が後任の報告を読み書きの間に失わせない。
    with FileLock(directory / "report-history.lock", timeout=5):
        if state_file.current(directory, session) is None:
            raise ValueError("点検報告は現在のオーケストレーターの会話から行う")
        rows = [row for row in read(directory) if (row["session"], row["at"]) != (session, at)]
        rows.insert(0, {"session": session, "at": at, "text": text})
        rows.sort(key=lambda row: row["at"], reverse=True)
        atomic_write(directory / NAME, json.dumps(rows[:LIMIT], ensure_ascii=False))
