from __future__ import annotations

import hashlib
import json
import pathlib
from collections.abc import Container, Mapping
from typing import Any, Literal, NotRequired, TypedDict, TypeGuard

from agent_toolkit._agents_server import result_projection, resume_waits, shared_layout, state, wait_output
from agent_toolkit._common import display_time, session_registry


def notice_key(session_id: str, notice: Mapping[str, str]) -> str:
    identifier = notice.get("notice_id")
    if not identifier:
        identifier = hashlib.sha256(notice.get("body", "").encode("utf-8")).hexdigest()[:32]
    return f"notice:{session_id}:{identifier}"


def retained_result_session_ids(result_directory: pathlib.Path, *, owner_status_file: str) -> set[str]:
    try:
        paths = tuple(result_directory.iterdir())
    except OSError:
        return set()
    retained: set[str] = set()
    for path in paths:
        identifier = shared_layout.result_session_id(path)
        if identifier is None or not path.is_file():
            continue
        result, error = read_result(path)
        if error is not None:
            if owner_status_file == "root.json":
                retained.add(identifier)
            continue
        if result is None:
            continue
        recorded_owner = result.get("owner_status_file")
        if recorded_owner == owner_status_file or recorded_owner is None and owner_status_file == "root.json":
            retained.add(identifier)
    return retained


