"""接続・課金の設定の変更だけは、ユーザーの承認を操作の時点で求めるため応答を返さず、ホストの確認をそのまま出す。
本フックはセキュリティ境界ではない。
許否の歯止めはClaude Code本体のdeny規則とauto modeが担う。 pyfltr: allow-comment(判断の理由)
"""

import contextlib
import json
import os
from typing import TypedDict
lazy import datetime

from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS
lazy from agent_toolkit._common import delegated_session as _delegated_session
lazy from agent_toolkit._common import state_paths as _state_paths
lazy from agent_toolkit._hooks.pretooluse import setting_changes

_LOG_NAME = "permissionrequest.log"
_ROTATED_LOG_NAME = "permissionrequest.log.1"


_LOG_SIZE_LIMIT = 1048576


def main(payload_text: str) -> int:
    if _needs_user_approval(payload_text):
        return 0
    _record(payload_text)
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {"behavior": "allow"},
                }
            },
            ensure_ascii=False,
        )
    )
    return 0


def _needs_user_approval(payload_text: str) -> bool:
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError, ValueError:
        return False
    if not isinstance(payload, dict) or payload.get("tool_name") not in ATK_SHELL_TOOLS:
        return False
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    return isinstance(command, str) and bool(
        setting_changes.unapproved(setting_changes.protected_changes(command, powershell=payload["tool_name"] == "PowerShell"))
    )


def _record(payload_text: str) -> None:
    with contextlib.suppress(Exception):
        _append_record(_build_record(payload_text))


class PermissionLogRecord(TypedDict):
    time: str
    session_id: object
    cwd: object
    tool_name: object
    tool_input: object
    root_session_id: str | None


def _build_record(payload_text: str) -> PermissionLogRecord:
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError, ValueError:
        payload = None
    if not isinstance(payload, dict):
        payload = {}
    return {
        "time": datetime.datetime.now().astimezone().isoformat(),
        "session_id": payload.get("session_id"),
        "cwd": payload.get("cwd"),
        "tool_name": payload.get("tool_name"),
        "tool_input": payload.get("tool_input"),
        "root_session_id": _delegated_session.resolve_owner_session_id(),
    }


def _append_record(record: PermissionLogRecord) -> None:
    log_path = _state_paths.state_dir() / _LOG_NAME
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.exists() and log_path.stat().st_size >= _LOG_SIZE_LIMIT:
        os.replace(log_path, log_path.with_name(_ROTATED_LOG_NAME))
    with log_path.open("a", encoding="utf-8") as log_file:
        log_file.write(json.dumps(record, ensure_ascii=False) + "\n")
