"""agents_serverのMCPツールの定義と、MCPサーバーのlifespanおよび依存の確認。"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import json
import logging
import os
import pathlib
import subprocess
import sys
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolRequestParams, CallToolResult, InputRequiredResult, TextContent, ToolAnnotations
from pydantic import Field

from agent_toolkit._agents_server import (
    child_environment,
    launch_requests,
    lifetime,
    logging_config,
    result_projection,
    send_retry,
    shared_roots,
    state,
    status_file,
    subagent_contract,
)
from agent_toolkit._agents_server import claude as claude_backend
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.launch_requests import task_document_label, task_document_request, validate_start_inputs
from agent_toolkit._agents_server.manager import DEFAULT_KILL_TIMEOUT, DEFAULT_SEND_MESSAGE_TIMEOUT, AgentsServerManager
from agent_toolkit._agents_server.manager_start import check_model_override
from agent_toolkit._agents_server.mcp_transport import AgentsServerMCP
from agent_toolkit._agents_server.responses import public_send_message_response, public_start_response
from agent_toolkit._agents_server.service_start_requests import register_start_request_tools
from agent_toolkit._agents_server.tool_descriptions import (
    COMMAND_DESCRIPTION,
    CWD_DESCRIPTION,
    EXTRA_PARAMS_DESCRIPTION,
    HANDOFF_FROM_DESCRIPTION,
    KIND_MCP_INSTRUCTIONS,
    LABEL_DESCRIPTION,
    MODE_DESCRIPTION,
    MODEL_TYPE_DESCRIPTION,
    PROMPT_DESCRIPTION,
    SEND_MESSAGE_CONTRACT_CHANGES_DESCRIPTION,
    SEND_MESSAGE_DESCRIPTION,
    SEND_MESSAGE_EXTRA_PARAMS_DESCRIPTION,
    SEND_MESSAGE_INSTRUCTION_DESCRIPTION,
    SEND_MESSAGE_MESSAGE_DESCRIPTION,
    SEND_MESSAGE_PROMPT_DESCRIPTION,
    SEND_MESSAGE_TIMEOUT_DESCRIPTION,
    SESSION_ID_DESCRIPTION,
    START_DESCRIPTION,
    SUBAGENT_MD_PATH_DESCRIPTION,
    SUMMARY_POLICY_DESCRIPTION,
    WHOLE_CONTRACT_PATH_DESCRIPTION,
    StartMode,
    parameter_description,
    schema_text,
)
from agent_toolkit._common import (
    agents_server_tools,
    delegated_session,
    function_hook_requests,
    mcp_environment,
    response_language_check,
    runtime_environment,
    runtime_inserted,
    session_launchers,
    session_registry,
    startup_features,
)
from agent_toolkit._common import inherited_venv as _inherited_venv
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.send_to_user import CLAUDE_TOOL_NAME, COMPLETION_KIND, normalize_completion_message
lazy from agent_toolkit._atk.send_to_user_recovery import resend_guidance
lazy from agent_toolkit._atk.wi import operation_permissions
lazy from agent_toolkit._common import completion_exit, send_misdetection, sent_warnings
lazy from agent_toolkit._common.operation_approvals import request_display

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")

if TYPE_CHECKING:
    from agent_toolkit._agents_server.service_context import ServiceManagers


_MANAGER = AgentsServerManager()
_SERVICE_MANAGERS: ServiceManagers | None = None
_UI_DELEGATED = delegated_session.is_delegated(os.environ)
_SELECTED_MANAGER: contextvars.ContextVar[AgentsServerManager | None] = contextvars.ContextVar(
    "agents_server_request_manager", default=None
)


def _manager() -> AgentsServerManager:
    return _SELECTED_MANAGER.get() or _MANAGER


# 会話内modが応答しない場合（ホストUIの無い実行、mod未導入、Codex）の、要求とホストごとの回復操作。
# Codexには会話内modが無く、MCPサーバーとpluginは会話の起動時に読み込まれる。
_UI_UNAVAILABLE_NEXT_ACTIONS: dict[str, dict[str, str]] = {
    "apply_runtime_changes": {
        "claude": (
            "反映は予約されていない。ユーザーへ、agents_server・pyfltrは`/mcp`で対象のMCPサーバーを再接続し、"
            "pluginsは`/reload-plugins`を実行するよう依頼する。ホストUIの無い実行（`claude -p`など）では次の起動から反映される"
        ),
        "codex": (
            "Codexには会話内modが無く、反映を予約できない。"
            "ユーザーへ、この会話を終了して`codex resume`で再開し、MCPサーバーとpluginを読み込み直すよう依頼する"
        ),
    },
    "compact_conversation": {
        "claude": "圧縮は予約されていない。ユーザーへ`/compact`の実行を依頼する",
        "codex": "Codexには会話内modが無く、圧縮を予約できない。ユーザーへ`/compact`の実行を依頼する",
    },
    "send_to_user": {
        "claude": "本文は表示されていない。同じ本文を最終応答に書く",
        "codex": "Codexには会話内modが無く、本文を表示できない。同じ本文を最終応答に書く",
    },
}


async def _ui_request(operation: str, inputs: dict[str, Any], *, original_message: str | None = None) -> dict[str, Any]:
    caller = runtime_environment.current()
    if _UI_DELEGATED if caller is None else delegated_session.is_delegated(caller.environment):
        raise ValueError("メイン専用ツール。結果本文は委譲元へ最終応答で返せ。")
    manager = _manager()
    identifier = manager.launcher_session_id()
    if identifier is None:
        raise ValueError("呼出元会話を解決できない。Claude CodeでMCPへ再接続する。")
    try:
        return await function_hook_requests.request(identifier, operation, inputs)
    except function_hook_requests.HookRequestRejected as error:
        if operation == "send_to_user" and error.resend:
            next_action = await run_file_operation(
                resend_guidance,
                identifier,
                original_message if original_message is not None else inputs.get("message"),
                tool_name=CLAUDE_TOOL_NAME,
                tool_use_id=inputs.get("tool_use_id"),
                kind=inputs.get("kind"),
                check=send_misdetection.rejection_check(str(error)),
            )
        elif operation == "send_to_user":
            next_action = _UI_UNAVAILABLE_NEXT_ACTIONS[operation]["claude"]
        elif operation == "apply_runtime_changes":
            next_action = "再予約も手動反映もせずに現在のターンを終え、先行の予約の結果の通知を待つ"
        else:
            raise
        raise ActionableError(str(error), next_action=next_action) from error
    except TimeoutError as error:
        if caller is None:
            is_codex = manager.launcher_is_codex(identifier)
        else:
            is_codex = identifier == caller.environment.get("CODEX_THREAD_ID") and identifier != caller.environment.get(
                "CLAUDE_CODE_SESSION_ID"
            )
        host = "codex" if is_codex else "claude"
        raise ActionableError(str(error), next_action=_UI_UNAVAILABLE_NEXT_ACTIONS[operation][host]) from error


@contextlib.asynccontextmanager
async def _manager_lifespan(
    manager: AgentsServerManager, *, ready_for_requests: bool = False, shared_monitor: bool = False
) -> AsyncGenerator[None]:
    _LOG.info("manager activateを開始します")
    try:
        if shared_monitor:
            await manager.activate_async(shared_monitor=True)
        else:
            await manager.activate_async()
        await manager.prepare_delegation_recovery()
        if ready_for_requests:
            await manager.initialize_delegation_recovery()
            identifier = manager.launcher_session_id()
            root, _ = manager.status_owner()
            assert identifier is not None and root is not None
            await run_file_operation(shared_roots.write_root_alias, identifier, root)
    except BaseException:
        _LOG.exception("manager activateに失敗しました: stage=manager_activate")
        await manager.close()
        await run_file_operation(logging_config.flush_logging)
        raise
    _LOG.info("manager activateが完了しました")
    root_session_id, owner_status_file = manager.status_owner()
    logging_config.record_instance_event("bound", root_session_id=root_session_id, owner_status_file=owner_status_file)
    recovery = asyncio.create_task(manager.monitor_delegation_recovery())
    try:
        yield
    finally:
        _LOG.info("manager closeを開始します")
        try:
            try:
                recovery.cancel()
                await lifetime.wait_for_shutdown((recovery,))
            finally:
                await manager.close()
        except BaseException:
            _LOG.exception("manager closeに失敗しました: stage=manager_close")
            await run_file_operation(logging_config.flush_logging)
            raise
        _LOG.info("manager closeが完了しました")
        await run_file_operation(logging_config.flush_logging)


class _RequestManagers:
    """同じMCP接続から受けたCodexの会話を、所有者と終了処理ごとに分離する。"""

    def __init__(self, stack: contextlib.AsyncExitStack) -> None:
        self._stack = stack
        self._managers: dict[str, AgentsServerManager] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get(self, identifier: str) -> AgentsServerManager:
        async with self._locks.setdefault(identifier, asyncio.Lock()):
            if identifier not in self._managers:
                # Codexの通常MCP起動には会話IDの環境値が無い。要求のthreadIdを元に既存のrootを確定する。
                sessions: dict[str, state.SessionState] = {}
                writer = status_file.StatusFileWriter(sessions, shared_roots.StatusFileIdentity(identifier, "root.json", None))
                manager = AgentsServerManager(writer, launcher_environment={"CODEX_THREAD_ID": identifier})
                await self._stack.enter_async_context(_manager_lifespan(manager, ready_for_requests=True))
                self._managers[identifier] = manager
            return self._managers[identifier]


_REQUEST_MANAGERS: contextvars.ContextVar[_RequestManagers | None] = contextvars.ContextVar(
    "agents_server_request_managers", default=None
)
_TOOL_USE_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar("agents_server_tool_use_id", default=None)
"""Claude CodeがMCP要求の`_meta`へ渡す呼出しのtool_use_id。送達表示を呼出し単位で区別するために使う。"""


@contextlib.asynccontextmanager
async def _mcp_lifespan(_server: MCPServer[None]) -> AsyncGenerator[None]:
    if _SERVICE_MANAGERS is not None:
        yield
        return
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(_manager_lifespan(_MANAGER))
        token = _REQUEST_MANAGERS.set(_RequestManagers(stack))
        try:
            yield
        finally:
            _REQUEST_MANAGERS.reset(token)


@contextlib.asynccontextmanager
async def _request_scope(params: CallToolRequestParams) -> AsyncGenerator[None]:
    tool_use_id = (params.meta or {}).get("claudecode/toolUseId")
    token = _TOOL_USE_ID.set(tool_use_id if isinstance(tool_use_id, str) and tool_use_id else None)
    try:
        async with _manager_scope(params):
            yield
    finally:
        _TOOL_USE_ID.reset(token)


@contextlib.asynccontextmanager
async def _manager_scope(params: CallToolRequestParams) -> AsyncGenerator[None]:
    if _SELECTED_MANAGER.get() is not None:
        yield
        return
    if _SERVICE_MANAGERS is not None:
        async with _SERVICE_MANAGERS.scope(params) as manager:
            token = _SELECTED_MANAGER.set(manager)
            try:
                yield
            finally:
                _SELECTED_MANAGER.reset(token)
        return
    metadata = params.meta
    identifier = metadata.get("threadId") if metadata else None
    if identifier is None:
        yield
        return
    if not isinstance(identifier, str) or not shared_roots.valid_session_id(identifier):
        raise ActionableError("MCP要求のthreadIdが不正", next_action="CodexのバージョンとMCP要求の会話IDを確認して再接続する")
    if identifier == _MANAGER.launcher_session_id():
        yield
        return
    pool = _REQUEST_MANAGERS.get()
    if pool is None:
        raise ActionableError("MCP接続が未初期化", next_action="CodexからMCPサーバーへ再接続する")
    manager = await pool.get(identifier)
    token = _SELECTED_MANAGER.set(manager)
    try:
        yield
    finally:
        _SELECTED_MANAGER.reset(token)


mcp = AgentsServerMCP(
    "agents_server",
    instructions=schema_text(
        "Codex、Claude、AntigravityまたはOpenCodeの委譲先sessionを非同期に起動・操作する。承認操作は公開しない。\n"
        "担当交代は、終了した前任のIDを`start(handoff_from=前任ID)`へ渡す。前任の作業場・依頼・進捗から後任を起動する。\n"
        "新規起動は`start`の`mode`で`<役割名>.subagent.md`の定型作業（task）、自由本文の委譲（delegate）、"
        "読み取り専用の調査（explore）、確定済みの書込（write）、コマンド実行（shell）を選ぶ。"
        "入力とmodeごとの条件は`start`と各引数の説明が定める。"
        "Codexでは新規起動を`start_submit`で受け付け、同じ要求IDを`start_status`へ渡して起動結果を受け取る。\n"
        "終了と結果本文は引数なしの単独コマンド`atk agents wait`で受け取る。"
        "`wait`はsession_idの位置引数を取らず、登録済みsessionの終了を待ち、応答の時点で終了したsessionの結果を返す。"
        "残りのsessionは同じコマンドを再発行して待つ。"
        "`list`は最小状態、`show`は個別の診断情報を返し、どちらも結果本文は返さない。"
        "継続は`send_message`、実行中turnの中断は`kill`、終了済みsessionの明示的な破棄は`stop`で行う。\n"
        "`start`が返した`session_id`と、`send_message`で新しい指示を配送したsessionは、"
        "実行ホストで`atk agents wait`を発行して観測するか、結果が不要なら`kill`で破棄する。"
        "観測しないままターンを終えると、その結果を受け取る主体が残らない。",
        kind=KIND_MCP_INSTRUCTIONS,
    ),
    request_scope=_request_scope,
)


@mcp.tool(
    name="start",
    title="委譲sessionの開始",
    description=START_DESCRIPTION,
    annotations=ToolAnnotations(destructive_hint=False),
    structured_output=True,
)
async def start(  # noqa: PLR0913 -- 公開入力をmodeごとの平坦な引数として受け取る
    cwd: Annotated[str | None, Field(description=CWD_DESCRIPTION)] = None,
    mode: Annotated[StartMode | None, Field(description=MODE_DESCRIPTION)] = None,
    subagent_md_path: Annotated[str | None, Field(description=SUBAGENT_MD_PATH_DESCRIPTION)] = None,
    extra_params: Annotated[dict[str, str] | None, Field(description=EXTRA_PARAMS_DESCRIPTION)] = None,
    prompt: Annotated[str | None, Field(description=PROMPT_DESCRIPTION)] = None,
    command: Annotated[str | None, Field(description=COMMAND_DESCRIPTION)] = None,
    summary_policy: Annotated[str | None, Field(description=SUMMARY_POLICY_DESCRIPTION)] = None,
    label: Annotated[str | None, Field(description=LABEL_DESCRIPTION)] = None,
    model_type: Annotated[str | None, Field(description=MODEL_TYPE_DESCRIPTION)] = None,
    handoff_from: Annotated[str | None, Field(description=HANDOFF_FROM_DESCRIPTION)] = None,
    whole_contract_path: Annotated[str | None, Field(description=WHOLE_CONTRACT_PATH_DESCRIPTION)] = None,
    *,
    model_override: Annotated[
        Literal["user_instruction", "observation", "fallback_failure"] | None,
        Field(description=parameter_description("候補外の起動は本人指定か、全候補の週間上限を確認した場合に限る。")),
    ] = None,
    model_override_evidence: Annotated[
        str | None,
        Field(
            description=parameter_description(
                "本人指定の所在はsession:<会話ID>:<行番号>、wi:<WI名>、answer:<UWI名>。"
                "週間上限による代替はphase:<起動した工程名>を渡す。上限はサーバーが確認する。"
            )
        ),
    ] = None,
    start_observation: Annotated[str | None, Field(description="起動応答を失った場合の回復用。PreToolUseが設定する。")] = None,
    startup_profile: Annotated[
        startup_features.StartupProfile | None,
        Field(description="起動時の追加機能を選ぶ。fullは元の設定を保つ。省略時は役割に応じてlightweightかdefault。"),
    ] = None,
) -> dict[str, Any]:
    """`mode`ごとの入力を確かめ、同じ起動処理へ渡して委譲先turnを開始する。公開説明は`START_DESCRIPTION`が持つ。"""
    model_type = model_type or None
    if handoff_from is not None:
        if startup_profile is not None:
            raise ValueError("引き継ぎでは元のstartup_profileを使うため指定できない")
        launch_requests.validate_handoff_inputs(
            handoff_from,
            cwd=cwd,
            mode=mode,
            subagent_md_path=subagent_md_path,
            extra_params=extra_params,
            prompt=prompt,
            command=command,
            summary_policy=summary_policy,
            label=label,
            model_type=model_type,
            whole_contract_path=whole_contract_path,
        )
        override_args = {"model_override": model_override, "model_override_evidence": model_override_evidence}
        response = await _manager().start_handoff(
            handoff_from, model_type=model_type, **{key: value for key, value in override_args.items() if value is not None}
        )
        public = public_start_response(response)
        public["cwd"] = response["cwd"]
        public["model_type"] = response["model_type"]
        return public
    mode = mode or agents_server_tools.default_start_mode(
        subagent_md_path=subagent_md_path, prompt=prompt, whole_contract_path=whole_contract_path
    )
    launch_requests.validate_start_label(label)
    if cwd is None:
        launch_requests.require_start_cwd()
    assert cwd is not None
    inputs = {
        "subagent_md_path": subagent_md_path,
        "extra_params": extra_params,
        "prompt": prompt,
        "command": command,
        "summary_policy": summary_policy,
        "whole_contract_path": whole_contract_path,
    }
    validate_start_inputs(mode, model_type=model_type, **inputs)
    launch = {**inputs, "cwd": cwd, "mode": mode, "label": label, "startup_profile": startup_profile}
    effective_type = model_type or agents_server_tools.START_MODE_MODEL_TYPES.get(mode)
    warnings = (
        []
        if mode == "task"
        else await check_model_override(
            _manager(),
            effective_type,
            reason=model_override,
            evidence=model_override_evidence,
            launch=launch,
            launch_kind=mode,
            fallback_phase=agents_server_tools.START_MODE_MODEL_TYPES.get(mode),
        )
    )
    with (
        startup_features.selection(startup_profile),
        state.MODEL_OVERRIDE_RECORD.set(warnings[0]["message"] if warnings else None),
        session_launchers.START_OBSERVATION.set(session_launchers.valid_start_observation(start_observation)),
    ):
        if mode == "task":
            assert subagent_md_path is not None
            params = extra_params or {}
            launcher = await run_file_operation(_manager().launcher_session_id)
            task_model_type, task_prompt, launch_kind, handoff_path = await run_file_operation(
                task_document_request,
                subagent_md_path,
                params,
                whole_contract_path=whole_contract_path,
                launcher_session_id=launcher,
            )
            resolved_type = model_type or task_model_type
            document = launch_requests.resolve_task_document_path(subagent_md_path).resolve()
            warnings = await check_model_override(
                _manager(),
                resolved_type,
                default_type=task_model_type,
                reason=model_override,
                evidence=model_override_evidence,
                launch={**launch, "subagent_md_path": str(document)},
                launch_kind=launch_kind,
            )
            context = await run_file_operation(_manager().launcher_record_context)
            task_prompt = launch_requests.with_launcher_record(task_prompt, context)
            state.MODEL_OVERRIDE_RECORD.set(warnings[0]["message"] if warnings else None)
            task_prompt = await subagent_contract.prepare_launch(
                task_prompt, subagent_contract.task_request(subagent_md_path, params), warnings
            )
            response = await _manager().start(
                resolved_type,
                task_prompt,
                cwd,
                launch_kind=launch_kind,
                label=label if label is not None else task_document_label(subagent_md_path, params),
                startup_document=document,
                explicit_role_model=model_type is not None,
                startup_inputs={**params, **({"引き継ぎ記録先": f"{handoff_path}（新規）"} if handoff_path else {})},
            )
            if warnings:
                response.setdefault("warnings", []).extend(warnings)
            if handoff_path is not None:
                public = public_start_response(response)
                public["handoff_record_path"] = str(handoff_path)
                return public
        elif mode == "delegate":
            assert prompt is not None and model_type is not None
            launcher = await run_file_operation(_manager().launcher_session_id)
            delegate_prompt, handoff_path = await run_file_operation(
                launch_requests.delegate_request,
                prompt,
                whole_contract_path=whole_contract_path,
                launcher_session_id=launcher,
            )
            delegate_prompt = await subagent_contract.prepare_launch(delegate_prompt, prompt, warnings)
            response = await _manager().start(model_type, delegate_prompt, cwd, label=label)
            if warnings:
                response.setdefault("warnings", []).extend(warnings)
            public = public_start_response(response)
            public["handoff_record_path"] = str(handoff_path)
            return public
        elif mode == "explore":
            assert prompt is not None
            delivered = await subagent_contract.prepare_launch(prompt, prompt, warnings)
            response = await _manager().start_explore(delivered, cwd, label=label, model_type=model_type)
        elif mode == "write":
            assert prompt is not None
            delivered = await subagent_contract.prepare_launch(prompt, prompt, warnings)
            response = await _manager().start_write(delivered, cwd, label=label, model_type=model_type)
        else:
            assert command is not None and summary_policy is not None
            response = await _manager().start_shell(command, cwd, summary_policy, label=label, model_type=model_type)
    if mode != "task" and warnings:
        response.setdefault("warnings", []).extend(warnings)
    return public_start_response(response)


register_start_request_tools(mcp)


@mcp.tool(
    name="send_message",
    title="委譲sessionへの指示の追送",
    description=SEND_MESSAGE_DESCRIPTION,
    annotations=ToolAnnotations(destructive_hint=False),
    structured_output=True,
)
async def send_message(
    session_id: Annotated[str, Field(description=SESSION_ID_DESCRIPTION)],
    prompt: Annotated[str | None, Field(description=SEND_MESSAGE_PROMPT_DESCRIPTION)] = None,
    timeout: Annotated[float, Field(description=SEND_MESSAGE_TIMEOUT_DESCRIPTION)] = DEFAULT_SEND_MESSAGE_TIMEOUT,
    instruction: Annotated[str | None, Field(description=SEND_MESSAGE_INSTRUCTION_DESCRIPTION)] = None,
    extra_params: Annotated[dict[str, str] | None, Field(description=SEND_MESSAGE_EXTRA_PARAMS_DESCRIPTION)] = None,
    message: Annotated[str | None, Field(description=SEND_MESSAGE_MESSAGE_DESCRIPTION)] = None,
    contract_changes: Annotated[dict[str, str] | None, Field(description=SEND_MESSAGE_CONTRACT_CHANGES_DESCRIPTION)] = None,
    supplement: Annotated[
        str | None, Field(description=parameter_description("定型指示にだけ添える説明。名前付き入力と別。"))
    ] = None,
) -> dict[str, Any]:
    if message is not None:
        if prompt is not None:
            raise ActionableError(
                "promptとmessageは同じ本文の別名であり、同時には指定できません。配送していません。",
                next_action="本文をpromptだけに入れて同じsession_idのsend_messageを再実行する",
            )
        prompt = message
    if instruction is None and extra_params is None and contract_changes is None and supplement is None:
        response = await _manager().send_message(session_id, prompt, timeout)
    else:
        response = await _manager().send_message(
            session_id,
            prompt,
            timeout,
            instruction=instruction,
            extra_params=extra_params,
            supplement=supplement,
            **({"contract_changes": contract_changes} if contract_changes is not None else {}),
        )
    recipient = _manager().launcher_session_id() if response.get("previous_result") else None
    return public_send_message_response(response, recipient=recipient)


@mcp.tool(
    name="collect_handoff",
    title="引き継いだ子sessionの通知・結果の回収",
    description=(
        "後任が子の作業を起動し直さずに続けられるよう、同じ管理サービスで正式に引き継いだ直属の子だけから通知または終了結果を1件回収する。"
        "未回収の通知・結果がなければ待機し、上限に達するとrunningを返す。runningなら回収を再発行し、対象なしのexpiredで終える。"
        "自分で起動した子の回収には従来どおり`atk agents wait`を使う。"
    ),
    structured_output=True,
)
async def collect_handoff(
    timeout: Annotated[
        float,
        Field(
            ge=0,
            le=30,
            description="呼出し開始から次の照会を待つ期限（秒）。0は1回照会する。排他を伴う読取・回収処理は期限で中断しない。",
        ),
    ] = 30,
) -> dict[str, Any]:
    if _SERVICE_MANAGERS is None:
        return {"status": "expired"}
    deadline = asyncio.get_running_loop().time() + timeout
    return await _SERVICE_MANAGERS.poll_handoff_children(_manager(), deadline)


@mcp.tool(
    name="kill",
    title="実行中turnの中断",
    annotations=ToolAnnotations(destructive_hint=True),
    structured_output=True,
)
async def kill(
    session_id: Annotated[str, Field(description=SESSION_ID_DESCRIPTION)],
    timeout: Annotated[
        float,
        Field(
            description=parameter_description(
                "中断要求後に終了を待つ上限秒数。省略時は270秒。0を指定すると、中断要求を配送した直後の状態を返す。"
            )
        ),
    ] = DEFAULT_KILL_TIMEOUT,
    stop: Annotated[
        bool,
        Field(description=parameter_description("中断を確認してsessionを破棄する。保持した本文はatk agents waitで回収する。")),
    ] = False,
    force: Annotated[bool, Field(description=parameter_description("委譲先CLIと子孫を即時停止し、終了を確認する。"))] = False,
) -> dict[str, Any]:
    """実行中turnへ中断を要求し、指定時間まで終了を待つ。

    利用上限の解除待ちのsessionは、中断しなければ解除後に同じsessionで自動的に続行する。
    `timeout`の省略時は270秒を待機上限とし、`timeout=0`を指定すると、中断要求を配送した直後の状態を返す。
    timeoutに達した場合もsessionとbackend processは破棄しないため、`atk agents wait`で状態を確認してから次の操作を選ぶ。
    終了時の結果の保持期限を過ぎたsessionでは中断する実行中turnが無いため、`status`へ`expired`、`kill_requested`へ`false`を設定した応答を返す。
    `show`の`result_held`が真なら保留を確定し、以後の`send_message`を受け付ける。
    `stop=True`で未回収の本文を読み手へ残した場合、終了状態と中断情報だけを返す。本文は`atk agents wait`で回収する。
    `show`の`ownership`が`owner_lost`のsessionでは、登録簿のpidと起動時刻が一致する委譲先CLIだけを停止し、
    停止を確かめてから`interrupted`を返す。所有していたagents_serverのプロセスは止めない。以後の`send_message`は同じ会話を再開する。
    """
    result = (
        await _manager().kill(session_id, timeout, stop, force=True)
        if force
        else await _manager().kill(session_id, timeout, stop)
    )
    if result_projection.is_finalized_wait_statement(result) or (
        not stop and result_projection.has_unobserved_children(result)
    ):
        return result_projection.with_result_next_action(result, result.get("label"))
    return result


@mcp.tool(
    name="stop",
    title="終了済みsessionの破棄",
    annotations=ToolAnnotations(destructive_hint=True),
    structured_output=True,
)
async def stop_session(session_id: Annotated[str, Field(description=SESSION_ID_DESCRIPTION)]) -> dict[str, Any]:
    """再開する予定の無い終了済みsessionを明示的に破棄する。

    statusLineの表示対象と`list`の応答から除き、backendがsession専用に保持する資源を解放する。
    実行中turnを持つsessionは破棄しない。中断が必要な場合は先に`kill`を発行する。
    破棄後も同じ`session_id`への`send_message`で会話を暗黙再開できる。
    成功時は空のオブジェクトを返し、失敗は例外で示す。
    """
    return await _manager().stop(session_id)


@mcp.tool(
    name="list",
    title="委譲sessionの一覧",
    # 内部で保持期限に達したsessionを失効させるが、保持期限のタイマーが同じ時刻に行う失効を先に反映するだけで、
    # 呼び出しの有無や回数によって観測できる状態は変わらない。Claude Codeは読み取り専用のツールを、
    # 実行済みの可能性がある接続断の後も再試行する。
    annotations=ToolAnnotations(read_only_hint=True),
    structured_output=True,
)
async def list_sessions(
    include_terminated: Annotated[
        bool,
        Field(
            description=parameter_description(
                "真のとき、未回収結果を持たない終了済みと`expired`のsessionも返す。除いた件数があるときだけ`omitted`へ返す。"
            )
        ),
    ] = False,
) -> dict[str, Any]:
    """保持中のsessionの状態を開始順に返す。

    所有する`root_session_id`を常に返す。
    各sessionの`session_id`・`status`と現在の`engine`・`model`・`effort`を返す。
    稼働中のsessionへ最終活動時刻からの経過秒数`seconds_since_activity`を加える。
    ClaudeとCodexのAPI再試行中は`api_error`に種別、HTTPステータスと経過秒を返す。
    Claudeの`api_retry`が示す次の再試行予定時刻は`retry_at`へ返す。
    Claude Codeの利用上限（Weekly limitと5時間）の解除待ちでは`api_error.type`が`usage_limit`となり、
    種類の`limit_type`と解除予定時刻の`resets_at`も返す。
    解除待ちのsessionは解除後に同じsessionで作業を続ける。
    起動条件は`show`で取得する。
    結果本文は返さないため、終了の観測と結果の受領には`atk agents wait`を使う。
    表示範囲を指定しない場合は未回収結果を持たない終了済みまたは`expired`のsessionを除き、除いた件数を`omitted`へ返す。
    全件が必要な場合は`include_terminated`へ真を渡す。除いた件数が0なら`omitted`は省く。
    保持していた`session_id`を失った場合の回復と、並行する委譲先の残作業の把握へ用いる。
    照会したサーバーの起動単位を`queried_server_instance`へ、各sessionを所有するサーバーの起動単位を`owner_server_instance`へ返す。
    共有管理サービスでは退出しておらずプロセスが生存している世代を`server_generations`へ返し、受付中の世代（`current`）と照会した世代（`queried`）を示す。
    同じ親会話のうち別の世代がまだ所有するsessionも一覧へ含め、応答しなかった世代は`unreachable_generations`へ次の操作（`next_action`）とともに返す。
    """
    manager = _manager()
    response = await manager.list_sessions(include_terminated=include_terminated)
    response["queried_server_instance"] = session_registry.owner_server_instance()
    if _SERVICE_MANAGERS is not None:
        foreign = await _SERVICE_MANAGERS.other_generation_sessions(manager, include_terminated=include_terminated)
        listed = {item["session_id"] for item in response["sessions"]}
        response["sessions"].extend(item for item in foreign["sessions"] if item["session_id"] not in listed)
        if foreign["unreachable"]:
            response["unreachable_generations"] = foreign["unreachable"]
        await _SERVICE_MANAGERS.annotate_foreign_owners(response["sessions"])
    if _SERVICE_MANAGERS is not None and (generations := await _SERVICE_MANAGERS.generations()):
        response["server_generations"] = generations
    return response


def relay_result(
    name: str, result: CallToolResult | InputRequiredResult, owner: dict, queried: dict
) -> CallToolResult | InputRequiredResult:
    """別世代のshow成功応答へ、実行所有者と照会の受付先を同じ形式で示す。"""
    if name != "show" or not isinstance(result, CallToolResult) or result.is_error or result.structured_content is None:
        return result
    detail = {
        **result.structured_content,
        "owner_server_instance": owner["server_instance"],
        "queried_server_instance": queried["server_instance"],
    }
    return result.model_copy(
        update={
            "structured_content": detail,
            "content": [TextContent(type="text", text=json.dumps(detail, ensure_ascii=False, indent=2))],
        }
    )


@mcp.tool(
    name="show",
    title="委譲sessionの詳細",
    # `list`と同じく、期限に達したsessionの失効を先に反映するだけである。
    annotations=ToolAnnotations(read_only_hint=True),
    structured_output=True,
)
async def show_session(
    session_id: Annotated[str, Field(description=SESSION_ID_DESCRIPTION)],
    verbose: Annotated[
        bool,
        Field(
            description=parameter_description(
                "真のとき、engine、model、effort、開始・更新時刻、turn番号および解決可能なroot sessionも返す。"
            )
        ),
    ] = False,
) -> dict[str, Any]:
    """1件のsessionについて、文脈復旧またはトラブルシューティング用の詳細を返す。

    `verbose`を指定しない場合は識別名、起動prompt、cwd、種別、model_type、status、結果の有無および進行中の停滞診断を返す。
    `model_type`は工程別設定の種別名、または起動ツールの`model_type`へ渡した候補列である。
    停滞診断の`seconds_since_activity`はツール呼び出しを含む最後の活動からの経過秒数であり、停滞の可能性はこの値で判定する。
    ClaudeとCodexのAPI再試行中は`api_error`に種別、HTTPステータスと経過秒を返す。
    Claudeの`api_retry`が示す次の再試行予定時刻は`retry_at`へ返す。
    Claude Codeの利用上限（Weekly limitと5時間）の解除待ちでは`api_error.type`が`usage_limit`となり、
    種類の`limit_type`と解除予定時刻の`resets_at`も返す。
    解除待ちのsessionは解除後に同じsessionで作業を続ける。
    `status`が`running`で未完了のツール呼び出しがある場合は、`active_tool_uses`へ各呼び出しの種別、開始時刻および入力の要約を返す。
    前回の照会と同じ呼び出しが同じ開始時刻で続いている場合も、長時間のコマンドの実行中として扱う。
    `status`が`running`で、このsessionが`start`で起動し終了をまだ観測していない子sessionがある場合は、
    安定した順序の`live_child_sessions`（`session_id`と`cwd`の対）を返す。
    この一覧は子の終了を観測するまで残るため、子が稼働中である根拠にしない。
    子の状態は、子の`session_id`を渡した`show`の`status`と`seconds_since_activity`で判定する。
    `cwd`を解決できない識別子は`live_child_session_ids_without_cwd`へ分けて返し、その識別子へは追送と打ち切りを発行できない。
    `result_held`が真のsessionは、委譲先のモデルのturnが終わり、
    バックグラウンドタスクまたは子sessionの終了か利用上限の解除を待って結果を保留している。
    活動が止まるため`seconds_since_activity`が増えても停滞を意味しない。追跡中のバックグラウンドタスクは`live_background_tasks`
    （`task_id`・`task_type`・`description`・`seconds_since_start`）で返す。
    バックグラウンドタスクの後の結果が不要なら`kill`で保留中の結果を受け取れる。
    完了通知が届かない保留は、背景実行のBashの上限（Claude Codeで環境変数を設定しない場合は2時間）に余裕を加えた期限で打ち切る。
    子session・バックグラウンドタスクの完了待ちの保留は追送では確定しない。
    待機表明の保留を確定した結果は`error`の`heldResultFinalized`が真で、再開したturnの結果ではない。
    残ったバックグラウンドタスクは`unfinishedBackgroundTasks`、子sessionは
    `unobservedSessions`に識別子を持つ。`unobservedSessions`だけでは保留の確定と区別できない。
    終了したsessionが空でない`error`を保持する場合は、`error`を返す。失敗の原因と次の操作の判断に使える。
    共有の登録簿だけから復元したsessionは`error`を保持しないため返さず、原因は`atk agents wait`の終了行で受け取る。
    ただし所有するagents_serverが終了を公開せずに終了し、turnを実行するプロセスも存在しないsessionは、
    `status`を`interrupted`とし、`error`の`interruptionReason`が`owner_processes_exited`を示す。
    所有するagents_serverの停止で中断したturnは`interruptionReason`が`owner_server_stopped`を示す。
    所有するagents_serverが状態を公開しなくなった後も委譲先CLIが生存するsessionは`status`を`running`とし、
    `ownership`へ`owner_lost`、`recorded_processes`、`owner_root_session_id`、`stranded_notice_count`と
    終了を待つか`kill`の後に`send_message`する`next_action`を返す。旧ルートに残った通知は`notices`で返す。
    中断の`error`は`diagnostics`へ、そのturnを所有したサーバー起動単位の終了診断への参照を持つ。
    `diagnostics.status`は`collected`（終了の記録あり）、`incomplete`（記録はあるが終了を示す記録が無く原因を判断できない）、
    `not_collected`（終了診断の導入前の記録）、`missing`、`unreadable`のいずれかで、`next_action`が読み取り操作を示す。
    過去に中断したturnがあるsessionは、再開・解放の後も`interrupted_turns`へturn番号・理由・`diagnostics`の組を返す。
    `verbose=True`はengine、model、effort、開始・更新時刻、turn番号および解決可能なroot sessionも加える。
    `queried_server_instance`は照会を受け付けたサーバーの起動単位、`owner_server_instance`は所有サーバーの起動単位を示す。
    終了済みなら登録簿に残る最後の所有者を示し、識別できない値はnullとする。生存確認には`list`の世代一覧も使う。
    終了時の結果本文は返さないため、受領には`atk agents wait`を使う。
    """
    await _manager().take_over_orphaned_session(session_id)
    return await _manager().show_session(session_id, verbose=verbose)


@mcp.tool(
    name="send_to_user_preflight",
    title="完了報告の事前確認",
    description="メイン専用。長い完了報告を書く前に引数なしで呼び、未読・未回収を確認する。送信は行わない。",
    annotations=ToolAnnotations(read_only_hint=True),
)
async def send_to_user_preflight(
    checked: Annotated[bool, Field(description="PreToolUse専用。呼出元は指定しない。")] = False,
) -> dict[str, Any]:
    caller = runtime_environment.current()
    if (_UI_DELEGATED if caller is None else delegated_session.is_delegated(caller.environment)) or not checked:
        raise ValueError("完了報告の事前確認を証明できない。メイン会話でPreToolUseを有効にする。")
    return {"ready": True}


@mcp.tool(name="send_to_user", title="ユーザー画面への本文表示", annotations=ToolAnnotations(destructive_hint=False))
async def send_to_user(
    message: Annotated[str | None, Field(description="表示する日本語のMarkdown本文。body_refとは排他的。")] = None,
    kind: Annotated[str | None, Field(description="最終の完了報告では completion。途中の報告では省略する")] = None,
    misdetection: Annotated[
        list[dict[str, str]] | None,
        Field(description="誤検出のときだけcheckとreasonを指定する。表示済みの警告にはさらにdelivery_idを指定する。"),
    ] = None,
    body_ref: Annotated[str | None, Field(description="拒否通知に示されたこの会話の参照。messageとは排他的。")] = None,
) -> dict[str, Any]:
    """メイン専用。会話内modが表示を確認した場合だけ成功を返す。表示後の本文は再掲しない。"""
    caller = runtime_environment.current()
    if _UI_DELEGATED if caller is None else delegated_session.is_delegated(caller.environment):
        raise ValueError("メイン専用ツール。結果本文は委譲元へ最終応答で返せ。")
    if (message is None) == (body_ref is None):
        raise ValueError("messageとbody_refの一方だけを指定する。本文は表示していない。")
    if message is None:
        raise ValueError("保存本文の事前検査を確認できない。送達のPreToolUseを有効にする。本文は表示していない。")
    tool_use_id = _TOOL_USE_ID.get()
    claims, error = send_misdetection.parse(misdetection)
    session_id = _manager().launcher_session_id()
    if error or (claims and session_id and (error := send_misdetection.validate_displayed(session_id, claims))):
        raise ValueError(error)
    retry = send_misdetection.retry_checks(claims)
    if (
        "response-language" not in retry
        and response_language_check.check_text(message)[0] is response_language_check.CheckOutcome.WARN
    ):
        action = await run_file_operation(
            resend_guidance,
            _manager().launcher_session_id(),
            message,
            tool_name=CLAUDE_TOOL_NAME,
            tool_use_id=tool_use_id,
            kind=kind,
            check="response-language",
        )
        raise ActionableError(
            "本文を日本語で書き直すまで画面へ表示していない。" + send_misdetection.retry_hint("response-language"),
            next_action=action,
        )
    try:
        guidance = ""
        if runtime_inserted.reported_improvement_lines(message):
            root = pathlib.Path(__file__).resolve().parents[2]
            cwd = caller.cwd if caller is not None else pathlib.Path.cwd()
            checked = await run_file_operation(
                subprocess.run,
                [sys.executable, str(root / "scripts/launch.py"), "agent_toolkit/hook.py", "improvement_status_advisor"],
                input=json.dumps(
                    {"session_id": _manager().launcher_session_id(), "last_assistant_message": message, "cwd": str(cwd)}
                ),
                capture_output=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )
            if checked.returncode != 0:
                raise ValueError("報告の案内を取得するhookが失敗した")
            guidance = json.loads(checked.stdout)["hookSpecificOutput"]["additionalContext"]
    except Exception:  # noqa: BLE001 -- 補助案内の失敗で本文の送達を止めない
        _LOG.exception("報告の取得案内を作成できない")
        guidance = (
            "報告の案内を取得できなかった。報告した改善点は原因と影響を確かめてその場で是正するか、是正しない理由と担当を報告へ書く。"
            "報告した逸脱は`agent-basics:bugfix`を起動して診断と是正を行う。"
        )

    visible = normalize_completion_message(message) if kind == COMPLETION_KIND else message
    inputs: dict[str, Any] = {"message": visible}
    if kind is not None:
        inputs["kind"] = kind
    if tool_use_id:
        inputs["tool_use_id"] = tool_use_id
    if retry:
        inputs["misdetection_checks"] = sorted(retry)
    request = functools.partial(_ui_request, original_message=message)
    result, sources = await send_retry.deliver(request, inputs, session_id, retry, message)
    if kind == COMPLETION_KIND:
        guidance += await run_file_operation(completion_exit.keep_delivered_report, session_id, result, visible)
    if (
        claims
        and session_id
        and not await run_file_operation(
            send_misdetection.record, session_id, claims, result.get("id") or tool_use_id, sources=sources
        )
    ):
        guidance += "\n本文は表示済みだが、誤検出の申告は記録できなかった。本文は再掲しない。"
    relayed = result.pop("warnings", None)
    warnings = [text for text in [*(relayed if isinstance(relayed, list) else []), guidance] if isinstance(text, str) and text]
    if warnings and (warning_session := _manager().launcher_session_id()):
        await run_file_operation(send_misdetection.remember_warnings, warning_session, warnings)
    if (
        warnings
        and tool_use_id
        and (session_id := _manager().launcher_session_id())
        and sent_warnings.stash(session_id, tool_use_id, warnings)
    ):
        # pyfltr: allow-comment -- 警告は送信結果の本文（データとして読まれる）に入れない。
        # pyfltr: allow-comment -- PostToolUseのhookが同じ呼出しの添付として届ける。預けられなければ結果に残す。
        pass
    elif warnings:
        reason = result.get("reason")
        unrelayed = [warning for warning in warnings if not isinstance(reason, str) or warning not in reason]
        if unrelayed:
            result["guidance"] = "\n".join(unrelayed)
    return result


@mcp.tool(name="permissions", title="操作権限の状態・要求・取消", annotations=ToolAnnotations(destructive_hint=True))
async def permissions(
    action: Annotated[
        Literal["list", "get", "prepare", "adopt", "revoke"],
        Field(description="一覧・詳細取得・要求準備・所有子からの引継ぎ・取消を選ぶ。承認は書き込まない"),
    ] = "list",
    request_id: Annotated[str | None, Field(description="list以外で対象とする要求ID")] = None,
    source_session: Annotated[
        str | None, Field(description="adoptで拒否を引き継ぐ、現在のManagerが所有する子のsession ID")
    ] = None,
    scope: Annotated[str | None, Field(description="prepareで表示する試行範囲。onceまたはcount:N")] = None,
) -> dict[str, Any]:
    """listで入力本文を除く一覧、getとrequest_idで1要求の全文を得る。prepare/adopt/revokeは要求の準備・子からの引継ぎ・取消。承認や回答は書き込まない。scopeはonceかcount:N。"""
    manager = _manager()
    identifier = manager.launcher_session_id()
    if identifier is None:
        raise ValueError("呼出元会話を解決できない")
    if action == "list":
        if any(value is not None for value in (request_id, source_session, scope)):
            raise ValueError("listはaction以外の入力を受け取らない")
        return await run_file_operation(operation_permissions.permission_status, identifier)
    if not request_id:
        raise ValueError("request_idが必要")
    if action != "prepare" and scope is not None:
        raise ValueError("scopeはprepareだけに指定する")
    if action != "adopt" and source_session is not None:
        raise ValueError("source_sessionはadoptだけに指定する")
    if action == "get":
        return await run_file_operation(operation_permissions.permission_status, identifier, request_id=request_id)
    if action == "prepare":
        request = await run_file_operation(
            operation_permissions.prepare_request,
            identifier,
            request_id,
            scope="once" if scope is None else scope,
        )
    elif action == "adopt":
        owned = await manager.list_sessions(include_terminated=True)
        if source_session is None or not any(child["session_id"] == source_session for child in owned["sessions"]):
            raise ValueError("source_sessionが現在のManagerの所有する子ではない")
        request = await run_file_operation(operation_permissions.adopt_request, identifier, source_session, request_id)
    elif action == "revoke":
        return await run_file_operation(operation_permissions.revoke_permission, identifier, request_id)
    else:
        raise ValueError("actionはlist、get、prepare、adopt、revokeだけを指定する")
    if request is None:
        raise ValueError("要求が存在しないか、指定した範囲で準備・引継ぎできない")
    display = request_display(request)
    status = await run_file_operation(operation_permissions.permission_status, identifier, request_id=request["request_id"])
    if status["legacy_answers"]:
        display += "\n既存UWIの回答原文と出所:\n" + json.dumps(status["legacy_answers"], ensure_ascii=False, indent=2)
    return {"request": request, "display": display}


@mcp.tool(name="compact_conversation", title="会話圧縮の予約", annotations=ToolAnnotations(destructive_hint=False))
async def compact_conversation(
    resume: Annotated[bool, Field(description="trueなら圧縮成功後に対話画面の次のターンを開始する")] = False,
) -> dict[str, Any]:
    """メイン専用。会話圧縮を予約する。resumeを指定すると対話画面で圧縮成功後に次のターンを開始する。受付は完了ではない。"""
    return await _ui_request("compact_conversation", {"resume": resume} if resume else {})


@mcp.tool(name="apply_runtime_changes", title="同一会話への変更反映予約", annotations=ToolAnnotations(destructive_hint=False))
async def apply_runtime_changes(
    targets: Annotated[list[str], Field(min_length=1, description="plugins、agents_server、pyfltrから重複せず指定")],
) -> dict[str, Any]:
    """メイン専用。ターン完了後のプラグイン再読込・MCP再接続を予約する。受付は反映完了ではない。agents_serverの再接続は子の実行中turnを中断し、既存の復旧で同じ会話を再開する。"""
    if len(set(targets)) != len(targets) or not set(targets) <= {"plugins", "agents_server", "pyfltr"}:
        raise ValueError("targetsはplugins、agents_server、pyfltrから重複せず指定する")
    return await _ui_request("apply_runtime_changes", {"targets": targets})


def _prepare_child_environment() -> None:
    """起動元の仮想環境と会話contextを、以降に起動する委譲先から取り除く。

    Claude backendが渡す`ClaudeAgentOptions.env`は継承環境へ重なる仕様であり、
    キーの削除を表現できない。Codex backendのApp Server子プロセスも本プロセスの環境を継承する。
    このため両方の処理を起動する本プロセスの環境を、起動時に1回だけ整える。
    """
    launch_requests.capture_handoff_session()
    child_environment.prepare(os.environ)
    _inherited_venv.strip_inherited_venv(os.environ)
    mcp_environment.strip_conversation_context(os.environ)

    os.environ.pop(logging_config.LAUNCH_RECORD_ENV, None)


def _configure_logging() -> pathlib.Path:
    """標準エラーと永続ファイルへagents_serverの診断ログを出力する。"""
    return logging_config.configure_logging()


def check_dependencies() -> int:
    """委譲先の環境を整え、Claude Agent SDKの依存を読み込んでoptionsを構築できることを確かめる。"""
    _prepare_child_environment()
    log_path = _configure_logging()
    _LOG.info("agents_serverを起動します: mode=check-dependencies log=%s", log_path)
    try:
        claude_backend.check_dependencies()
    except BaseException:
        _LOG.exception("agents_serverが異常終了しました: mode=check-dependencies")
        raise
    else:
        _LOG.info("agents_serverが正常終了しました: mode=check-dependencies")
    finally:
        logging_config.close_logging()
    return 0
