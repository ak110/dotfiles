"""agents_serverの観測の記録の書き込みと読み取り。

記録はセッション状態の`agents_server_sessions`（委譲先sessionごとの公開状態、観測待ち`pending_observation`と
呼出主体`owner_agent_id`）と`agents_server_cwd_by_session`（委譲先sessionごとの`cwd`）である。
PostToolUseがagents_serverのMCPツールと`atk agents wait`の実行結果を本モジュールで記録し、
Stopの未観測作業の警告（`agents_server_session_advisor`）・Stopの継続判定（`background_tasks`）・
終了工程の証拠（`termination_evidence`）・PreToolUseの続行判定（`pretooluse/agent_checks`）が同じ記録を本モジュールで読む。
記録の形を知るモジュールを1つにし、書き手と読み手の食い違いを防ぐ。
"""

import hashlib
import json
import os
import pathlib
import re
import secrets
from collections.abc import Iterator

from agent_toolkit._agents_server import tool_names as _agents_server_tool_names
from agent_toolkit._common import agents_server_tools

# 委譲の観測でだけ使う依存（設定・利用枠・pydanticまで読み込む）は、通常のBashのPostToolUseで毎回読み込まない。
lazy from agent_toolkit._agents_server import launch_prompts, shared_layout, shared_roots, wait_body_observation, wait_targets
lazy from agent_toolkit._common import delegated_session as _delegated_session
lazy from agent_toolkit._common import session_launchers, session_registry, state_paths, task_documents
lazy from agent_toolkit._common.file_lock import acquire_lock, release_lock
lazy from agent_toolkit._common.session_state import read_state, update_state
lazy from agent_toolkit._common.shell_segments import extract_execution_segments
lazy from agent_toolkit._common.shell_tokens import is_agents_wait_command
lazy from agent_toolkit._hooks.agent_id import resolve_hook_agent_id
lazy from agent_toolkit._hooks.notice import NoticeText, resolve_notice_in_state
lazy from agent_toolkit._hooks.notice_render import (
    agents_server_missing_response,
    agents_server_wait_registration_failed,
    repeated_tool_outcome,
)

# Claude CodeとCodexが生成するagents_serverの完全修飾MCP tool名。
_AGENTS_SERVER_NAMESPACES = _agents_server_tool_names.MCP_NAMESPACES


# 統合前の起動ツール名を公開する従来のサーバーが稼働中でも、同じ観測義務とcwdを記録する。
_AGENTS_SERVER_START_OPERATIONS = _agents_server_tool_names.RECORDED_START_OPERATIONS


_AGENTS_SERVER_START_TOOLS = frozenset(
    f"{namespace}{tool}" for namespace in _AGENTS_SERVER_NAMESPACES for tool in _AGENTS_SERVER_START_OPERATIONS
)


_AGENTS_SERVER_SEND_TOOLS = frozenset(f"{namespace}send_message" for namespace in _AGENTS_SERVER_NAMESPACES)


_AGENTS_SERVER_KILL_TOOLS = frozenset(f"{namespace}kill" for namespace in _AGENTS_SERVER_NAMESPACES)


_AGENTS_SERVER_STOP_TOOLS = frozenset(f"{namespace}stop" for namespace in _AGENTS_SERVER_NAMESPACES)


_AGENTS_SERVER_LIST_TOOLS = frozenset(f"{namespace}list" for namespace in _AGENTS_SERVER_NAMESPACES)


_AGENTS_SERVER_TOOL_NAMES = (
    _AGENTS_SERVER_START_TOOLS | _AGENTS_SERVER_SEND_TOOLS | _AGENTS_SERVER_KILL_TOOLS | _AGENTS_SERVER_STOP_TOOLS
)


_AGENTS_SERVER_DIAGNOSTIC_TOOLS = _AGENTS_SERVER_TOOL_NAMES | _AGENTS_SERVER_LIST_TOOLS


_AGENTS_SERVER_SHOW_TOOLS = frozenset(f"{namespace}show" for namespace in _AGENTS_SERVER_NAMESPACES)


# hooks.json・hooks.codex.jsonのPostToolUse matcherが被覆すべきagents_serverツール名の全体。
# 集合の一致を確かめるテスト（posttooluse_test.py）が実装側の集合として参照するため、下線接頭辞を付けない。
_ASYNC_START_RESULT_TOOLS = {
    namespace + operation
    for namespace in _AGENTS_SERVER_NAMESPACES
    for operation in agents_server_tools.ASYNC_START_RESULT_OPERATIONS
}
AGENTS_SERVER_HOOK_TOOL_NAMES = (
    _AGENTS_SERVER_TOOL_NAMES | _AGENTS_SERVER_SHOW_TOOLS | _AGENTS_SERVER_LIST_TOOLS | _ASYNC_START_RESULT_TOOLS
)


_AGENTS_SERVER_SESSION_CWD_KEY = "agents_server_cwd_by_session"


_AGENTS_SERVER_SESSION_STATE_KEY = "agents_server_sessions"

