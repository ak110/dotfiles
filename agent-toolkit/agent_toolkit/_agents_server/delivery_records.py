"""`send_message`の配送IDの記録。受理の前に予約として永続化し、配送の結果で確定・取消・結果不明にする。  pyfltr: allow-comment

同じ配送IDは一度しか配送しない。確定済みは`reply_duplicate`、予約のまま（受理と確定の間でサーバーが落ちた）か
結果不明（`reply_ambiguous`）のIDは配送せず`reply_ambiguous`を返す。呼出元は照合できるまで保留する。
記録は委譲のルートの状態ディレクトリに会話ごとの1ファイルで置き、ルートの削除と共に消える。
"""

from __future__ import annotations

import json
import pathlib
from typing import Literal

from agent_toolkit._agents_server import shared_layout
from agent_toolkit._common.atomic_file import atomic_write

Mark = Literal["reserved", "accepted", "unconfirmed"]
_ACCEPTED = frozenset({"reply_started", "steered"})


class DeliveryRecords:
    """会話ごとの配送IDの記録。読みと書きの間に間にawaitを置かず、同じループの送信は競合しない。  pyfltr: allow-comment"""

    def __init__(self, directory: pathlib.Path | None) -> None:
        self.directory = directory
        self.memory: dict[str, dict[str, Mark]] = {}

    @classmethod
    def under(cls, root_session_id: str | None, state_root: pathlib.Path | None) -> DeliveryRecords:
        if root_session_id is None:
            return cls(None)
        return cls(shared_layout.status_directory(root_session_id, state_root) / "deliveries")

    def known(self, session_id: str, delivery_id: str) -> Mark | None:
        """記録された状態を返す。書き込まないので、配送するかを決める前の照会に使う。  pyfltr: allow-comment"""
        return self._read(session_id).get(delivery_id)

    def reserve(self, session_id: str, delivery_id: str) -> Mark | None:
        """未知のIDなら予約を永続化してNoneを返す。既知なら記録された状態を返す（配送しない）。  pyfltr: allow-comment"""
        marks = self._read(session_id)
        if delivery_id in marks:
            return marks[delivery_id]
        self._write(session_id, {**marks, delivery_id: "reserved"})
        return None

    def settle(self, session_id: str, delivery_id: str, delivery: str | None) -> None:
        """配送の結果で予約を確定する。未配送と分かった時（None）は予約を消し、再送を許す。  pyfltr: allow-comment"""
        marks = dict(self._read(session_id))
        if delivery in _ACCEPTED:
            marks[delivery_id] = "accepted"
        elif delivery == "reply_ambiguous":
            marks[delivery_id] = "unconfirmed"
        else:
            marks.pop(delivery_id, None)
        self._write(session_id, marks)

    def _path(self, session_id: str) -> pathlib.Path | None:
        return None if self.directory is None else self.directory / f"{session_id}.json"

    def _read(self, session_id: str) -> dict[str, Mark]:
        path = self._path(session_id)
        if path is None:
            return self.memory.get(session_id, {})
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        return value if isinstance(value, dict) else {}

    def _write(self, session_id: str, marks: dict[str, Mark]) -> None:
        path = self._path(session_id)
        if path is None:
            self.memory[session_id] = marks
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(marks, ensure_ascii=False), fsync=True)
