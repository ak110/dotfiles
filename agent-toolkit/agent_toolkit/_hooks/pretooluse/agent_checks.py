r"""PreToolUse統合フックのうち、TaskStop、agents_serverの可否を判定する。 pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
lazy import datetime
lazy import re
lazy import tempfile
lazy import time

from agent_toolkit._agents_server import (
    tool_names as _agents_server_tool_names,
)
lazy from agent_toolkit._common.file_lock import (
    locked_rotate_and_append as _locked_rotate_and_append,
)
lazy from agent_toolkit._common.session_state import (
    read_state,
)
lazy from agent_toolkit._common.task_stop_state import has_recent_completion, target_ids
lazy from agent_toolkit._hooks import agents_server_observations as _agents_server_observations
lazy from agent_toolkit._hooks.pretooluse.decision import Decision
lazy from agent_toolkit._hooks.pretooluse.notices import _block_notice

# Claude CodeとCodexが生成するagents_serverの完全修飾MCP tool名。
_AGENTS_SERVER_NAMESPACES = _agents_server_tool_names.MCP_NAMESPACES
_AGENTS_SERVER_START_TOOLS = frozenset(
    f"{namespace}{tool}" for namespace in _AGENTS_SERVER_NAMESPACES for tool in _agents_server_tool_names.START_OPERATIONS
)
_AGENTS_SERVER_SEND_TOOLS = frozenset(f"{namespace}send_message" for namespace in _AGENTS_SERVER_NAMESPACES)
_AGENTS_SERVER_KILL_TOOLS = frozenset(f"{namespace}kill" for namespace in _AGENTS_SERVER_NAMESPACES)
_AGENTS_SERVER_LIST_TOOLS = frozenset(f"{namespace}list" for namespace in _AGENTS_SERVER_NAMESPACES)
_AGENTS_SERVER_TOOL_NAMES = (
    _AGENTS_SERVER_START_TOOLS
    | _AGENTS_SERVER_SEND_TOOLS
    | _AGENTS_SERVER_KILL_TOOLS
    | _AGENTS_SERVER_LIST_TOOLS
    | {f"{namespace}start_submit" for namespace in _AGENTS_SERVER_NAMESPACES}
)


# hooks.json・hooks.codex.jsonのPreToolUse matcherが被覆すべきagents_serverツール名の全体。
# 集合の一致を確かめるテスト（pretooluse/dispatch_test.py）が実装側の集合として参照するため、下線接頭辞を付けない。
AGENTS_SERVER_HOOK_TOOL_NAMES = _AGENTS_SERVER_TOOL_NAMES


def _check_task_stop(session_id: str, tool_input: dict) -> str | None:
    """自セッションのバックグラウンドタスクの所有記録または対象別の停滞検知完了記録がある`TaskStop`だけを許可する。

    停止対象が状態キー`background_task_ids`へ記録済みの場合は遮断しない。
    このキーは、PostToolUseがBashの`run_in_background`指定の応答とバックグラウンドタスクへの移行通知から取得したタスクID、
    およびAgent・Taskの背景起動の応答が返した`agentId`を記録したものであり、
    自セッションが起動して停止用の識別子を保持している対象を表す。
    起動主体の確認を要する遮断の対象は、自セッションの起動記録が無い停止に限る。

    `stall_detection_completed_at_by_task`に5分以内の一致記録がある場合も遮断しない。
    この記録は待機手順を完了した主体が対象別に作成し、成功したPostToolUse(TaskStop)が消費する。

    いずれの記録も無い対象は、再実行回数にかかわらず遮断する。
    """
    now = time.time()
    state = read_state(session_id)
    recorded = state.get("background_task_ids")
    recorded_ids = {value for value in recorded if isinstance(value, str)} if isinstance(recorded, list) else set()
    targets = target_ids(tool_input)
    if targets & recorded_ids or has_recent_completion(session_id, targets, now=now):
        return None
    return _block_notice(
        "TaskStopの対象には、バックグラウンドタスクの所有記録も停滞検知完了記録も無い。",
        fix=(
            "自セッションが起動した対象はバックグラウンドタスクの所有記録に一致する識別子を指定してください。"
            "その他の対象は、`active_tool_uses`と`api_error`が無く活動が止まっていることを確かめて停滞を確定し、"
            "対象別の停滞検知完了記録を作成してからTaskStopを実行してください。"
            "ユーザーの介入では停止せず、採否を確定した差分を稼働中の担当へ追送してください。"
            "記録は`atk run-script record-stall-detection -- "
            "--session-id <現在のCLAUDE_CODE_SESSION_ID> --task-id <停止対象の完全なタスクID>`で作成し、"
            "終了コード0を返した対象だけを5分以内に停止してください。"
        ),
        details="停止対象: " + ", ".join(sorted(targets)),
    )


# --- Codex App Server: isSidechainプローブ ---


def _record_iss_sidechain_probe(
    session_id: str,
    tool_name: str,
    payload: dict,
) -> None:
    """多重ネスト構成でのisSidechain実値採取用のデバッグログ記録。  pyfltr: allow-comment

    暫定機構: fb7 の実サンプル採取が目的。
    十分なサンプルが集まり代替判定機構が実装された時点で本ヘルパーは削除する。
    ログ出力先はtempfile.gettempdir()起点でsession_id単位に分離する
    （`session_record_paths.stop_log_path`の先例に揃える）。
    ローテーションと追記は`_file_lock.locked_rotate_and_append`へ委譲する。
    """
    try:
        log_dir = pathlib.Path(tempfile.gettempdir())
        safe_session_id = re.sub(r"[^A-Za-z0-9_-]", "_", session_id or "unknown")
        log_path = log_dir / f"claude-agent-toolkit-issidechain-{safe_session_id}.log"
        state = read_state(session_id) if session_id else {}
        entry = {
            "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
            "session_id": session_id,
            "tool_name": tool_name,
            "isSidechain": payload.get("isSidechain"),
            "transcript_path": payload.get("transcript_path"),
            "cwd": payload.get("cwd"),
            "current_plan_file_path": state.get("current_plan_file_path") if isinstance(state, dict) else None,
        }
        _locked_rotate_and_append(log_path, json.dumps(entry, ensure_ascii=False) + "\n", 1_000_000)
    except OSError:
        pass


def _check_agents_server_continuation_target(session_id: str, tool_input: dict, *, actor: str | None = None) -> Decision:
    remote_session_id = tool_input.get("session_id")
    if not isinstance(remote_session_id, str) or not remote_session_id:
        return Decision(allow=True)
    state = read_state(session_id)
    record = _agents_server_observations.session_record(state, remote_session_id)
    if record is not None and record.get("recovered_start") is True and record.get("launcher_agent_id") != actor:
        return Decision(
            block=_block_notice("起動を回復した主体と操作の呼出主体が異なる。", fix="起動時の主体から操作してください。")
        )
    return Decision(allow=True)
