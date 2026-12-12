"""`send_message`の配送IDの記録。受理の前に予約として永続化し、配送の結果で確定・取消・結果不明にする。  pyfltr: allow-comment

同じ配送IDは一度しか配送しない。確定済みは`reply_duplicate`、予約のまま（受理と確定の間でサーバーが落ちた）か
結果不明（`reply_ambiguous`）のIDは配送せず`reply_ambiguous`を返す。呼出元は照合できるまで保留する。
送出前と確定した未配送（`not_delivered`）のIDは、同じIDで再送できる。
呼び出し元が去った後に確定した値は、確定した段階と根拠を添えて`{"mark", "stage", "reason"}`で持つ。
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
RESEND_ACTION = "同じ本文と配送IDで`send_message`を再実行する"
_CHECK_ACTION = "同じ指示を再送せず、`show`と`atk agents wait`で受理の根拠を確認する"
_RECEIPT_ACTION = {
    "accepted": "同じ指示を再送せず、`atk agents wait`で結果を受け取る",
    "not_delivered": RESEND_ACTION,
    "unconfirmed": _CHECK_ACTION,
    "reserved": _CHECK_ACTION,
}


class DeliveryRecords:
    """会話ごとの配送IDの記録。予約と結果の更新は同じ試行にだけ適用する。  pyfltr: allow-comment"""

    def __init__(self, directory: pathlib.Path | None) -> None:
        self.directory = directory
        self.memory: dict[str, dict[str, object]] = {}

    @classmethod
    def under(cls, root_session_id: str | None, state_root: pathlib.Path | None) -> DeliveryRecords:
        if root_session_id is None:
            return cls(None)
        return cls(shared_layout.status_directory(root_session_id, state_root) / "deliveries")

    @staticmethod
    def _mark(value: object) -> Mark:
        if isinstance(value, dict):
            value = value.get("mark")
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

    def evidence(self, session_id: str, delivery_id: str) -> dict[str, str] | None:
        """書き込まず、確定した段階と根拠（`stage`・`reason`）を返す。記録していなければNoneを返す。  pyfltr: allow-comment"""
        value = self._read(session_id).get(delivery_id)
        if not isinstance(value, dict):
            return None
        return {key: value[key] for key in ("stage", "reason") if isinstance(value.get(key), str)}

    def receipt(self, session_id: str, delivery_id: str) -> dict[str, str] | None:
        """状態を変えずに確定区分・根拠・次の操作を返す。  pyfltr: allow-comment"""
        marks = self._read(session_id)
        return self._receipt(marks[delivery_id]) if delivery_id in marks else None

    @classmethod
    def _receipt(cls, value: object) -> dict[str, str]:
        mark = cls._mark(value)
        receipt = {"mark": mark, "next_action": _RECEIPT_ACTION[mark]}
        if isinstance(value, dict):
            receipt.update({key: value[key] for key in ("stage", "reason") if isinstance(value.get(key), str)})
        return receipt

    def reserve(self, session_id: str, delivery_id: str, *, attempt: str | None = None) -> Mark | None:
        with self._lock(session_id):
            marks = self._read(session_id)
            if delivery_id in marks and self._mark(marks[delivery_id]) != "not_delivered":
                return self._mark(marks[delivery_id])
            self._write(session_id, {**marks, delivery_id: self._reservation(attempt)})
            return None

    def not_delivered(self, session_id: str, delivery_id: str, attempt: str) -> None:
        self.settle(session_id, delivery_id, "not_delivered", attempt=attempt)

    def settle(
        self,
        session_id: str,
        delivery_id: str,
        delivery: str | None,
        *,
        attempt: str | None = None,
        stage: str | None = None,
        reason: str | None = None,
    ) -> dict[str, str] | None:
        with self._lock(session_id):
            marks = dict(self._read(session_id))
            if attempt is not None and marks.get(delivery_id) != self._reservation(attempt):
                return None
            mark: str | None = None
            if delivery in _ACCEPTED:
                mark = "accepted"
            elif delivery == "reply_ambiguous":
                mark = "unconfirmed"
            elif delivery == "not_delivered":
                mark = "not_delivered"
            if mark is None:
                marks.pop(delivery_id, None)
            elif stage is not None and reason is not None:
                marks[delivery_id] = {"mark": mark, "stage": stage, "reason": reason}
            else:
                marks[delivery_id] = mark
            self._write(session_id, marks)
            return self._receipt(marks[delivery_id]) if mark is not None else None

    def _path(self, session_id: str) -> pathlib.Path | None:
        return None if self.directory is None else self.directory / f"{session_id}.json"

    def _read(self, session_id: str) -> dict[str, object]:
        path = self._path(session_id)
        if path is None:
            return self.memory.get(session_id, {})
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(value, dict):
            raise ValueError("配送管理表の書式を解釈できない")
        return value

    def _write(self, session_id: str, marks: dict[str, object]) -> None:
        path = self._path(session_id)
        if path is None:
            self.memory[session_id] = marks
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(marks, ensure_ascii=False), fsync=True)
