"""オーケストレーターの起動を、起動ごとに固定した要求IDで1回だけ行う。  pyfltr: allow-comment

同じ記録からオーケストレーターを特定する。

要求IDは呼出元（スーパーバイザー）の会話IDと起動の鍵（オーケストレーターの起動の試行番号）から決まるUUID v4である。
agents_serverの`start_submit`は要求IDを起動の前に予約し、同じIDでは二度起動しない。
起動の再試行と回収は`start_status`で同じ記録を照会し、起動の応答を失ってもオーケストレーターを特定する。
記録を1回照会して返し、起動中（pending）の確定を待たない。待つのはスーパーバイザーの点検の周期である。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import pathlib
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal, TypeGuard

from agent_toolkit._atk.loop import children
from agent_toolkit._common.diagnostic_redaction import redact_secrets

if TYPE_CHECKING:
    from agent_toolkit._atk.loop.supervisor_records import LaunchArguments

State = Literal["not_found", "pending", "full", "started", "failed", "unknown"]
_RECORDED: frozenset[State] = frozenset({"not_found", "pending", "started", "failed", "unknown"})
# 受付と照会は起動の完了を待たないので、agents_serverの応答の上限を使う。  # pyfltr: allow-comment
_QUERY_SECONDS = 60


@dataclasses.dataclass(frozen=True)
class Launch:
    """起動の記録の状態。startedだけがsession_idを持つ。unknownは受付後にサービスが落ちて成否不明。

    fullは満員で断られ、担当も受付の記録もない。  pyfltr: allow-comment
    """

    state: State
    request_id: str
    session_id: str | None = None
    detail: str = ""
    failure: dict[str, Any] | None = None
    """failedの時、起動候補が残らなかった構造（`start_status`の`start_failure`）。  pyfltr: allow-comment"""


def request_id(supervisor_id: str, key: str) -> str:
    digest = hashlib.sha256(f"{supervisor_id}\0{key}".encode()).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def ensure(supervisor_id: str, key: str, arguments: Callable[[], LaunchArguments], directory: pathlib.Path) -> Launch:
    """鍵の起動を1回だけ受け付けさせ、その時点の記録を返す。  pyfltr: allow-comment"""
    rid = request_id(supervisor_id, key)
    current = _status(supervisor_id, rid)
    if current.state == "not_found":
        path = directory / f"start-{rid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"request_id": rid, "arguments": arguments()}, ensure_ascii=False), encoding="utf-8")
        submitted = children.atk(
            ["agents", "start-submit", "--arguments-file", str(path)], session_id=supervisor_id, timeout=_QUERY_SECONDS
        )
        # 受付の応答を失っても、受け付けたかは同じ要求IDの記録で決める。  # pyfltr: allow-comment
        current = _status(supervisor_id, rid)
        if current.state == "not_found" and _full(submitted.stdout):
            # 次の点検で同じIDを頼み直す。失敗と違い、担当も受付の記録も作られていない。  # pyfltr: allow-comment
            return Launch("full", rid)
        if current.state == "not_found":
            return Launch("failed", rid, detail=f"起動を受け付けなかった: {children.tail(submitted, 400)}")
    return current


def status(supervisor_id: str, key: str) -> Launch:
    """鍵の起動の記録を照会するだけで、記録がなくても起動しない。  pyfltr: allow-comment"""
    return _status(supervisor_id, request_id(supervisor_id, key))


def _status(supervisor_id: str, rid: str) -> Launch:
    arguments = json.dumps({"request_id": rid})
    result = children.atk(
        ["agents", "start-status", "--arguments", arguments], session_id=supervisor_id, timeout=_QUERY_SECONDS
    )
    if result.returncode != 0:
        raise ValueError(f"起動の記録を照会できない（{rid}）: {children.tail(result, 300)}")
    return _parse(rid, children.json_output(result))


def _full(output: str) -> bool:
    try:
        value = json.loads(output)
    except ValueError:
        return False
    return isinstance(value, dict) and value.get("request_status") == "full"


def _known_state(value: object) -> TypeGuard[State]:
    return value in _RECORDED


def _parse(rid: str, value: dict[str, Any]) -> Launch:
    state = value.get("request_status")
    if not _known_state(state):
        raise ValueError(f"起動の記録の状態を読めない: {redact_secrets(str(value))}")
    session = value.get("session_id") if state == "started" else None
    detail = "; ".join(str(item) for item in value.get("diagnostics", ())) or str(value.get("next_action", ""))
    detail = redact_secrets(detail)
    failure = value.get("start_failure") if state == "failed" else None
    return Launch(state, rid, str(session) if session else None, detail, failure if isinstance(failure, dict) else None)
