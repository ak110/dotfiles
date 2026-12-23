"""Claude Code plugin agent-toolkit: PermissionRequestフック。  pyfltr: allow-comment

Claude Codeの確認ダイアログを許可する。
接続・課金の設定の変更だけは、ユーザーの承認を操作の時点で求めるため応答を返さず、ホストの確認をそのまま出す。

許可した要求は、設定`state_dir`が指すディレクトリ配下の`permissionrequest.log`へ1行1レコードのJSONで追記する。
レコードには要求元セッションの識別子に加えて、委譲の起点となった最上位セッションの識別子を`root_session_id`として残す。
値は`AGENT_TOOLKIT_OWNER_SESSION`と`CLAUDE_CODE_SESSION_ID`の順で環境から解決する。
委譲元は自身が解決した値を同名の変数で委譲先へ渡すため、多段の委譲でも最上位の識別子が保たれる。解決できない場合はnullとする。
ログが上限を超えた場合は`permissionrequest.log.1`へ退避し、退避は1世代だけ保持する。
記録に失敗した場合も許可の応答を返す。フックの障害で操作が止まる事態を避けるためである。
明示的なask規則に一致していても、上記の変更のほかは許可を返す。
本フックはセキュリティ境界ではない。許否の歯止めはClaude Code本体のdeny規則とauto modeが担う。
"""

import contextlib
import json
import os
from typing import TypedDict
lazy import datetime

from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS
lazy from agent_toolkit._common import state_paths as _state_paths
lazy from agent_toolkit._hooks.pretooluse import setting_changes
lazy from agent_toolkit._plan import owner_records as _owner_records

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
        setting_changes.protected_changes(command, powershell=payload["tool_name"] == "PowerShell")
    )


def _record(payload_text: str) -> None:
    """許可した要求を記録する。記録できない場合は何もしない。

    許可の応答は記録の成否によらず返すため、記録する処理の失敗はすべて無視する。
    """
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
        "root_session_id": _owner_records.resolve_owner_session_id(),
    }


def _append_record(record: PermissionLogRecord) -> None:
    log_path = _state_paths.state_dir() / _LOG_NAME
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.exists() and log_path.stat().st_size >= _LOG_SIZE_LIMIT:
        os.replace(log_path, log_path.with_name(_ROTATED_LOG_NAME))
    with log_path.open("a", encoding="utf-8") as log_file:
        log_file.write(json.dumps(record, ensure_ascii=False) + "\n")
