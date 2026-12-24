"""スーパーバイザーが起こす会話の起動と交代を、鍵ごとに1回だけ行い、成否を担当のDBの行だけで決める。  pyfltr: allow-comment

要求IDはスーパーバイザーの会話IDと起動の鍵（試行番号など）から決まるUUID v4で、担当のIDも同じ値から決まる。
交代では担当のIDが変わらず、同じ要求IDを持つ依頼の行で成否を決める。
受け付けた起動は担当のDBに1行として残り、子のコマンドの応答を失っても、同じ行から担当を特定する。
点検は行を1回読んで返し、確定を待たない。
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import pathlib
import sqlite3
import subprocess
import uuid
from collections.abc import Callable, Generator
from typing import TYPE_CHECKING, Any, Literal

from agent_toolkit._atk.loop import children
from agent_toolkit._common import agents_db, agents_replies
from agent_toolkit._common.diagnostic_redaction import redact_secrets

if TYPE_CHECKING:
    from agent_toolkit._atk.loop.supervisor_records import LaunchArguments

State = Literal["pending", "started", "failed"]
# 受付は起動の完了を待たないので、agents_serverの応答の上限を使う。  # pyfltr: allow-comment
_SUBMIT_SECONDS = 60
_NOT_SUBMITTED = "起動を受け付けた記録がない"


@dataclasses.dataclass(frozen=True)
class Launch:
    """起動の状態。startedだけがsession_idを持つ。  pyfltr: allow-comment"""

    state: State
    session_id: str | None = None
    conversation_id: str | None = None
    detail: str = ""
    failure: dict[str, Any] | None = None
    """failedの時、起動候補が残らなかった構造（返答の`start_failure`）。  pyfltr: allow-comment"""


def request_id(supervisor_id: str, key: str) -> str:
    digest = hashlib.sha256(f"{supervisor_id}\0{key}".encode()).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def session_id(supervisor_id: str, key: str) -> str:
    """鍵の起動で動く担当のID。  pyfltr: allow-comment"""
    return agents_db.submitted_agent_id(request_id(supervisor_id, key))


def ensure(
    supervisor_id: str,
    key: str,
    arguments: Callable[[str | None], LaunchArguments],
    directory: pathlib.Path,
    replaces: Callable[[], str | None] = lambda: None,
) -> Launch:
    """鍵の起動を1回だけ受け付けさせ、今の状態を返す。  pyfltr: allow-comment

    `replaces`が担当のIDを返せば、新しい担当を作らず、その担当の会話を替える。
    """
    rid = request_id(supervisor_id, key)
    if (known := _read(rid)) is not None:
        return known
    replaced = replaces()
    path = directory / f"start-{rid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"request_id": rid, "arguments": arguments(replaced)}, ensure_ascii=False), encoding="utf-8")
    submitted = children.atk(
        ["agents", "start-submit", "--arguments-file", str(path)],
        session_id=supervisor_id,
        timeout=_SUBMIT_SECONDS,
        variables=None if replaced is None else {agents_db.REPLACES_ENV: replaced},
    )
    if (known := _read(rid)) is not None:
        return known
    if _submitting(submitted):
        # 前のスーパーバイザーが始めた受付の子が、まだ担当を足している。  # pyfltr: allow-comment
        return Launch("pending")
    return _settled(rid, f"起動を受け付けなかった: {children.tail(submitted, 400)}", _refusal(submitted))


def settled(supervisor_id: str, key: str) -> Launch:
    """鍵の起動の今の状態を返す。受け付けた記録がなければ、後から始まらないよう失敗で確定する。  pyfltr: allow-comment"""
    rid = request_id(supervisor_id, key)
    return _read(rid) or _settled(rid, _NOT_SUBMITTED)


def withdraw(supervisor_id: str, key: str, reason: str) -> bool:
    """担当のプロセスが引き受けていない起動を取り下げる。引き受けた後なら偽を返す。  pyfltr: allow-comment"""
    with database() as connection:
        return agents_db.settle_unstarted(connection, request_id(supervisor_id, key), {"message": reason})


@contextlib.contextmanager
def database() -> Generator[sqlite3.Connection]:
    try:
        with agents_db.connect() as connection:
            yield connection
    except sqlite3.Error as error:
        raise OSError(f"担当のDBを読み書きできない: {error}") from error


def _read(rid: str) -> Launch | None:
    if not agents_db.exists():
        return None
    with database() as connection:
        request = agents_db.submission(connection, rid)
        if request is None:
            return None
        if request["consumed_at"] is None:
            return Launch("pending")
        response = json.loads(request["response"])
        if (error := response.get("error")) is None or "session_id" in response:
            selected = agents_db.agent(connection, request["agent_id"])
            return Launch("started", request["agent_id"], None if selected is None else selected["conv_id"])
        reason, _action = agents_replies.failed_opening(error, stopped=agents_db.stopped_after(connection, request))
    failure = error.get("start_failure")
    return Launch("failed", detail=redact_secrets(reason), failure=failure if isinstance(failure, dict) else None)


def _settled(rid: str, reason: str, failure: dict[str, Any] | None = None) -> Launch:
    error: dict[str, Any] = {"message": reason}
    if failure is not None:
        error["start_failure"] = failure
    with database() as connection:
        agents_db.settle_unstarted(connection, rid, error)
    # 受付の途中だった子が先に足していれば、その行に従う。  # pyfltr: allow-comment
    settled_now = _read(rid)
    assert settled_now is not None
    return settled_now


def _reply(submitted: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    try:
        value = children.json_output(submitted)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _submitting(submitted: subprocess.CompletedProcess[str]) -> bool:
    return submitted.returncode == 0 and _reply(submitted).get("request_status") == "pending"


def _refusal(submitted: subprocess.CompletedProcess[str]) -> dict[str, Any] | None:
    """担当を作る前に断られた起動の、候補が残らなかった構造。  pyfltr: allow-comment"""
    failure = _reply(submitted).get("start_failure")
    return failure if isinstance(failure, dict) else None
