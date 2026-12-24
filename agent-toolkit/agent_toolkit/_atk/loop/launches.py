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
_QUERY_SECONDS = 60


@dataclasses.dataclass(frozen=True)
class Launch:
    state: State
    request_id: str
    session_id: str | None = None
    detail: str = ""
    failure: dict[str, Any] | None = None


def request_id(supervisor_id: str, key: str) -> str:
    digest = hashlib.sha256(f"{supervisor_id}\0{key}".encode()).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def ensure(supervisor_id: str, key: str, arguments: Callable[[], LaunchArguments], directory: pathlib.Path) -> Launch:
    rid = request_id(supervisor_id, key)
    current = _status(supervisor_id, rid)
    if current.state == "not_found":
        path = directory / f"start-{rid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"request_id": rid, "arguments": arguments()}, ensure_ascii=False), encoding="utf-8")
        submitted = children.atk(
            ["agents", "start-submit", "--arguments-file", str(path)], session_id=supervisor_id, timeout=_QUERY_SECONDS
        )
        current = _status(supervisor_id, rid)
        if current.state == "not_found" and _full(submitted.stdout):
            return Launch("full", rid)
        if current.state == "not_found":
            return Launch("failed", rid, detail=f"起動を受け付けなかった: {children.tail(submitted, 400)}")
    return current


def status(supervisor_id: str, key: str) -> Launch:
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