_OPERATION_OBSERVATIONS = "recent_tool_operation_observations"
_OPERATION_WINDOW_SECONDS = 300


def _extract_agents_server_structured_response(tool_response: object) -> dict:
    if isinstance(tool_response, dict):
        structured = tool_response.get("structuredContent")
        return structured if isinstance(structured, dict) else tool_response
    if isinstance(tool_response, str):
        try:
            parsed = json.loads(tool_response)
        except json.JSONDecodeError, TypeError:
            return {}
        return _extract_agents_server_structured_response(parsed) if isinstance(parsed, dict) else {}
    return {}


def _exec_envelope_outcome(response: object) -> str | None:
    if isinstance(response, dict):
        response = response.get("content")
    if isinstance(response, list) and len(response) >= 2:
        header, message = response[:2]
        if not all(isinstance(block, dict) and block.get("type") in {"input_text", "text"} for block in (header, message)):
            return None
        response = f"{header.get('text', '')}{message.get('text', '')}"
    if not isinstance(response, str):
        return None
    header, separator, output = response.partition("\nOutput:\n")
    lines = header.splitlines()
    if not separator or len(lines) != 2 or not lines[1].startswith("Wall time "):
        return None
    if lines[0] == "Script failed" and output.startswith("Script error:"):
        return "実行失敗"
    return "前進" if lines[0] == "Script completed" else None


def _operation_outcome(payload: dict, tool_name: str) -> str | None:
    if payload.get("hook_event_name") == "PostToolUseFailure":
        return "実行失敗"
    if payload.get("hook_event_name") != "PostToolUse":
        return None
    response = payload.get("tool_response")
    if tool_name == "functions.exec" and (outcome := _exec_envelope_outcome(response)) is not None:
        return outcome
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except json.JSONDecodeError:
            return None
    if not isinstance(response, dict):
        return None
    value = _extract_agents_server_structured_response(response)
    if any(part.get(key) is True for part in (response, value) for key in ("isError", "is_error", "timed_out")):
        return "実行失敗"
    if tool_name == "functions.exec":
        exit_code = value.get("exit_code")
        return (
            ("前進" if exit_code == 0 else "実行失敗")
            if isinstance(exit_code, int) and not isinstance(exit_code, bool)
            else None
        )
    if tool_name.endswith("__start_status"):
        match value.get("request_status"):
            case "pending":
                return "起動結果を待機中"
            case "unknown" | "not_found":
                return "起動結果が未確定"
            case "failed":
                return "実行失敗"
            case "started":
                return "前進" if isinstance(value.get("session_id"), str) else None
            case _:
                return None
    if tool_name.endswith("__start_submit"):
        return None
    if isinstance(value.get("sessions"), list) or isinstance(value.get("session_id"), str):
        return "前進"
    if "error" in value and "status" not in value:
        return "実行失敗"
    return None


def operation_notice(payload: dict, *, now: float) -> NoticeText | None:
    tool_name = payload.get("tool_name")
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id or not isinstance(tool_name, str):
        return None
    if tool_name in AGENTS_SERVER_HOOK_TOOL_NAMES:
        family, operation = "agents_server", tool_name.rsplit("__", 1)[-1]
    elif tool_name == "functions.exec":
        family = operation = tool_name
    else:
        return None
    if (outcome := _operation_outcome(payload, tool_name)) is None:
        return None
    args = payload.get("tool_input")
    if isinstance(args, dict):
        target = tuple(args.get(key, "") for key in ("request_id", "session_id", "cwd", "input"))
        target = tuple(value[:1024] if isinstance(value, str) else "" for value in target)
    else:
        target = (args[:1024],) if isinstance(args, str) else ()
    signature = hashlib.sha256(json.dumps([operation, target]).encode()).hexdigest()
    notice = None

    def record(state: dict) -> dict | None:
        nonlocal notice
        observations = state.get(_OPERATION_OBSERVATIONS, {})
        previous = observations.get(family, {})
        elapsed = now - previous.get("at", -_OPERATION_WINDOW_SECONDS)
        if elapsed < 0:
            return None
        if elapsed >= _OPERATION_WINDOW_SECONDS:
            previous = {}
        last_progress = previous.get("progress")
        count = 0
        if outcome == "前進":
            if previous.get("status") == outcome and last_progress == operation:
                return None
            last_progress = operation
        else:
            same_status = previous.get("status") == outcome
            same_target = previous.get("signature") == signature
            contiguous = same_status and (same_target or outcome == "実行失敗")
            count = min(previous.get("count", 0) + 1, 3) if contiguous else 1
            if count == 2:
                notice = repeated_tool_outcome(
                    family=family,
                    operation=operation,
                    previous_operation=None if same_target else previous["operation"],
                    outcome=outcome,
                    last_progress=last_progress,
                )
        current = {
            "at": now,
            "operation": operation,
            "status": outcome,
            "signature": signature,
            "count": count,
            "progress": last_progress,
        }
        return {**state, _OPERATION_OBSERVATIONS: {**observations, family: current}}

    return notice if update_state(session_id, record) else None


