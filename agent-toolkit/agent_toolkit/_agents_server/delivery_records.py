"""`send_message`の配送IDの記録。受理の前に予約として永続化し、配送の結果で確定・取消・結果不明にする。  pyfltr: allow-comment

同じ配送IDは一度しか配送しない。確定済みは`reply_duplicate`、予約のまま（受理と確定の間でサーバーが落ちた）か
結果不明（`reply_ambiguous`）のIDは配送せず`reply_ambiguous`を返す。呼出元は照合できるまで保留する。
記録は委譲のルートの状態ディレクトリに会話ごとの1ファイルで置き、ルートの削除と共に消える。
"""

from __future__ import annotations

import contextlib
import json
import pathlib
from typing import Literal, cast

from filelock import FileLock

from agent_toolkit._agents_server import shared_layout
from agent_toolkit._common.atomic_file import atomic_write

Mark = Literal["reserved", "accepted", "unconfirmed", "not_delivered"]
_MARKS = frozenset({"reserved", "accepted", "unconfirmed", "not_delivered"})
_ACCEPTED = frozenset({"reply_started", "steered"})


class DeliveryRecords:
    """会話ごとの配送IDの記録。予約と結果の更新は同じ試行にだけ適用する。  pyfltr: allow-comment"""

    def __init__(self, directory: pathlib.Path | None) -> None:
        self.directory = directory
        self.memory: dict[str, dict[str, str]] = {}

    @classmethod
    def under(cls, root_session_id: str | None, state_root: pathlib.Path | None) -> DeliveryRecords:
        if root_session_id is None:
            return cls(None)
        return cls(shared_layout.status_directory(root_session_id, state_root) / "deliveries")

    @staticmethod
    def _mark(value: str) -> Mark:
        if isinstance(value, str) and value.startswith("reserved:"):
            return "reserved"
        return cast("Mark", value) if isinstance(value, str) and value in _MARKS else "unconfirmed"

    @staticmethod
    def _reservation(attempt: str | None) -> str:
        return "reserved" if attempt is None else f"reserved:{attempt}"

    def _lock(self, session_id: str) -> contextlib.AbstractContextManager[object]:
        path = self._path(session_id)
        if path is None:
            return contextlib.nullcontext()
        path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(path.with_suffix(".lock"), timeout=10)

    def known(self, session_id: str, delivery_id: str) -> Mark | None:
        """書き込まず、同じ宛先と配送IDの状態を返す。  pyfltr: allow-comment"""
        marks = self._read(session_id)
        return self._mark(marks[delivery_id]) if delivery_id in marks else None

    def reserve(self, session_id: str, delivery_id: str, *, attempt: str | None = None) -> Mark | None:
        with self._lock(session_id):
            marks = self._read(session_id)
            if delivery_id in marks:
                return self._mark(marks[delivery_id])
            self._write(session_id, {**marks, delivery_id: self._reservation(attempt)})
            return None

    def not_delivered(self, session_id: str, delivery_id: str, attempt: str) -> None:
        self.settle(session_id, delivery_id, "not_delivered", attempt=attempt)

    def settle(self, session_id: str, delivery_id: str, delivery: str | None, *, attempt: str | None = None) -> None:
        with self._lock(session_id):
            marks = dict(self._read(session_id))
            if attempt is not None and marks.get(delivery_id) != self._reservation(attempt):
                return
            if delivery in _ACCEPTED:
                marks[delivery_id] = "accepted"
            elif delivery == "reply_ambiguous":
                marks[delivery_id] = "unconfirmed"
            elif delivery == "not_delivered":
                marks[delivery_id] = "not_delivered"
            else:
                marks.pop(delivery_id, None)
            self._write(session_id, marks)

    def _path(self, session_id: str) -> pathlib.Path | None:
        return None if self.directory is None else self.directory / f"{session_id}.json"

    def _read(self, session_id: str) -> dict[str, str]:
        path = self._path(session_id)
        if path is None:
            return self.memory.get(session_id, {})
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(value, dict):
            raise ValueError("配送台帳の書式を解釈できない")
        return value

    def _write(self, session_id: str, marks: dict[str, str]) -> None:
        path = self._path(session_id)
        if path is None:
            self.memory[session_id] = marks
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(marks, ensure_ascii=False), fsync=True)
