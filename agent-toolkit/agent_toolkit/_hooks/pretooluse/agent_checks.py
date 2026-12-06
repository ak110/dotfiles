r"""PreToolUse統合フックで、委譲先の起動・操作を判定する。 pyfltr: allow-comment"""

from __future__ import annotations

lazy import hashlib
lazy import json
lazy import os
lazy import time
lazy import typing

from agent_toolkit._agents_server import (
    tool_names as _agents_server_tool_names,
)
lazy from agent_toolkit._common import delegated_session
lazy from agent_toolkit._common.session_state import (
    read_state,
    update_state,
)
lazy from agent_toolkit._common.task_stop_state import has_recent_completion, target_ids
lazy from agent_toolkit._hooks import agent_id as _agent_id
lazy from agent_toolkit._hooks import agents_server_observations as _agents_server_observations
lazy from agent_toolkit._hooks.notice import _WARN_TAG
lazy from agent_toolkit._hooks.notice_render import generic_agent_block, generic_agent_launch, task_stop_targets
lazy from agent_toolkit._hooks.notice_text import TASK_STOP_OWNER_MISMATCH, TASK_STOP_OWNER_UNCONFIRMED
lazy from agent_toolkit._hooks.pretooluse.decision import Decision
lazy from agent_toolkit._hooks.pretooluse.notices import _block_notice, _llm_notice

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

_GENERIC_AGENT_TYPES = frozenset({"general-purpose", "Explore", "Plan", "claude"})
_GENERIC_AGENT_RETRY_KEY = "generic_agent_retry_by_actor"
_GENERIC_AGENT_RETRY_LIMIT = 32


def check_generic_agent_launch(payload: dict, tool_name: str, tool_input: dict) -> tuple[str | None, str | None]:
    """組み込みの汎用定義による起動を、主体が同じ入力で再発行するまで拒否する。 pyfltr: allow-comment

    戻り値は（拒否の通知, 非拒否の警告）で、どちらも無ければ対象外である。
    警告は起動を止めないため、1回の操作で並べた起動にも、警告を処置せずに続けた起動にも作用しない。
    拒否した入力の指紋は主体ごとに直近32件を保ち、並べた起動の全件を再発行できるようにする。
    同一入力の再発行は`Agent`ツールが要る理由を確かめた起動として通し、以後その主体の起動は警告だけにする。
    記録を保存できない場合は、案内した再発行も通せず拒否が続くため、警告だけを返して起動を通す。
    設計の経緯は`docs/development/design-hooks-pretooluse.md`「主体ごとの最初の起動の拒否（2026年12月6日）」にある。
    """
    if payload.get("runtime") == "agy" or delegated_session.is_lightweight_delegated(os.environ):
        return None, None
    agent_type = tool_input.get("subagent_type", "")
    if not isinstance(agent_type, str):
        return None, None
    agent_type = agent_type or "general-purpose"
    if agent_type not in _GENERIC_AGENT_TYPES:
        return None, None
    warning = _llm_notice(
        generic_agent_launch(agent_type=agent_type),
        tag=_WARN_TAG,
        subject=agent_type,
        removable_cause=False,
    )
    if _generic_agent_retry(payload, tool_name, tool_input) == "block":
        return _block_notice(generic_agent_block(agent_type=agent_type, tool_name=tool_name)), None
    return None, warning


def _generic_agent_retry(
    payload: dict, tool_name: str, tool_input: dict
) -> typing.Literal["block", "retry", "released"] | None:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    actor = _agent_id.resolve_hook_agent_id(payload)
    fingerprint = hashlib.sha256(json.dumps([tool_name, tool_input], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    outcome: typing.Literal["block", "retry", "released"] | None = None

    def update(state: dict) -> dict | None:
        nonlocal outcome
        records = state.get(_GENERIC_AGENT_RETRY_KEY)
        records = dict(records) if isinstance(records, dict) else {}
        record = records.get(actor)
        record = record if isinstance(record, dict) else {}
        if record.get("released") is True:
            outcome = "released"
            return None
        blocked = record.get("blocked")
        blocked = [value for value in blocked if isinstance(value, str)] if isinstance(blocked, list) else []
        if fingerprint in blocked:
            outcome = "retry"
            records[actor] = {"released": True}
        else:
            outcome = "block"
            records[actor] = {"blocked": [*blocked, fingerprint][-_GENERIC_AGENT_RETRY_LIMIT:]}
        state[_GENERIC_AGENT_RETRY_KEY] = records
        return state

    saved = update_state(session_id, update)
    return outcome if saved or outcome == "released" else None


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
    if not targets or targets & recorded_ids or has_recent_completion(session_id, targets, now=now):
        return None
    return _block_notice(TASK_STOP_OWNER_UNCONFIRMED, details=task_stop_targets(targets=sorted(targets)))


def _check_agents_server_continuation_target(session_id: str, tool_input: dict, *, actor: str | None = None) -> Decision:
    remote_session_id = tool_input.get("session_id")
    if not isinstance(remote_session_id, str) or not remote_session_id:
        return Decision(allow=True)
    state = read_state(session_id)
    record = _agents_server_observations.session_record(state, remote_session_id)
    if record is not None and record.get("recovered_start") is True and record.get("launcher_agent_id") != actor:
        return Decision(block=_block_notice(TASK_STOP_OWNER_MISMATCH))
    return Decision(allow=True)