def _agents_server_response_failed(response: object, *, moved_to_background: bool) -> bool:
    """MCPの失敗標識と、構造化成功応答を持たないToolError本文を除外する。"""
    if isinstance(response, str):
        if response.lstrip().startswith("ToolError:"):
            return True
        try:
            response = json.loads(response)
        except json.JSONDecodeError:
            return not moved_to_background
    if isinstance(response, dict):
        if response.get("isError") is True or response.get("is_error") is True:
            return True
        structured = response.get("structuredContent")
        if isinstance(structured, dict):
            return _agents_server_response_failed(structured, moved_to_background=moved_to_background)
        # 正常show/killが返す終了session自身のerrorはツールの失敗ではない。
        if "error" in response and "status" not in response:
            return True
        if "content" not in response:
            return False
        response = response["content"]
    if isinstance(response, list):
        texts = [entry.get("text") for entry in response if isinstance(entry, dict) and entry.get("type") == "text"]
        return any(
            _agents_server_response_failed(text, moved_to_background=moved_to_background)
            for text in texts
            if isinstance(text, str)
        )
    return False


def _is_nonempty_absolute_cwd(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and pathlib.PurePath(value).is_absolute()


def _agents_server_remote_session_id(tool_input: object, structured: dict, tool_name: str) -> str | None:
    source = structured if tool_name in _AGENTS_SERVER_START_TOOLS else tool_input
    value = source.get("session_id") if isinstance(source, dict) else None
    return value if isinstance(value, str) and value else None


def _agents_server_recorded_cwd(session_id: str, payload: dict, structured: dict, tool_name: str) -> object:
    tool_input = payload.get("tool_input")
    if tool_name in _AGENTS_SERVER_START_TOOLS:
        handoff_from = tool_input.get("handoff_from") if isinstance(tool_input, dict) else None
        if isinstance(handoff_from, str) and handoff_from:
            response_cwd = structured.get("cwd")
            return response_cwd if _is_nonempty_absolute_cwd(response_cwd) else None
        input_cwd = tool_input.get("cwd") if isinstance(tool_input, dict) else None
        return input_cwd if _is_nonempty_absolute_cwd(input_cwd) else None
    state = read_state(session_id)
    remote_session_id = _agents_server_remote_session_id(tool_input, structured, tool_name)
    cwd_map = state.get(_AGENTS_SERVER_SESSION_CWD_KEY)
    return cwd_map.get(remote_session_id) if isinstance(cwd_map, dict) else None


def _agents_server_model_type(tool_input: dict, operation: str) -> str | None:
    model_type = tool_input.get("model_type")
    if isinstance(model_type, str):
        return model_type
    mode = _agents_server_tool_names.start_mode(operation, tool_input)
    if mode == "task":
        task_path = tool_input.get("subagent_md_path")
        if not isinstance(task_path, str):
            return None
        path = pathlib.Path(task_path)
        if not path.is_absolute():
            name = f"{task_path}{task_documents.TASK_DOCUMENT_SUFFIX}"

            path = task_documents.role_document_directory(launch_prompts.PLUGIN_ROOT) / name
        declaration = task_documents.read_declaration(path)
        if isinstance(declaration, task_documents.TaskDocumentDeclaration) and declaration.model_type is not None:
            return declaration.model_type

        return launch_prompts.TASK_MODEL_TYPES.get(path.name)
    if mode is None:
        return None
    return _agents_server_tool_names.START_MODE_MODEL_TYPES.get(mode)


def _agents_server_missing_response_fields(session_id: str, payload: dict, structured: dict, tool_name: str) -> list[str]:
    operation = tool_name.rsplit("__", 1)[-1]
    if operation == "stop":
        return []
    missing: list[str] = []
    if not structured:
        missing.append("response")
    required_fields: tuple[str, ...]
    if tool_name in _AGENTS_SERVER_START_TOOLS:
        required_fields = ("session_id", "status", "root_session_id")
    elif tool_name in _AGENTS_SERVER_LIST_TOOLS:
        required_fields = ("root_session_id",)
    elif operation in {"wait", "kill"}:
        required_fields = ("status",)
    elif operation == "send_message":
        required_fields = ("delivery",)
    else:
        required_fields = ()
    for field in required_fields:
        value = structured.get(field)
        if (
            not isinstance(value, str)
            or not value.strip()
            or (field == "root_session_id" and not shared_layout.valid_session_id(value))
        ):
            missing.append(field)
    if tool_name in _AGENTS_SERVER_START_TOOLS and not _is_nonempty_absolute_cwd(
        _agents_server_recorded_cwd(session_id, payload, structured, tool_name)
    ):
        missing.append("cwd")
    return missing


def _live_child_session_cwds(structured: dict) -> list[tuple[str, str]]:
    entries = structured.get("live_child_sessions")
    if not isinstance(entries, list):
        return []
    pairs: list[tuple[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        child_session_id = entry.get("session_id")
        child_cwd = entry.get("cwd")
        if isinstance(child_session_id, str) and child_session_id and isinstance(child_cwd, str) and child_cwd:
            pairs.append((child_session_id, child_cwd))
    return pairs


_START_OBSERVATIONS_KEY = "agents_server_start_observations"
_PENDING_START_OBSERVATIONS_KEY = "agents_server_pending_start_observations"
_PENDING_SEND_DELIVERIES_KEY = "agents_server_pending_send_deliveries"
_SEND_DELIVERY_FINGERPRINT_KEYS = (
    "session_id",
    "prompt",
    "message",
    "instruction",
    "extra_params",
    "supplement",
    "contract_changes",
    "new_assignment",
)


def _send_delivery_fingerprint(actor: str, tool_input: dict) -> str | None:
    target = tool_input.get("session_id")
    if not isinstance(target, str) or not target:
        return None
    canonical = {key: tool_input.get(key) for key in _SEND_DELIVERY_FINGERPRINT_KEYS if tool_input.get(key) is not None}
    if "message" in canonical and "prompt" not in canonical:
        canonical["prompt"] = canonical.pop("message")
    payload = json.dumps({"actor": actor, "input": canonical}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def send_message_delivery_input(session_id: str, tool_input: dict, actor: str) -> dict | None:
    if not shared_layout.valid_session_id(session_id):
        return None
    existing_input = tool_input.get("delivery_id")
    if isinstance(existing_input, str) and existing_input.strip():
        return None
    fingerprint = _send_delivery_fingerprint(actor, tool_input)
    if fingerprint is None:
        return None
    selected_id: str | None = None

    def remember(state: dict) -> dict:
        nonlocal selected_id
        pending = state.get(_PENDING_SEND_DELIVERIES_KEY)
        pending_map = dict(pending) if isinstance(pending, dict) else {}
        existing = pending_map.get(fingerprint)
        delivery_id = existing if isinstance(existing, str) and existing else f"hook-{secrets.token_hex(16)}"
        selected_id = delivery_id
        pending_map.pop(fingerprint, None)
        pending_map[fingerprint] = delivery_id
        state[_PENDING_SEND_DELIVERIES_KEY] = dict(list(pending_map.items())[-128:])
        return state

    if not update_state(session_id, remember) or selected_id is None:
        return None
    return {**tool_input, "delivery_id": selected_id}


def _clear_pending_send_delivery(session_id: str, actor: str, tool_input: dict) -> None:
    fingerprint = _send_delivery_fingerprint(actor, tool_input)
    observed = tool_input.get("delivery_id")

    def clear(state: dict) -> dict | None:
        pending = state.get(_PENDING_SEND_DELIVERIES_KEY)
        if not isinstance(pending, dict):
            return None
        updated = {
            key: value
            for key, value in pending.items()
            if key != fingerprint and (not isinstance(observed, str) or value != observed)
        }
        if len(updated) == len(pending):
            return None
        state[_PENDING_SEND_DELIVERIES_KEY] = updated
        return state

    update_state(session_id, clear)


def _start_request_fingerprint(actor: str, tool_input: dict) -> str:
    cleaned = {key: value for key, value in tool_input.items() if key != session_launchers.START_OBSERVATION_KEY}
    payload = json.dumps({"actor": actor, "input": cleaned}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def start_observation_input(session_id: str, tool_input: dict, actor: str) -> dict | None:
    cwd = tool_input.get("cwd")
    if not shared_layout.valid_session_id(session_id) or not _is_nonempty_absolute_cwd(cwd):
        return None
    fingerprint = _start_request_fingerprint(actor, tool_input)
    selected_token: str | None = None

    def remember(state: dict) -> dict:
        nonlocal selected_token
        pending = state.get(_PENDING_START_OBSERVATIONS_KEY)
        pending_map = dict(pending) if isinstance(pending, dict) else {}
        existing = pending_map.get(fingerprint)
        token = existing if isinstance(existing, str) and existing else secrets.token_hex(16)
        selected_token = token
        pending_map.pop(fingerprint, None)
        pending_map[fingerprint] = token
        state[_PENDING_START_OBSERVATIONS_KEY] = dict(list(pending_map.items())[-128:])
        observations = {**state.get(_START_OBSERVATIONS_KEY, {}), token: actor}
        state[_START_OBSERVATIONS_KEY] = dict(list(observations.items())[-128:])
        return state

    if not update_state(session_id, remember) or selected_token is None:
        return None
    return {**tool_input, session_launchers.START_OBSERVATION_KEY: selected_token}


def _clear_pending_start_observation(session_id: str, actor: str, tool_input: dict) -> None:
    fingerprint = _start_request_fingerprint(actor, tool_input)
    observed = tool_input.get(session_launchers.START_OBSERVATION_KEY)

    def clear(state: dict) -> dict | None:
        pending = state.get(_PENDING_START_OBSERVATIONS_KEY)
        if not isinstance(pending, dict):
            return None
        updated = {
            key: value
            for key, value in pending.items()
            if key != fingerprint and (not isinstance(observed, str) or value != observed)
        }
        if len(updated) == len(pending):
            return None
        state[_PENDING_START_OBSERVATIONS_KEY] = updated
        return state

    update_state(session_id, clear)


def _record_child_session_cwds(session_id: str, structured: dict, tool_input: dict, owner_agent_id: str) -> None:
    remote_session_id = tool_input.get("session_id")
    if not isinstance(remote_session_id, str) or structured.get("session_id") != remote_session_id:
        return
    pairs = [
        (remote_session_id, structured.get("cwd")),
        *(pair for pair in _live_child_session_cwds(structured) if pair[0] != remote_session_id),
    ]
    directory = session_launchers.registry_directory(state_paths.state_dir())
    pairs = [
        (remote_id, cwd)
        for remote_id, cwd in pairs
        if shared_layout.valid_session_id(remote_id)
        and _is_nonempty_absolute_cwd(cwd)
        and session_launchers.read_launcher(directory / f"{remote_id}.json") == session_id
    ]
    if not pairs:
        return

    def _mutator(state: dict) -> dict | None:
        cwd_map = state.setdefault(_AGENTS_SERVER_SESSION_CWD_KEY, {})
        changed = False
        for child_session_id, child_cwd in pairs:
            record = session_record(state, child_session_id)
            if record is None:
                if child_session_id != remote_session_id or not isinstance(child_cwd, str):
                    continue
                token = session_launchers.read_start_observation(directory / f"{child_session_id}.json", session_id, child_cwd)
                observations = state.get(_START_OBSERVATIONS_KEY, {})
                if token is None or observations.get(token) != owner_agent_id:
                    continue
                observations.pop(token)
                state.setdefault(_AGENTS_SERVER_SESSION_STATE_KEY, {})[child_session_id] = {
                    "session_id": child_session_id,
                    "launcher_agent_id": owner_agent_id,
                    "recovered_start": True,
                    "owner_agent_id": owner_agent_id,
                    "status": structured.get("status"),
                    "pending_observation": True,
                }
                changed = True
            elif record.get("launcher_agent_id") != owner_agent_id:
                continue
            if cwd_map.get(child_session_id) != child_cwd:
                cwd_map[child_session_id] = child_cwd
                changed = True
        return state if changed else None

    update_state(session_id, _mutator)


def _record_agents_server_root_alias(session_id: str, structured: dict) -> None:
    if _delegated_session.owner_session_id(os.environ) is not None:
        return
    root_session_id = structured.get("root_session_id")
    if not shared_layout.valid_session_id(session_id):
        return
    if not isinstance(root_session_id, str) or not shared_layout.valid_session_id(root_session_id):
        return
    shared_roots.write_root_alias(session_id, root_session_id)


def _record_agents_server_session_state(
    session_id: str,
    structured: dict,
    *,
    operation: str,
    owner_agent_id: str,
    cwd: str | None = None,
    model_type: str | None = None,
    remote_session_id: str | None = None,
    fallback_status_host_session: str | None = None,
) -> NoticeText | None:
    if remote_session_id is None:
        value = structured.get("session_id")
        remote_session_id = value if isinstance(value, str) and value else None
    if remote_session_id is None:
        return None

    def _mutator(state: dict) -> dict | None:
        sessions = state.setdefault(_AGENTS_SERVER_SESSION_STATE_KEY, {})
        previous = sessions.get(remote_session_id)
        previous = previous if isinstance(previous, dict) else {}
        status = structured.get("status")
        if operation == "send_message":
            delivery = structured.get("delivery")
            status = "running" if delivery in {"reply_started", "reply_ambiguous"} else previous.get("status")
        if not isinstance(status, str):
            return None
        record = dict(previous)
        record.pop("cwd", None)
        record.pop("_".join(("result", "retrieved")), None)
        record.update({"session_id": remote_session_id, "status": status})
        if model_type is not None:
            record["model_type"] = model_type
        if operation in _AGENTS_SERVER_START_OPERATIONS:
            record["pending_observation"] = True
            record["owner_agent_id"] = owner_agent_id
            record.setdefault("launcher_agent_id", owner_agent_id)
        elif operation == "send_message":
            delivery = structured.get("delivery")

            if delivery in {"reply_started", "reply_ambiguous"}:
                record["pending_observation"] = True
                record["owner_agent_id"] = owner_agent_id
        elif operation == "kill":
            record["pending_observation"] = False
        kill_requested = structured.get("kill_requested")
        if isinstance(kill_requested, bool):
            record["kill_requested"] = kill_requested
        turn_id = structured.get("turn_id")
        if isinstance(turn_id, str) and turn_id:
            record["turn_id"] = turn_id
        if status == "running":
            record.pop("error", None)
        elif structured.get("error") is not None:
            record["error"] = structured["error"]
        if structured.get("agent_message") is not None:
            record["agent_message"] = structured["agent_message"]
        changed = sessions.get(remote_session_id) != record
        if changed:
            if (
                previous.get("pending_observation") is False
                and previous.get("owner_agent_id") == owner_agent_id
                and record.get("pending_observation") is True
                and record.get("owner_agent_id") == owner_agent_id
            ):
                resolve_notice_in_state(state, "agents_server_session_advisor", "evaluate", subject=owner_agent_id)
            sessions[remote_session_id] = record
        cwd_map = state.setdefault(_AGENTS_SERVER_SESSION_CWD_KEY, {})
        if isinstance(cwd, str) and cwd and cwd_map.get(remote_session_id) != cwd:
            cwd_map[remote_session_id] = cwd
            changed = True

        for child_session_id, child_cwd in _live_child_session_cwds(structured):
            if cwd_map.get(child_session_id) != child_cwd:
                cwd_map[child_session_id] = child_cwd
                changed = True
        return state if changed else None

    update_state(session_id, _mutator)
    starts_reply = operation == "send_message" and structured.get("delivery") in {"reply_started", "reply_ambiguous"}
    if operation in _AGENTS_SERVER_START_OPERATIONS or starts_reply:
        try:
            identity = shared_roots.resolve_wait_identity(os.environ, None)
            if (
                identity is None
                and _delegated_session.owner_session_id(os.environ) is not None
                and fallback_status_host_session is not None
                and shared_layout.valid_session_id(fallback_status_host_session)
            ):
                environment = dict(os.environ)
                environment["AGENT_TOOLKIT_STATUS_HOST_SESSION"] = fallback_status_host_session
                identity = shared_roots.resolve_wait_identity(environment, None)
        except ValueError as error:
            return agents_server_wait_registration_failed(error=str(error))
        if identity is not None and shared_layout.valid_session_id(remote_session_id):
            wait_targets.retain_wait_targets(
                identity.root_session_id,
                identity.file_name,
                [remote_session_id],
            )
    return None


def _remove_agents_server_session_record(session_id: str, remote_session_id: str | None) -> None:
    """破棄したsessionの記録を状態キーから除去する。

    `stop`は実行中turnを持つsessionと未終了のsessionを拒否するため、その成功応答は
    そのsessionが終了済み、期限切れまたは既破棄のいずれかであることを含意する。
    """
    if remote_session_id is None:
        return

    def _mutator(state: dict) -> dict | None:
        sessions = state.get(_AGENTS_SERVER_SESSION_STATE_KEY)
        if not isinstance(sessions, dict) or remote_session_id not in sessions:
            return None
        del sessions[remote_session_id]
        return state

    update_state(session_id, _mutator)


def _clear_agents_server_pending_observation(session_id: str, owner_agent_id: str) -> None:
    """呼出主体が所有する全sessionの観測待ちを解消する。

    待機は対象sessionを入力に持たず、呼出主体が保持するsession全体を観測するため、
    所有者が一致する既存記録の全件を対象とする。記録がないsessionへ新規の記録は作成しない。
    """

    def _mutator(state: dict) -> dict | None:
        sessions = state.get(_AGENTS_SERVER_SESSION_STATE_KEY)
        if not isinstance(sessions, dict):
            return None
        changed = False
        for record in sessions.values():
            if (
                isinstance(record, dict)
                and record.get("owner_agent_id") == owner_agent_id
                and record.get("pending_observation") is not False
            ):
                record["pending_observation"] = False
                changed = True
        return state if changed else None

    update_state(session_id, _mutator)


def _record_agents_server_observation_attempt(
    session_id: str,
    tool_input: dict,
    *,
    operation: str,
) -> None:
    """バックグラウンドタスクへ移った`kill`の移行通知から観測の試みだけを記録する。

    実行環境が呼び出しをバックグラウンドタスクへ移すと構造化応答が返らないため、応答の`session_id`と
    `status`を入力とする`_record_agents_server_session_state`は何も更新せずに戻る。
    呼び出しが受理された時点で観測を試みたものとして扱い、応答境界へ到達しない場合でも
    `pending_observation`を偽にする。`tool_input`の`session_id`で解決した既存記録に限り、
    記録がないsessionへ新規の記録を作成しない。`status`・`turn_id`・`kill_requested`などの
    公開状態は移行通知から確定できないため更新しない。
    """
    if operation != "kill":
        return
    remote_session_id = tool_input.get("session_id")
    if not isinstance(remote_session_id, str) or not remote_session_id:
        return

    def _mutator(state: dict) -> dict | None:
        sessions = state.get(_AGENTS_SERVER_SESSION_STATE_KEY)
        if not isinstance(sessions, dict):
            return None
        record = sessions.get(remote_session_id)
        if not isinstance(record, dict) or record.get("pending_observation") is False:
            return None
        record["pending_observation"] = False
        return state

    update_state(session_id, _mutator)


_SIMPLE_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=([^\s$`\\'\"]+)")
_VARIABLE_WORD = re.compile(r"\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})")


def runs_agents_wait(command: object) -> bool:
    """`atk agents wait`の呼び出しを含むかを判定する。 pyfltr: allow-comment

    同じコマンド列の前の文で1語の値を代入した変数（`A=/path/atk; $A agents wait`）は先頭語として展開する。
    値がコマンド置換・変数・空白を含む代入と、環境から引き継いだ変数は確定できないため展開しない。
    """
    if not isinstance(command, str):
        return False
    assigned: dict[str, str] = {}
    for segment in extract_execution_segments(command):
        if not segment.resolved:
            for word in segment.raw_tokens:
                if match := _SIMPLE_ASSIGNMENT.fullmatch(word):
                    assigned[match[1]] = match[2]
                elif (name := word.partition("=")[0]) and "=" in word:
                    assigned.pop(name, None)
            continue
        tokens = segment.tokens
        if tokens and (variable := _VARIABLE_WORD.fullmatch(tokens[0])) is not None:
            value = assigned.get(variable[1] or variable[2])
            if value is None:
                continue
            tokens = (value, *tokens[1:])
        if is_agents_wait_command(tokens):
            return True
    return False


def record_wait_observation_attempt(session_id: str, command: str, owner_agent_id: str) -> None:
    if runs_agents_wait(command):
        _clear_agents_server_pending_observation(session_id, owner_agent_id)


def observe_tool(
    payload: dict, session_id: str, tool_name: str, tool_input: dict, *, moved_to_background: bool
) -> list[NoticeText]:
    """agents_serverのツールの実行結果を観測の記録へ反映し、記録できなかった項目の警告を返す。

    `moved_to_background`は実行環境が呼び出しをバックグラウンドタスクへ移し、構造化応答を返さなかったことを示す。
    """
    if tool_name not in AGENTS_SERVER_HOOK_TOOL_NAMES:
        return []
    response = payload.get("tool_response", {})
    if payload.get("hook_event_name") == "PostToolUseFailure" or _agents_server_response_failed(
        response, moved_to_background=moved_to_background
    ):
        return []
    structured = _extract_agents_server_structured_response(response)
    if tool_name in _ASYNC_START_RESULT_TOOLS:
        child = agents_server_tools.async_started_child_id(structured)
        if child is None or session_record(read_state(session_id), child) is not None:
            return []
        tool_name = tool_name.rsplit("__", 1)[0] + "__start"
        tool_input = {"cwd": structured.get("cwd"), "model_type": structured.get("model_type")}
        payload = {**payload, "tool_input": tool_input}
    # agents_serverの応答が`root_session_id`を持てば、操作名によらずここで1回だけ別名索引へ記録する。
    # 後続の待機対象の登録より前に置き、再起動後の最初の操作が`send_message`でも、
    # 登録と`atk agents wait`が同じルートを使えるようにする。
    _record_agents_server_root_alias(session_id, structured)

    if tool_name in _AGENTS_SERVER_SHOW_TOOLS:
        _record_child_session_cwds(session_id, structured, tool_input, resolve_hook_agent_id(payload))
        return []

    if tool_name in _AGENTS_SERVER_LIST_TOOLS:
        missing = _agents_server_missing_response_fields(session_id, payload, structured, tool_name)
        if not missing:
            return []
        return [agents_server_missing_response(operation="list", missing=missing)]

    warnings: list[NoticeText] = []
    operation = tool_name.rsplit("__", 1)[-1]
    owner_agent_id = resolve_hook_agent_id(payload)
    if tool_name in _AGENTS_SERVER_DIAGNOSTIC_TOOLS and not moved_to_background:
        missing = _agents_server_missing_response_fields(session_id, payload, structured, tool_name)
        if missing:
            warnings.append(agents_server_missing_response(operation=operation, missing=missing))
    remote_session_id = _agents_server_remote_session_id(tool_input, structured, tool_name)
    if moved_to_background:
        _record_agents_server_observation_attempt(session_id, tool_input, operation=operation)
        return warnings
    fallback_status_host_session = session_id if tool_name.startswith("mcp__agents_server__") else None
    if tool_name in _AGENTS_SERVER_START_TOOLS:
        _clear_pending_start_observation(session_id, owner_agent_id, tool_input)
        cwd_value = _agents_server_recorded_cwd(session_id, payload, structured, tool_name)
        if isinstance(tool_input.get("handoff_from"), str):
            restored_type = structured.get("model_type")
            model_type = restored_type if isinstance(restored_type, str) else None
        else:
            model_type = _agents_server_model_type(tool_input, operation)
        failure = _record_agents_server_session_state(
            session_id,
            structured,
            operation=operation,
            owner_agent_id=owner_agent_id,
            cwd=cwd_value if isinstance(cwd_value, str) else None,
            model_type=model_type,
            remote_session_id=remote_session_id,
            fallback_status_host_session=fallback_status_host_session,
        )
    elif operation == "stop":
        _remove_agents_server_session_record(session_id, remote_session_id)
        failure = None
    else:
        if operation == "send_message":
            _clear_pending_send_delivery(session_id, owner_agent_id, tool_input)
        failure = _record_agents_server_session_state(
            session_id,
            structured,
            operation=operation,
            owner_agent_id=owner_agent_id,
            remote_session_id=remote_session_id,
            fallback_status_host_session=fallback_status_host_session,
        )
    if failure is not None:
        warnings.append(failure)
    return warnings


def session_record(state: dict, remote_session_id: object) -> dict | None:
    sessions = state.get(_AGENTS_SERVER_SESSION_STATE_KEY)
    if not isinstance(sessions, dict) or not isinstance(remote_session_id, str):
        return None
    record = sessions.get(remote_session_id)
    return record if isinstance(record, dict) else None


def session_cwd(state: dict, remote_session_id: str) -> str | None:
    cwd_map = state.get(_AGENTS_SERVER_SESSION_CWD_KEY)
    cwd = cwd_map.get(remote_session_id) if isinstance(cwd_map, dict) else None
    return cwd if isinstance(cwd, str) and _is_nonempty_absolute_cwd(cwd) else None


def has_pending_owned_observation(state: object, owner_agent_id: str, *, conversation_id: str | None = None) -> bool:
    if not isinstance(state, dict):
        return False
    return next(_pending_owned_observations(state, owner_agent_id, conversation_id), None) is not None


def pending_session_ids(state: dict, owner_agent_id: str, *, conversation_id: str | None = None) -> list[str]:
    return sorted(_pending_owned_observations(state, owner_agent_id, conversation_id))


def _pending_owned_observations(state: dict, owner_agent_id: str, conversation_id: str | None) -> Iterator[str]:
    sessions = state.get(_AGENTS_SERVER_SESSION_STATE_KEY)
    if not isinstance(sessions, dict):
        return
    for session_id, record in sessions.items():
        if (
            not isinstance(session_id, str)
            or not isinstance(record, dict)
            or record.get("pending_observation") is not True
            or record.get("owner_agent_id") != owner_agent_id
        ):
            continue
        reference = record.get("wait_result_run")
        if (
            conversation_id
            and isinstance(reference, dict)
            and wait_body_observation.was_delivered(conversation_id, session_id, reference)
        ):
            continue
        yield session_id


def retained_running_session_ids(state: dict, owner_agent_id: str) -> list[str]:
    """観測を試みた後にも登録されている実行中の待機対象だけを返す。"""
    identity = shared_roots.resolve_wait_identity(os.environ, None)
    if identity is None:
        return []
    registered = _registered_wait_targets(identity.root_session_id, identity.file_name)
    return sorted(
        identifier
        for identifier in registered
        if (record := session_record(state, identifier)) is not None
        and record.get("owner_agent_id") == owner_agent_id
        and not record.get("kill_requested")
        and session_registry.resolve(identifier).state is session_registry.Resolution.RUNNING
    )


def own_waited_session_ids(session_ids: list[str]) -> set[str]:
    """現在の待機主体がロックを保持している場合だけ、その登録対象を返す。"""
    if not session_ids:
        return set()
    identity = shared_roots.resolve_wait_identity(os.environ, None)
    if identity is None or identity.file_name not in _held_wait_lock_owners(identity.root_session_id):
        return set()
    return set(session_ids) & _registered_wait_targets(identity.root_session_id, identity.file_name)


def actively_waited_session_ids(session_ids: list[str]) -> set[str]:
    """待機中の主体が待機対象としているsession識別子を返す。

    待機所有権は待機主体を単位とし、`atk agents wait`は
    `wait-locks/<待機主体のstatusファイル名>.lock`を保持して
    `wait-targets/<待機主体のstatusファイル名>/<対象session識別子>.json`へ対象を登録する。
    判定側も同じ単位で読み、対象session識別子を名前とするロックを探さない。
    """
    root_session_id = shared_roots.resolve_conversation_root_session_id(os.environ)
    if root_session_id is None:
        return set()
    targets = set(session_ids)
    if not targets:
        return set()
    active: set[str] = set()
    for owner_status_file in _held_wait_lock_owners(root_session_id):
        active |= targets & _registered_wait_targets(root_session_id, owner_status_file)
    return active


def _held_wait_lock_owners(root_session_id: str) -> list[str]:
    """待機所有権のロックを別プロセスが保持している待機主体を返す。"""
    lock_directory = shared_layout.status_directory(root_session_id) / "wait-locks"
    try:
        lock_paths = sorted(lock_directory.glob("*.lock"))
    except OSError:
        return []
    owners: list[str] = []
    for lock_path in lock_paths:
        try:
            with lock_path.open("r+b") as lock_file:
                try:
                    acquire_lock(lock_file, blocking=False)
                except OSError:
                    owners.append(lock_path.name.removesuffix(".lock"))
                else:
                    release_lock(lock_file)
        except OSError:
            continue
    return owners


def _registered_wait_targets(root_session_id: str, owner_status_file: str) -> set[str]:
    """待機主体の登録簿に残る待機対象のsession識別子を返す。

    この登録簿は`atk agents wait`が所有するため、本フックは読むだけで内容を変更しない。
    """
    directory = shared_layout.wait_targets_directory(root_session_id, owner_status_file)
    try:
        return {path.stem for path in directory.glob("*.json")}
    except OSError:
        return set()
