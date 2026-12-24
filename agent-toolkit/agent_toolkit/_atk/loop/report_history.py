"""オーケストレーターが点検後に書く画面用の報告。遠隔ヘルパーも履歴を読む。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import time
import uuid
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

from agent_toolkit._atk.loop_state import state_file
from agent_toolkit._common import file_lock
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check

if TYPE_CHECKING:
    from agent_toolkit._atk.loop.release_items import ReleaseItem

NAME = "report-history.json"
LIMIT = 20
TEXT_LIMIT = 8000


class Report(TypedDict):
    session: str
    at: int
    text: str
    checked_at: NotRequired[Any]
    next_release: NotRequired[object]


def read(directory: pathlib.Path) -> list[Report]:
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


def touch(directory: pathlib.Path, at: int) -> None:
    """変化のなかった点検の時刻を、前回の報告へ記録する。  pyfltr: allow-comment"""
    with (directory / "report-history.lock").open("a+", encoding="utf-8") as lock:
        file_lock.acquire_until(lock, time.monotonic() + 5)
        try:
            rows = read(directory)
            rows[0]["checked_at"] = at
            atomic_write(directory / NAME, json.dumps(rows, ensure_ascii=False))
        finally:
            file_lock.release_lock(lock)


def record(
    directory: pathlib.Path,
    session: str | None,
    at: int,
    text: str,
    *,
    next_release: dict[str, list[ReleaseItem]] | None = None,
) -> None:
    if not 0 < len(text) <= TEXT_LIMIT:
        raise ValueError(Check.MISTAKE.explain(f"点検報告は1～{TEXT_LIMIT}文字で指定する"))
    # pyfltr: allow-comment 所有を確かめる前に報告同士を直列化し、旧会話が後任の報告を読み書きの間に失わせない。
    with (directory / "report-history.lock").open("a+", encoding="utf-8") as lock:
        file_lock.acquire_until(lock, time.monotonic() + 5)
        try:
            if state_file.current(directory, session) is None or session is None:
                raise ValueError(Check.OWNER.explain("点検報告は現在のオーケストレーターのセッションから行う"))
            try:
                previous = read(directory)
            except ValueError:
                # pyfltr: allow-comment 読めない履歴の原本を保存し、次の点検を待たずに今回の報告から再開する。
                (directory / NAME).rename(directory / f"report-history-{uuid.uuid4().hex}.invalid")
                previous = []
            rows = [row for row in previous if (row["session"], row["at"]) != (session, at)]
            rows.insert(0, {"session": session, "at": at, "text": text, "next_release": next_release})
            rows.sort(key=lambda row: row["at"], reverse=True)
            atomic_write(directory / NAME, json.dumps(rows[:LIMIT], ensure_ascii=False))
        finally:
            file_lock.release_lock(lock)


def scheduled(directory: pathlib.Path) -> list[str]:
    try:
        path = directory / "scheduled-releases.json"
        if not path.exists():
            return []
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, dict):
            raise ValueError("定時便の記録が不正")
        return [f"{row['slot']}便（締切 {row['cutoff']}）: {row['status']}" for row in reversed(rows.values())]
    except KeyError, OSError, TypeError, ValueError:
        return ["定時便の記録を読み取れない"]
