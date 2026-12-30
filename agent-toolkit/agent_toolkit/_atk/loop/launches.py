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
from agent_toolkit._common import agents_db, agents_replies, delegated_session
from agent_toolkit._common.diagnostic_redaction import redact_secrets

if TYPE_CHECKING:
    from agent_toolkit._atk.loop.supervisor_records import LaunchArguments

State = Literal["pending", "full", "started", "failed"]
_SUBMIT_SECONDS = agents_db.WRITE_WAIT_SECONDS + 60
_NOT_SUBMITTED = "起動を受け付けた記録がない"


@dataclasses.dataclass(frozen=True)
class Launch:
    state: State
    session_id: str | None = None
    conversation_id: str | None = None
    detail: str = ""
    failure: dict[str, Any] | None = None


def request_id(supervisor_id: str, key: str) -> str:
    digest = hashlib.sha256(f"{supervisor_id}\0{key}".encode()).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def session_id(supervisor_id: str, key: str) -> str:
    return agents_db.submitted_agent_id(request_id(supervisor_id, key))


def ensure(
    supervisor_id: str,
    key: str,
    arguments: Callable[[str | None], LaunchArguments],
    directory: pathlib.Path,
    replaces: Callable[[], str | None] = lambda: None,
) -> Launch:
    rid = request_id(supervisor_id, key)
    if (known := _read(rid)) is not None:
        return known
    replaced = replaces()
    path = directory / f"start-{rid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    launch = arguments(replaced)
    variables = {} if replaced is None else {agents_db.REPLACES_ENV: replaced}
    if launch.get("step") == "orchestrate":
        variables[delegated_session.WI_SOURCE_ENV] = "process-loop"
    elif key.startswith("merge-queue-"):
        variables[delegated_session.WI_SOURCE_ENV] = "merge-queue"
    path.write_text(json.dumps({"request_id": rid, "arguments": launch}, ensure_ascii=False), encoding="utf-8")
    submitted = children.atk(
        ["agents", "start-submit", "--arguments-file", str(path)],
        session_id=supervisor_id,
        timeout=_SUBMIT_SECONDS,
        variables=variables or None,
    )
    if (known := _read(rid)) is not None:
        return known
    if _submitting(submitted):
        return Launch("pending")
    if _reply(submitted).get("request_status") == "full":
        # 失敗で確定すると、空いた時に同じ要求を頼み直せない。 pyfltr: allow-comment(判断の理由)
        return Launch("full")
    return _settled(rid, f"起動を受け付けなかった: {children.tail(submitted, 400)}", _refusal(submitted))


def settled(supervisor_id: str, key: str) -> Launch:
    rid = request_id(supervisor_id, key)
    return _read(rid) or _settled(rid, _NOT_SUBMITTED)


def withdraw(supervisor_id: str, key: str, reason: str) -> bool:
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
    settled_now = _read(rid)
    assert settled_now is not None
    return settled_now


def _reply(submitted: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """断りの返答は、`agent_toolkit._agents_server.tool_commands`が標準エラーへ書く。 pyfltr: allow-comment(連動先)"""
    for line in (submitted.stdout, *submitted.stderr.splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def _submitting(submitted: subprocess.CompletedProcess[str]) -> bool:
    return submitted.returncode == 0 and _reply(submitted).get("request_status") == "pending"


def _refusal(submitted: subprocess.CompletedProcess[str]) -> dict[str, Any] | None:
    failure = _reply(submitted).get("start_failure")
    return failure if isinstance(failure, dict) else None