def read_result(path: pathlib.Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, str(exc)
    if not isinstance(value, dict):
        return None, "最上位が辞書ではありません"
    return value, None


def session_is_retained(paths: list[pathlib.Path], session_id: str) -> bool | None:
    parsed = False
    for path in paths:
        sessions = read_sessions(path)
        if sessions is None:
            continue
        parsed = True
        if any(session["session_id"] == session_id for session in sessions):
            return True
    return False if parsed else None


def session_output_activity(paths: list[pathlib.Path], session_id: str) -> result_projection.Activity:
    for path in paths:
        sessions = read_sessions(path)
        if sessions is None:
            continue
        for session in sessions:
            if session["session_id"] == session_id:
                return row_activity(session)
    return {}


def row_activity(session: Mapping[str, Any]) -> result_projection.Activity:
    updated_at = session.get("updated_at")
    output_updated_at = session.get("output_updated_at")
    started_at = session.get("started_at")
    return result_projection.activity_projection(
        updated_at=updated_at if isinstance(updated_at, str) else None,
        output_updated_at=output_updated_at if isinstance(output_updated_at, str) else None,
        started_at=started_at if isinstance(started_at, str) else None,
        api_error=api_error if isinstance(api_error := session.get("api_error"), dict) else None,
    )


def seconds_since_start(paths: list[pathlib.Path], session_id: str, state_root: pathlib.Path | None) -> int | None:
    """担当の開始からの経過秒数を、状態投影の開始時刻、なければ登録簿の記録から求める。  pyfltr: allow-comment"""
    for path in paths:
        for session in read_sessions(path) or ():
            if session["session_id"] != session_id:
                continue
            seconds = result_projection.elapsed_seconds(session.get("started_at"))
            if seconds is not None:
                return seconds
    resume_info = session_registry.resolve(session_id, state_root=state_root).resume_info
    return result_projection.elapsed_seconds(resume_info.started_at) if resume_info is not None else None


class SessionRecord(TypedDict):
    session_id: str
    engine: NotRequired[object]
    status: NotRequired[object]
    started_at: NotRequired[Any]
    updated_at: NotRequired[object]
    output_updated_at: NotRequired[object]
    label: NotRequired[object]
    api_error: NotRequired[object]
    claude_usage_limit_waiting: NotRequired[object]


class WaitRetryStatus:
    def __init__(self, paths: list[pathlib.Path]) -> None:
        self._paths = iter(paths)
        self._sessions: dict[str, SessionRecord] = {}

    def find(self, session_id: str) -> SessionRecord | None:
        while session_id not in self._sessions and (path := next(self._paths, None)) is not None:
            for session in read_sessions(path) or ():
                self._sessions.setdefault(session["session_id"], session)
        return self._sessions.get(session_id)


def unnotified_api_retry(session: SessionRecord | None, announced: Container[str]) -> tuple[str, int] | None:
    if session is None:
        return None
    api_error = session.get("api_error")
    if session.get("engine") != "codex" or not isinstance(api_error, dict):
        return None
    first_at = api_error.get("first_at")
    if api_error.get("type") == resume_waits.USAGE_LIMIT_ERROR_TYPE or not isinstance(first_at, str):
        return None
    seconds = result_projection.elapsed_seconds(first_at)
    if seconds is None or seconds < state.API_RETRY_NOTICE_SECONDS:
        return None
    if f"api-retry:{session['session_id']}:{first_at}" in announced:
        return None
    return first_at, seconds


class HeldUsageLimit(TypedDict):
    type: Literal["usage_limit"]
    first_at: NotRequired[object]
    limit_type: NotRequired[object]
    resets_at: NotRequired[object]


def _is_usage_limit(error: object) -> TypeGuard[HeldUsageLimit]:
    return isinstance(error, dict) and error.get("type") == resume_waits.USAGE_LIMIT_ERROR_TYPE


def held_usage_limit(session: Mapping[str, Any] | None) -> HeldUsageLimit | None:
    """解除待ちの状態だけを返す。Claudeの接続切替にも利用上限の診断は付く。  pyfltr: allow-comment"""
    if session is None or session.get("status") != "running":
        return None
    if session.get("engine") != "codex" and session.get("claude_usage_limit_waiting") is not True:
        return None
    api_error = session.get("api_error")
    return api_error if _is_usage_limit(api_error) else None


class UsageLimitNotice(TypedDict):
    key: str
    limit_type: object
    resets_at: object


def unnotified_usage_limit(session: SessionRecord | None, announced: Container[str]) -> UsageLimitNotice | None:
    if session is None or session.get("claude_usage_limit_waiting") is not True:
        return None
    if (api_error := held_usage_limit(session)) is None:
        return None
    first_at = api_error.get("first_at")
    if not isinstance(first_at, str):
        return None
    key = f"usage-limit:{session['session_id']}:{first_at}"
    if key in announced:
        return None
    resets_at = api_error.get("resets_at")
    return {
        "key": key,
        "limit_type": api_error.get("limit_type"),
        "resets_at": display_time.local_iso(resets_at) if isinstance(resets_at, str) else resets_at,
    }


def add_session_label(response: dict[str, Any], paths: list[pathlib.Path], session_id: str) -> None:
    for path in paths:
        for session in read_sessions(path) or ():
            if session["session_id"] == session_id:
                label = session.get("label")
                if isinstance(label, str) and label:
                    response["label"] = label
                return


def _session_records(sessions: list[object]) -> TypeGuard[list[SessionRecord]]:
    return all(isinstance(session, dict) and isinstance(session.get("session_id"), str) for session in sessions)


def load_sessions(path: pathlib.Path) -> tuple[list[SessionRecord] | None, str | None]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "不在"
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, f"読めない({type(exc).__name__})"
    sessions = value.get("sessions") if isinstance(value, dict) and value.get("version") == 1 else None
    if not isinstance(sessions, list) or not _session_records(sessions):
        return None, "読めない(形式が不正)"
    return sessions, None


def read_sessions(path: pathlib.Path) -> list[SessionRecord] | None:
    return load_sessions(path)[0]


class RunningResponse(TypedDict):
    status: Literal["running"]
    session_id: NotRequired[str]


def running_response(session_id: str | None, output_activity: Mapping[str, Any]) -> dict[str, Any]:
    """未終了の待機応答へ最後の活動からの経過を加える。  pyfltr: allow-comment

    対象を1件も解決できない場合は`session_id`を省き、`status`だけを返す。
    """
    response: RunningResponse = {"status": "running"}
    if session_id is not None:
        response = {"session_id": session_id, "status": "running"}
    return wait_output.public_wait_response({**response, **output_activity})
