"""担当の起動を、起動ごとに固定した要求IDで1回だけ行い、同じ記録から担当を特定する。  pyfltr: allow-comment

要求IDは呼出元（スケジューラー）の会話IDと起動の鍵（レーンの実体と起動の通し番号、公開の実体と試行回数など）から
決まるUUID v4である。agents_serverの`start_submit`は要求IDを起動の前に予約し、同じIDでは二度起動しない。
起動の再試行・回収・打ち切りは`start_status`で同じ記録を照会し、起動の応答を失っても担当を特定する。
引き継ぎ（`handoff_from`）は、agents_serverが前任ごとに持つ記録（要求ID `handoff-<前任>`）を同じく照会する。
担当名（label）は表示用で、役割と作業ツリーから決まるため照合に使わない。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import pathlib
import time
import uuid
from collections.abc import Callable
from typing import Any, Literal

from agent_toolkit._atk.loop import children

State = Literal["not_found", "pending", "started", "failed", "unknown"]
_STATES: frozenset[str] = frozenset({"not_found", "pending", "started", "failed", "unknown"})
WAIT_SECONDS = 900.0
_POLL_SECONDS = 2.0


@dataclasses.dataclass(frozen=True)
class Launch:
    """起動の記録の状態。startedだけがsession_idを持つ。unknownは受付後にサービスが落ちて成否不明。  pyfltr: allow-comment"""

    state: State
    request_id: str
    session_id: str | None = None
    detail: str = ""


def request_id(scheduler_id: str, key: str) -> str:
    digest = hashlib.sha256(f"{scheduler_id}\0{key}".encode()).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def status(scheduler_id: str, key: str) -> Launch:
    return _status(scheduler_id, request_id(scheduler_id, key))


def ensure(
    scheduler_id: str, key: str, arguments: Callable[[], dict[str, Any]], directory: pathlib.Path, *, wait: float = WAIT_SECONDS
) -> Launch:
    """鍵の起動を1回だけ受け付けさせ、成否の確定を待つ。期限で確定しなければpendingを返す。  pyfltr: allow-comment"""
    rid = request_id(scheduler_id, key)
    current = _status(scheduler_id, rid)
    if current.state == "not_found":
        path = directory / f"start-{rid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"request_id": rid, "arguments": arguments()}, ensure_ascii=False), encoding="utf-8")
        submitted = children.atk(["agents", "start-submit", "--arguments-file", str(path)], session_id=scheduler_id)
        # 受付の応答を失っても、受け付けたかは同じ要求IDの記録で決める。  # pyfltr: allow-comment
        current = _status(scheduler_id, rid)
        if current.state == "not_found":
            return Launch("failed", rid, detail=f"起動を受け付けなかった: {children.tail(submitted, 400)}")
    return settle(current, scheduler_id, wait=wait)


def handoff_status(scheduler_id: str, predecessor: str) -> Launch:
    return _status(scheduler_id, _handoff_id(predecessor))


def handoff(scheduler_id: str, predecessor: str, directory: pathlib.Path, *, wait: float = WAIT_SECONDS) -> Launch:
    """引き継ぎを1回だけ行う。記録が無い時だけ起動し、応答を失っても前任の記録から後任を決める。  pyfltr: allow-comment"""
    rid = _handoff_id(predecessor)
    current = _status(scheduler_id, rid)
    if current.state == "not_found":
        path = directory / f"handoff-{predecessor}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"handoff_from": predecessor}), encoding="utf-8")
        started = children.atk(["agents", "start", "--arguments-file", str(path)], session_id=scheduler_id)
        if started.returncode == 0:
            return Launch("started", rid, session_id=str(children.json_output(started)["session_id"]))
        current = _status(scheduler_id, rid)
        if current.state == "not_found":
            return Launch("failed", rid, detail=f"引き継げなかった: {children.tail(started, 400)}")
    return settle(current, scheduler_id, wait=wait)


def settle(current: Launch, scheduler_id: str, *, wait: float = WAIT_SECONDS) -> Launch:
    """受付済みで起動中の記録を、起動か失敗が確定するか期限まで照会する。  pyfltr: allow-comment"""
    deadline = time.monotonic() + wait
    while current.state == "pending" and time.monotonic() < deadline:
        time.sleep(_POLL_SECONDS)
        current = _status(scheduler_id, current.request_id)
    return current


def _handoff_id(predecessor: str) -> str:
    return f"handoff-{predecessor}"


def _status(scheduler_id: str, rid: str) -> Launch:
    arguments = json.dumps({"request_id": rid})
    result = children.atk(["agents", "start-status", "--arguments", arguments], session_id=scheduler_id, timeout=60)
    if result.returncode != 0:
        raise ValueError(f"起動の記録を照会できない（{rid}）: {children.tail(result, 300)}")
    return _parse(rid, children.json_output(result))


def _parse(rid: str, value: dict[str, Any]) -> Launch:
    state = value.get("request_status")
    if state not in _STATES:
        raise ValueError(f"起動の記録の状態を読めない: {value}")
    session = value.get("session_id") if state == "started" else None
    detail = "; ".join(str(item) for item in value.get("diagnostics", ())) or str(value.get("next_action", ""))
    return Launch(state, rid, str(session) if session else None, detail)
