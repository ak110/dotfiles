"""監査役の返却のうち、別の場所のオーケストレーターへの依頼を、共有の受付へ宛先付きの伝言として保存する。  pyfltr: allow-comment

監査役は委譲先の会話なので`atk wi process-loop tell`を実行できない。スーパーバイザーが返却の欄から保存し、
宛先の場所のスーパーバイザーが次の起こしで届ける。
"""

from __future__ import annotations

import dataclasses
import pathlib
import re
import subprocess
import time

from agent_toolkit._atk import place
from agent_toolkit._atk.loop import message_box

HEADING = "別の場所への依頼:"
_ITEM = re.compile(
    r"- `?(?P<to>[^\s@`]+@[^\s@:：`]+)`?(?: \([^)]*\))?[:：]\s*(?P<matter>\S.*?)\s+—\s+(?P<body>\S.*)", re.DOTALL
)
SHAPE = "- <ユーザー>@<ホスト>: <事項の名前> — <所在と求める処置>"


@dataclasses.dataclass(frozen=True)
class Request:
    to: str
    matter: str
    body: str


def parse(text: str) -> tuple[list[Request], list[str]]:
    """返却の欄にある依頼と、書式を読めなかった行。欄が無いか`なし`なら、どちらも空。  pyfltr: allow-comment"""
    lines = iter(text.splitlines())
    if not any(line.strip() == HEADING for line in lines):
        return [], []
    items: list[str] = []
    for line in lines:
        if line.startswith("- "):
            items.append(line.strip())
        elif items and line.startswith(" ") and line.strip():
            items[-1] += "\n" + line.strip()
        elif line.strip():
            break
    found = [(item, _ITEM.fullmatch(item)) for item in items]
    return [Request(**match.groupdict()) for _, match in found if match], [item for item, match in found if match is None]


def deliver(box: pathlib.Path | None, text: str) -> list[str]:
    """返却の欄の依頼を保存し、次の監査役が配達の印を確かめるための結果の行を返す。  pyfltr: allow-comment

    同じ宛先と同じ事項の依頼が受付にあれば保存せず、その伝言のIDを示す。
    保存に失敗した依頼は受付に残らないので、次の監査で同じ依頼を返せば保存される。
    """
    requests, unread = parse(text)
    return [_save(box, request) for request in requests] + [
        f"- 保存していない（書式`{SHAPE}`で読めない）: {item}" for item in unread
    ]


def _save(box: pathlib.Path | None, request: Request) -> str:
    here = place.current()
    label = f"- {request.to}「{request.matter}」: "
    if place.addressed(request.to, here):
        return label + "保存していない（この場所のオーケストレーターへは返却がそのまま届く）"
    if box is None or not message_box.available(box):
        return label + "保存できない（private-notesのGitリポジトリが無い）"
    opening = f"監査役（{here}）の依頼「{request.matter}」: "
    try:
        ident = _saved(box, request.to, opening)
        if ident is not None:
            return label + f"{ident}（保存済みの伝言。重ねて保存していない）"
        record: message_box.Message = {"at": time.time(), "to": request.to, "note": opening + request.body}
        posted = message_box.post(box, record)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        return label + f"保存できない（{error}）"
    unsent = "（まだ送信できていない。次の同期で送る）" if posted.has_remote and not posted.pushed else ""
    return label + message_box.ident_of(posted.stem, record) + unsent


def _saved(box: pathlib.Path, to: str, opening: str) -> str | None:
    """同じ宛先と同じ事項の、取り消されていない依頼のID。  pyfltr: allow-comment"""
    messages = message_box.read_messages(box)
    withdrawn = {message_box.target_of(raw) for raw in messages.values()}
    for stem, raw in messages.items():
        same = str(raw.get("to", "")).lower() == to.lower() and str(raw.get("note", "")).startswith(opening)
        if same and (ident := message_box.ident_of(stem, raw)) not in withdrawn:
            return ident
    return None
