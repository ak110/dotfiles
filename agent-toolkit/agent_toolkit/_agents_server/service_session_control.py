from __future__ import annotations

# 分割前と同じサービス内の所有状態を、このmixinと実体の間で共有する。
# pylint: disable=protected-access
import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import pathlib
from typing import TYPE_CHECKING, Any

from mcp.types import CallToolRequestParams, CallToolResult, InputRequiredResult, TextContent
from pydantic import TypeAdapter

from agent_toolkit._agents_server import (
    api_credits,
    lane_recovery,
    launch_requests,
    manager_start,
    mcp_tools,
    plugin_root,
    service_owner_lookup,
    service_rpc,
    service_transport,
    service_turns,
)
from agent_toolkit._agents_server import delegation_ownership as ownership
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.responses import public_start_response
from agent_toolkit._agents_server.service_force import (
    ServiceForceControl,
    _force_launch_fence,
    _force_target,
    _launch_fence,
    _pending_launch,
    _record_launch_failure,
)
from agent_toolkit._agents_server.service_handoff import ServiceHandoff
from agent_toolkit._agents_server.service_session_move import ServiceSessionMove, _caller_payload, _restore_caller
from agent_toolkit._agents_server.service_start_requests import (
    StartRequests,
    handoff_completed_error,
    handoff_failure_diagnostics,
    note_start_result,
)
from agent_toolkit._agents_server.shared_layout import valid_session_id
from agent_toolkit._common import connection_limit, runtime_environment, session_launchers, session_registry
from agent_toolkit._common.next_action import ActionableError, recover_from_failure

if TYPE_CHECKING:
    from agent_toolkit._agents_server.manager import AgentsServerManager
    from agent_toolkit._agents_server.service_context import Conversation
    from agent_toolkit._agents_server.service_generations import GenerationRegistry
    from agent_toolkit._agents_server.service_projection import ProjectionHub
    from agent_toolkit._agents_server.session_state import SessionState

_RESULT = TypeAdapter(CallToolResult | InputRequiredResult)
_OWNER_PROBE_SECONDS = 10.0
_LOG = logging.getLogger("agent-toolkit.agents-server.service")


def _show_recorded_owner(
    state_root: pathlib.Path, transfer: ownership.Transfer, owner: dict, queried: dict
) -> CallToolResult | None:
    resolution = session_registry.resolve(transfer.session_id, state_root=state_root, include_recorded_at=True)
    info = resolution.resume_info or resolution.handoff_info
    if (
        info is None
        or resolution.state not in {session_registry.Resolution.RUNNING, session_registry.Resolution.TERMINAL}
        or resolution.owner_root_session_id != transfer.source_root
        or not resolution.server_instance
        or resolution.server_instance != owner.get("server_instance")
        or ownership.lookup(transfer.session_id, state_root) != transfer
    ):
        return None
    status = "running" if resolution.state is session_registry.Resolution.RUNNING else info.status
    public = {
        "session_id": transfer.session_id,
        "status": status,
        "status_source": "registry",
        "updated_at": resolution.recorded_at,
        "queried_server_instance": queried["server_instance"],
        "owner_server_instance": resolution.server_instance,
        "execution_ownership": "move_required",
        "next_action": (
            "旧世代の記録のみ。実行の所有が移ったことを示さないため、状態を再確認するまで追送や後任起動を繰り返さない"
        ),
    }
    return CallToolResult(
        structured_content=public,
        content=[TextContent(type="text", text=json.dumps(public, ensure_ascii=False))],
    )


def _with_caller_root(result: Any, caller: AgentsServerManager) -> Any:
    if not isinstance(result, CallToolResult) or result.is_error or result.structured_content is None:
        return result
    content = result.structured_content
    if "root_session_id" not in content:
        return result
    root, _writer = caller.status_owner()
    if content["root_session_id"] == root:
        return result
    public = dict(content)
    if root is None:
        public.pop("root_session_id")
    else:
        public["root_session_id"] = root
    return result.model_copy(
        update={
            "structured_content": public,
            "content": [TextContent(type="text", text=json.dumps(public, ensure_ascii=False))],
        }
    )


def _show_handoff(
    result: Any, origin: Conversation, identifier: str, attempt: dict[str, Any] | None, registered: str | None = None
) -> Any:
    if not isinstance(result, CallToolResult) or result.is_error or result.structured_content is None:
        return result
    public = dict(result.structured_content)
    if attempt is not None:
        public["handoff_request_id"] = StartRequests.handoff_id(identifier, attempt.get("attempt", 1))
        if attempt["state"] == "started":
            public["handoff_successor"] = attempt["result"]["session_id"]
        elif attempt.get("candidate") is not None:
            public["handoff_candidate"] = attempt["candidate"]
    if registered is not None:
        public["handoff_successor"] = registered
    if (successor := origin.handoff_successors.get(identifier)) is not None:
        public["handoff_successor"] = successor
    if attempt is None and "handoff_successor" not in public and "handoff_candidate" not in public:
        return result
    return result.model_copy(
        update={
            "structured_content": public,
            "content": [TextContent(type="text", text=json.dumps(public, ensure_ascii=False))],
        }
    )


class ServiceSessionControl(ServiceForceControl, ServiceSessionMove, ServiceHandoff):  # pylint: disable=abstract-method
    if TYPE_CHECKING:  # pylint: disable=unused-argument
        directory: pathlib.Path
        projections: ProjectionHub
        registry: GenerationRegistry
        start_requests: StartRequests
        _contexts: set[str]

        def registration_lost(self) -> bool: ...

    async def accept_context(self, packet: dict) -> None:
        current = self._current()
        if current["generation"] != self.generation:
            await service_rpc.request(current, "move_context", packet)
            return
        key = packet["source"] + ":" + packet["parent"]
        if key in self._contexts:
            return
        source = _restore_caller(packet["caller"])
        with runtime_environment.bind(source):
            async with self.managers.scope(
                CallToolRequestParams(name="list", arguments={}),
                identifier_override=packet["parent"],
            ) as manager:
                for attribute, field in (("expired_sessions", "expired"), ("stopped_sessions", "stopped")):
                    for identifier, value in self.projections._codec.decode(packet[field]).items():
                        getattr(manager, attribute).setdefault(identifier, value)
                await manager.save_control_state()
                api_credits.merge_caller_observations(source.credit_shortages)
                self._contexts.add(key)

    async def disconnect(self, identifier: str) -> None:
        self.managers.disconnect(identifier)
        current = self._current()
        if current["generation"] == self.generation:
            return
        try:
            await service_rpc.request(current, "disconnect", {"connection_id": identifier})
        except OSError as error:
            # pyfltr: allow-comment 終了済みの受付先の状態はプロセスと共に失われる。生存中なら実際の失敗として伝える。
            if service_transport.process_alive(current["process"]):
                raise
            _LOG.warning(
                "終了済みの現行受付先への切断の転送を省略しました: generation=%s %s: %s",
                current["generation"],
                type(error).__name__,
                error,
            )

    def _client(self, backend: Any, identifier: str) -> Any:
        if backend is None:
            return None
        return (
            getattr(backend, "_sdk_clients", {}).get(identifier)
            or getattr(backend, "_clients", {}).get(identifier)
            or self._ended_sdk_clients.get(identifier)
        )

    async def parent_sessions(self, parent: str, include_terminated: bool) -> list:
        conversation = self.managers.conversations.get(parent)
        if conversation is None:
            return []
        with self.managers._bound(conversation):
            response = await conversation.manager.list_sessions(include_terminated=include_terminated)
        return list(response["sessions"])

    async def _foreign_sessions(self, parent: str, include_terminated: bool) -> dict[str, list]:
        sessions: list = []
        unreachable: list = []
        for generation, entry in self.registry.generations().items():
            if generation == self.generation or not entry.get("ready") or entry.get("retired"):
                continue
            try:
                target = service_rpc.discovery(self.directory, generation)
            except OSError, ValueError:
                continue
            if not service_transport.process_alive(target["process"]):
                continue
            try:
                sessions.extend(
                    await service_rpc.request(
                        target,
                        "parent_sessions",
                        {"parent": parent, "include_terminated": include_terminated},
                        timeout=_OWNER_PROBE_SECONDS,
                    )
                )
            except (OSError, EOFError, TimeoutError, RuntimeError) as error:
                unreachable.append(
                    {
                        "generation": generation,
                        "server_instance": target.get("server_instance"),
                        "error": f"{type(error).__name__}: {error}",
                        "next_action": (
                            "この世代が所有するsessionは一覧に含まれていません。agents_serverの`list`が返す`server_generations`で"
                            "その世代のプロセスの生存を確かめ、応答が再開した後にlistを再実行してください。"
                            "応答しないままならそのプロセスを処置してください（処置前に自身のMCP接続先でないことを確かめてください）"
                        ),
                    }
                )
        return {"sessions": sessions, "unreachable": unreachable}

    def owns(self, parent: str, identifier: str) -> bool:
        conversation = self.managers.conversations.get(parent)
        return conversation is not None and (
            identifier in conversation.manager.sessions
            or identifier in conversation.manager._pending_resumes
            or identifier in conversation.manager._active_sends
        )

    async def recover_owner(
        self, parent: str, caller: runtime_environment.CallerContext, params: CallToolRequestParams
    ) -> dict:
        identifier = (params.arguments or {}).get("session_id")
        if params.name not in {"send_message", "stop"} or not isinstance(identifier, str) or not valid_session_id(identifier):
            return {"move_required": True}
        resolution = await run_file_operation(session_registry.resolve, identifier, state_root=self.directory.parent.parent)
        conversation = self.managers.conversations.get(parent)
        if resolution.server_instance != self.target["server_instance"] or conversation is None:
            return {"move_required": True}
        requesting, _environment, _native = self.managers.caller_identity(caller, params)
        transfer = await run_file_operation(ownership.lookup, identifier, self.directory.parent.parent)
        expected = parent if transfer is None else transfer.owner
        if requesting != expected or (transfer is not None and parent != transfer.physical_parent):
            return {"move_required": True}
        return await self.owned_call(parent, caller, params, recover=True)

    async def _check_handoff_send(self, parent: str, manager: AgentsServerManager, identifier: str) -> None:
        current = (
            manager.sessions.get(identifier)
            or manager.expired_sessions.get(identifier)
            or manager.stopped_sessions.get(identifier)
        )
        try:
            if current is None:
                info = await run_file_operation(session_registry.resolve, identifier, state_root=self.directory.parent.parent)
                if info.state is session_registry.Resolution.UNREADABLE:
                    raise ValueError("sessionの登録を読み取れません")
                retained = info.resume_info or info.handoff_info
                predecessor = retained.launch_info.handoff_predecessor if retained is not None else None
            else:
                predecessor = current.handoff_predecessor
            if predecessor is not None:
                previous = await self.start_requests.read_handoff(parent, predecessor)
                if previous is None or previous["state"] != "started" or previous["result"]["session_id"] != identifier:
                    raise ActionableError(
                        "引き継ぎ起動が確定していないため、追送は未配送です",
                        next_action="前任を起動した会話からstart_statusで同じ要求を照会する",
                    )
            if (current is None or current.status not in {"starting", "running"}) and (
                outgoing := await self.start_requests.read_handoff(parent, identifier)
            ) is not None:
                request_id = self.start_requests.handoff_id(identifier, outgoing.get("attempt", 1))
                raise ActionableError(
                    f"前任 {identifier} への追送は未配送です。start_statusのrequest_id: {request_id}",
                    next_action=f"request_id={request_id} をstart_statusで照会する",
                )
        except ActionableError:
            raise
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise ActionableError(
                "引き継ぎ起動の照会が成立せず、追送は未配送です",
                next_action="起動照会を復旧し、start_statusで同じ要求を照会する",
            ) from error

    async def owned_call(
        self, parent: str, caller: runtime_environment.CallerContext, params: CallToolRequestParams, *, recover: bool = False
    ) -> dict:
        conversation = self.managers.conversations.get(parent)
        identifier = (params.arguments or {}).get("session_id")
        if conversation is None or not isinstance(identifier, str):
            return {"move_required": True}
        session = conversation.manager.sessions.get(identifier)
        stopped = conversation.manager.stopped_sessions.get(identifier) if recover and params.name == "stop" else None
        force = params.name == "kill" and (params.arguments or {}).get("force") is True
        if (
            session is None
            and stopped is None
            and not (
                force
                and (identifier in conversation.manager._pending_resumes or identifier in conversation.manager._active_sends)
            )
        ):
            return {"move_required": True}
        send_epoch = await self._require_unfenced(identifier) if params.name == "send_message" else None
        lock = (
            self._locks.setdefault(identifier, asyncio.Lock())
            if recover or send_epoch is not None
            else contextlib.nullcontext()
        )
        await self._finish_adoption(identifier)
        next_turn = params.name == "send_message" and session is not None and (session.terminal or self._ended_turn(session))
        try:
            async with lock, self.gate.admit(new_turn=next_turn, session_id=identifier):
                await self._recheck_send_epoch(identifier, send_epoch)
                if params.name == "send_message":
                    await self._check_handoff_send(parent, conversation.manager, identifier)
                transfer = await run_file_operation(ownership.lookup, identifier, self.directory.parent.parent)
                if recover:
                    owner = await run_file_operation(
                        session_registry.resolve, identifier, state_root=self.directory.parent.parent
                    )
                    requesting, _environment, _native = self.managers.caller_identity(caller, params)
                    if (
                        owner.server_instance != self.target["server_instance"]
                        or requesting != (parent if transfer is None else transfer.owner)
                        or session is not conversation.manager.sessions.get(identifier)
                        or stopped is not None
                        and stopped is not conversation.manager.stopped_sessions.get(identifier)
                    ):
                        return {"move_required": True}
                    if params.name == "stop":
                        writer = conversation.manager._status_writer
                        collected = (
                            session is not None
                            and session.terminal
                            and (
                                session.result_delivered
                                or writer is not None
                                and await writer.result_state_async(identifier, session=session) == "consumed"
                            )
                        )
                        if not collected and (stopped is None or not stopped.result_delivered):
                            raise ActionableError(
                                "実行中または終了結果が未回収のため、資源を破棄していません",
                                next_action="showで状態を確認し、終了結果をatk agents waitで受け取る",
                            )
                if transfer is None:
                    conversation.caller = dataclasses.replace(
                        caller,
                        environment=connection_limit.preserve(conversation.caller.environment, caller.environment),
                        credit_shortages=conversation.caller.credit_shortages,
                    )
                    conversation.manager._caller_context = conversation.caller
                else:
                    requesting, _environment, _codex = self.managers.caller_identity(caller, params)
                    if requesting != transfer.owner or parent != transfer.physical_parent:
                        raise ownership.transferred_error(identifier, transfer.owner)
                with self.managers._bound(conversation):
                    selected = mcp_tools._SELECTED_MANAGER.set(conversation.manager)
                    try:
                        result = await mcp_tools.mcp._call_registered_tool(None, params)
                    finally:
                        mcp_tools._SELECTED_MANAGER.reset(selected)
                return {"result": result.model_dump(by_alias=True, exclude_none=True)}
        except service_turns.MoveRequired:
            return {"move_required": True}
        except ActionableError as error:
            rejected = CallToolResult(content=[TextContent(type="text", text=error.message)], is_error=True)
            return {"result": rejected.model_dump(by_alias=True, exclude_none=True)}

    async def call_tool(self, context: Any, params: CallToolRequestParams) -> Any:
        try:
            try:
                return await self._call_tool(context, params)
            except service_turns.MoveRequired as moved:
                caller = runtime_environment.current()
                assert caller is not None
                value = await service_rpc.forward_tool_call(
                    moved.target, "public_call", params, {"caller": _caller_payload(caller)}
                )
                return _RESULT.validate_python(value)
        except ActionableError as error:
            return CallToolResult(content=[TextContent(type="text", text=error.message)], is_error=True)

    async def _call_tool(self, context: Any, params: CallToolRequestParams) -> Any:
        caller = runtime_environment.current()
        if caller is None:
            raise RuntimeError("呼出元contextがありません")
        current = self._current()
        if current["generation"] != self.generation:
            value = await service_rpc.forward_tool_call(current, "public_call", params, {"caller": _caller_payload(caller)})
            return _RESULT.validate_python(value)
        if params.name == "start":
            self._admit_start()
        arguments = params.arguments or {}
        root = self.directory.parent.parent
        identifier = arguments.get("session_id")
        if params.name == "transfer_ownership" or params.name == "list" and arguments.get("predecessor_session_id"):
            async with self.managers.scope(params) as manager:
                successor = next(key for key, item in self.managers.conversations.items() if item.manager is manager)
                predecessor = arguments.get("predecessor_session_id")
                if (
                    predecessor is not None
                    and not isinstance(predecessor, str)
                    or identifier is not None
                    and not isinstance(identifier, str)
                ):
                    raise ActionableError("識別子は文字列で渡す必要があります", next_action="会話IDとsession_idを確認する")
                value = await self._handoff_sessions(
                    successor, manager, predecessor=predecessor, identifier=identifier, inspect=params.name == "list"
                )
                return CallToolResult(
                    structured_content=value, content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))]
                )
        if (
            params.name in {"show", "send_message", "kill", "stop"}
            and isinstance(identifier, str)
            and valid_session_id(identifier)
        ):
            lock = (
                contextlib.nullcontext()
                if params.name == "show"
                else ownership.operation_lock(
                    root,
                    identifier,
                    force=_force_target(params.name, arguments) is not None,
                    blocking=params.name == "send_message",
                )
            )
            async with contextlib.AsyncExitStack() as stack:
                try:
                    await stack.enter_async_context(lock)
                except OSError as error:
                    raise ActionableError(
                        f"先行の操作を待機中または所有の確認ができません: {error}",
                        next_action="showでsessionと処理中の操作を確認し、先行処理の後に再実行する",
                    ) from error
                transfer = await run_file_operation(ownership.lookup, identifier, root)
                if transfer is not None:
                    authority, _environment, _native = self.managers.caller_identity(caller, params)
                    if authority != transfer.owner:
                        raise ownership.transferred_error(identifier, transfer.owner)
                if params.name in {"send_message", "stop"}:
                    recovered = await self._recover_unindexed_owner(caller, params, identifier, transfer)
                    if recovered is not None:
                        return recovered
                return await self._call_local(context, params, caller, transfer=transfer)
        return await self._call_local(context, params, caller)

    async def _recover_unindexed_owner(
        self,
        caller: runtime_environment.CallerContext,
        params: CallToolRequestParams,
        identifier: str,
        transfer: ownership.Transfer | None,
    ) -> CallToolResult | InputRequiredResult | None:
        # pyfltr: allow-comment 会話の書込権を新しく取らず、現在の書き手へ操作だけを届ける。
        parent, _env, _native = self.managers.caller_identity(
            caller, params, identifier_override=transfer.physical_parent if transfer else None
        )
        if not parent or self.owns(parent, identifier):
            return None
        owner = await run_file_operation(session_registry.resolve, identifier, state_root=self.directory.parent.parent)
        instance = owner.server_instance
        if instance is None or instance == self.target["server_instance"]:
            return None
        target = await run_file_operation(service_owner_lookup.lookup, self.directory, instance)
        if target is None or self._known_owner(instance, generation=target["generation"]) is not None:
            return None
        destination = {**target, "endpoint": target.get("owner_endpoint") or target["endpoint"]}
        try:
            value = await service_rpc.forward_tool_call(
                destination, "recover_owner", params, {"parent": parent, "caller": _caller_payload(caller)}
            )
        except ActionableError as error:
            if isinstance(error.__cause__, service_rpc.RequestNotSentError) and await run_file_operation(
                service_owner_lookup.process_ended, target["process"]
            ):
                return None
            raise
        if value.get("move_required"):
            raise ActionableError(
                "記録された所有元では操作の受付を確認できず、要求は未配送です",
                next_action="showで同じsessionの状態と所有元を確認する",
            )
        return _RESULT.validate_python(value["result"])

    async def _call_local(
        self,
        context: Any,
        params: CallToolRequestParams,
        caller: runtime_environment.CallerContext,
        *,
        transfer: ownership.Transfer | None = None,
    ) -> Any:
        if params.name in {"start", "send_to_user"}:
            root = plugin_root.SERVER_PLUGIN_ROOT
            if not root.is_dir():
                raise ActionableError(
                    f"管理サービスの保持配布物が見つかりません: {root}。{params.name}は実行していません",
                    next_action=recover_from_failure(
                        component="管理サービスの配布物",
                        evidence=f"欠落したroot {root}、管理サービスのPID {os.getpid()}、agents-server.log",
                        first_step="受付世代の記録と配布物の回収記録を照合する",
                        retry=(
                            "認可の範囲でupdate-dotfilesを実行し、更新した配布物から再接続して受付世代を切り替える。"
                            "同じバージョンで復旧する場合、窓口だけの再接続では切り替わらないため、"
                            "実行中の委譲があれば停止を保留し、完了または引継ぎを調整する。"
                            f"停止の認可があり処理が残っていなければ、窓口を切断し、管理サービス（PID {os.getpid()}）を"
                            "終了してから実在する配布物で再接続する。回復を確認して同じ操作を再実行する"
                        ),
                    ),
                )
        if params.name in {"start_submit", "start_status"}:
            owner, _env, _native_codex = self.managers.caller_identity(caller, params)
            if not owner:
                raise ActionableError(
                    "再接続で照合できる呼出元の会話IDがありません",
                    next_action="MCP接続元の会話IDを確認する。会話IDを提供できないホストは同期のstartを使う",
                )
            return await self.start_requests.call(owner, params, self._start_detached, admit=self._admit_start)
        async with self.managers.scope(params) as caller_manager, contextlib.AsyncExitStack() as scopes:
            manager = caller_manager
            if transfer is not None:
                manager = await scopes.enter_async_context(self.managers.scope(params, transfer=transfer))
            parent = next(key for key, item in self.managers.conversations.items() if item.manager is manager)
            if params.name == "send_message":
                _LOG.info("MCP send_messageの親会話を確定: connection_id=%s parent=%s", caller.connection_id, parent)
            arguments = params.arguments or {}
            identifier = arguments.get("session_id")
            predecessor = arguments.get("handoff_from") if params.name == "start" else None
            origin = self.managers.conversations[parent]
            attempt = (
                await self.start_requests.read_handoff(parent, identifier)
                if params.name == "show" and isinstance(identifier, str)
                else None
            )
            state_root = self.directory.parent.parent
            registered = (
                await run_file_operation(session_registry.handoff_successor, identifier, state_root=state_root)
                if params.name == "show" and isinstance(identifier, str) and session_launchers.valid_launcher(identifier)
                else None
            )
            launcher = manager.launcher_session_id() or parent
            launch_ticket: pathlib.Path | None = None
            epoch: dict[str, str] | None = None
            if params.name == "start":
                launch_ticket, epoch = await scopes.enter_async_context(_pending_launch(state_root, launcher))
                if epoch != await self._require_unfenced(launcher):
                    raise ActionableError(
                        "強制停止と競合したため起動は未配送です", next_action="停止結果を確認してから起動する"
                    )
            force_id = _force_target(params.name, arguments)
            inherited_owner = (
                self.managers.handoff_child_owner(parent, identifier)
                if params.name in {"show", "send_message"} and isinstance(identifier, str)
                else None
            )
            if inherited_owner is not None and isinstance(identifier, str):
                await scopes.enter_async_context(self.managers.handoff_scope(inherited_owner))
                manager = inherited_owner.manager
            if inherited_owner is None and isinstance(identifier, str) and identifier not in manager.sessions:
                owner = await self._owner(identifier)
                if owner is not None and owner["generation"] != self.generation and await self._owns(owner, parent, identifier):
                    fence = (
                        _force_launch_fence(self.directory.parent.parent, force_id)
                        if force_id is not None
                        else contextlib.nullcontext()
                    )
                    async with fence:
                        caller_data = _caller_payload(caller)
                        if caller.connection_id is None:
                            # pyfltr: allow-comment 旧世代のowned_callは文字列を要求する。接続を持たないCLIは空文字列で伝える。
                            caller_data["connection_id"] = ""
                        operation = service_rpc.forward_tool_call(
                            owner, "owned_call", params, {"parent": parent, "caller": caller_data}
                        )
                        value = (
                            await self._force_dispatch(force_id, float(arguments.get("timeout", 270)), operation)
                            if force_id is not None
                            else await operation
                        )
                    if not value.get("move_required"):
                        result = _with_caller_root(
                            mcp_tools.relay_result(params.name, _RESULT.validate_python(value["result"]), owner, self.target),
                            caller_manager,
                        )
                        return (
                            _show_handoff(result, origin, identifier, attempt, registered) if params.name == "show" else result
                        )
                    if params.name == "show" and transfer is not None:
                        snapshot = await run_file_operation(_show_recorded_owner, state_root, transfer, owner, self.target)
                        if snapshot is not None:
                            return _show_handoff(snapshot, origin, identifier, attempt, registered)
                    try:
                        moved = await service_rpc.request(owner, "move", {"session_id": identifier})
                    except (RuntimeError, OSError, EOFError, TimeoutError) as error:
                        raise ActionableError(
                            f"session {identifier}の所有世代からの移譲を確認できず、新しい入力は未配送: "
                            f"owner_generation={owner['generation']}; error={type(error).__name__}: {error}",
                            next_action=(
                                "showで状態と所有世代を確認してから同じ入力を送り直す。"
                                "同じ失敗が続く場合は、errorが示す所有世代での失敗の原因を解消してから送り直す"
                            ),
                        ) from error
                    if not moved.get("moved"):
                        raise ActionableError(
                            "移譲可能な終了境界を待っています。新しい入力は未配送です",
                            next_action="showで状態を確認し、現在の処理の終了後に同じ入力を送る",
                        )
                    return await self._call_local(context, params, caller, transfer=transfer)
            send_epoch = None
            if params.name == "send_message" and isinstance(identifier, str) and session_launchers.valid_launcher(identifier):
                send_epoch = await self._require_unfenced(identifier)
            if (
                force_id is None
                and isinstance(identifier, str)
                and identifier in self._pending_restores
                and (task := self._moving.get(identifier))
            ):
                # 巡回が予約した所有確認に合流する。照会自身は再試行を増やさない。
                await asyncio.wait((task,))
            lock_id = predecessor if isinstance(predecessor, str) else identifier
            lock = self._locks.setdefault(lock_id, asyncio.Lock()) if isinstance(lock_id, str) else None
            show_local = (
                params.name == "show"
                and inherited_owner is None
                and isinstance(identifier, str)
                and identifier in manager.sessions
                and identifier not in self._pending_restores
                and identifier not in self._uncertain
                and lock is not None
                and lock.locked()
            )
            if lock is not None and lock.locked() and params.name in {"kill", "stop"} and force_id is None:
                # 先行の追送が終わるまで待つと、停止の上限が受付前の待機だけで尽きる。
                raise ActionableError(
                    "同じsessionへの先行要求が受付中のため停止要求は未配送です",
                    next_action="showで状態を確認し、先行要求の受付が終わった後に停止を再試行する",
                )
            if show_local and isinstance(identifier, str):
                selected = mcp_tools._SELECTED_MANAGER.set(manager)
                try:
                    shown = _with_caller_root(await mcp_tools.mcp._call_registered_tool(context, params), caller_manager)
                    return _show_handoff(shown, origin, identifier, attempt, registered)
                finally:
                    mcp_tools._SELECTED_MANAGER.reset(selected)
            lock_scope = lock if lock is not None and force_id is None else contextlib.nullcontext()
            async with lock_scope:
                automatic = lane_recovery.AUTOMATIC_HANDOFF.get()
                automatic_predecessor = manager.sessions.get(predecessor) if isinstance(predecessor, str) else None
                if automatic is not None and (
                    automatic_predecessor is None
                    or not await run_file_operation(
                        lane_recovery.recoverable_assignment,
                        automatic_predecessor,
                        automatic,
                        parent,
                        caller.environment,
                        state_root,
                    )
                ):
                    raise ActionableError(
                        "前任、統括または書込所有の状態が変わり、自動引き継ぎを開始しませんでした",
                        next_action="前任の状態とレーンの残工程を確認する",
                    )
                if isinstance(predecessor, str) and (existing := origin.handoff_successors.get(predecessor)) is not None:
                    async with ownership.operation_lock(state_root, predecessor):
                        await self._require_handoff_owner(state_root, predecessor, parent, launcher, origin.started_children)
                        raise handoff_completed_error(predecessor, existing)
                if isinstance(identifier, str):
                    if identifier in self._pending_restores or identifier in self._uncertain:
                        raise ActionableError(
                            f"session {identifier}の所有を確認できず、要求は未配送です",
                            next_action="管理サービスの登録簿で所有世代を確認し、通信の復旧後に再照会する",
                        )
                    await self._finish_adoption(identifier)
                next_turn = (
                    params.name == "start"
                    or params.name == "send_message"
                    and (
                        identifier not in manager.sessions
                        or manager.sessions[identifier].turn_completed
                        or manager.sessions[identifier].terminal
                    )
                )
                async with self.gate.admit(new_turn=next_turn, session_id=identifier):
                    send_owner = parent
                    prepared = (
                        await self.managers.prepare_handoff_children(origin, predecessor)
                        if isinstance(predecessor, str)
                        else None
                    )
                    if inherited_owner is not None and isinstance(identifier, str):
                        child = await self.managers.authorize_handoff_child(parent, identifier, inherited_owner)
                        if params.name == "send_message" and not pathlib.Path(child.cwd).is_absolute():
                            raise ActionableError(
                                "所有managerの子sessionに絶対cwdの記録がなく、追送は未配送です",
                                next_action="所有managerの起動記録でcwdを確認し、確認できるまで追送しない",
                            )
                        inherited_launcher = inherited_owner.manager.launcher_session_id()
                        if (
                            inherited_launcher is None
                            or self.managers.conversations.get(inherited_launcher) is not inherited_owner
                        ):
                            raise ActionableError(
                                "引き継いだ子の所有会話を確認できず、操作は未実行です",
                                next_action="未回収の子はcollect_handoffで回収する。応答欠落時は同じ collection_seq で取り直す",
                            )
                        send_owner = inherited_launcher
                    if params.name == "send_message" and isinstance(identifier, str):
                        await self._check_handoff_send(send_owner, manager, identifier)
                    unconfirmed_launcher = None
                    if force_id is not None and force_id not in manager.sessions and force_id not in manager._pending_resumes:
                        unconfirmed_launcher = manager.launcher_session_id() or parent
                    if force_id is not None:
                        if unconfirmed_launcher is not None and session_launchers.valid_launcher(force_id):
                            record = session_registry.registry_directory(state_root) / f"{force_id}.json"
                            if await run_file_operation(session_launchers.read_launcher, record) == unconfirmed_launcher:
                                unconfirmed_launcher = None
                        if unconfirmed_launcher is None:
                            await scopes.enter_async_context(_force_launch_fence(state_root, force_id))

                    async def guard(started: SessionState | None) -> None:
                        # 前任の解放後に、作業ツリーを使う処理が残らないことを確かめてから起動する。  pyfltr: allow-comment
                        if (
                            automatic is not None
                            and automatic_predecessor is not None
                            and started is None
                            and not await run_file_operation(
                                lane_recovery.recoverable_assignment,
                                automatic_predecessor,
                                automatic,
                                parent,
                                caller.environment,
                                state_root,
                                after_release=True,
                            )
                        ):
                            # 後任は起動していない。起動前の失敗として確定し、確認後に  pyfltr: allow-comment
                            # `handoff_retry_failed`で再開できる状態にする。  pyfltr: allow-comment
                            await manager_start._finish_unstarted_handoff()  # pylint: disable=protected-access
                            raise ActionableError(
                                "起動直前にレーンの安全な引き継ぎを確認できません",
                                next_action="前任と作業ツリーの状態を確認し、未起動を確認してから後任を起動する",
                            )
                        if epoch == await run_file_operation(_launch_fence, state_root, launcher):
                            return
                        if started is not None:
                            try:
                                await self.force_owned(parent, started.session_id, 270)
                                await self._force_children(started.session_id, 270)
                            except BaseException:
                                assert launch_ticket is not None
                                await run_file_operation(
                                    _record_launch_failure, state_root, launch_ticket, launcher, started.session_id
                                )
                                raise
                        raise ActionableError(
                            "強制停止と競合したため起動を取り消しました", next_action="停止結果を確認してから起動する"
                        )

                    await self._recheck_send_epoch(identifier, send_epoch)

                    handoff_record: dict[str, Any] = {}

                    async def reserve_handoff(cwd: str) -> None:
                        nonlocal handoff_record
                        assert isinstance(predecessor, str)
                        async with ownership.operation_lock(state_root, predecessor):
                            await self._require_handoff_owner(
                                state_root, predecessor, parent, launcher, origin.started_children
                            )
                            if (successor := origin.handoff_successors.get(predecessor)) is not None:
                                raise handoff_completed_error(predecessor, successor)
                            # pyfltr: allow-comment -- 所有を確認した呼出元にだけ既存の後任を示す。
                            claim, existing = await run_file_operation(
                                session_registry.claim_handoff, predecessor, state_root=state_root
                            )
                            if existing is not None:
                                raise handoff_completed_error(predecessor, existing)
                            if claim == "busy":
                                raise ActionableError(
                                    f"前任 {predecessor} の後任を別の要求が起動中です",
                                    next_action="同じ前任から重ねて起動しない。`show`で前任を照会し、後任の確定を待つ",
                                )
                            retry = arguments.get("handoff_retry_failed")
                            try:
                                handoff_record = await self.start_requests.reserve_handoff(
                                    parent, predecessor, cwd, retry_failed=retry if isinstance(retry, str) else None
                                )
                            except BaseException:
                                if claim == "claimed":
                                    await run_file_operation(
                                        session_registry.finish_handoff, predecessor, None, state_root=state_root
                                    )
                                raise

                    async def record_candidate(candidate: SessionState | None) -> None:
                        if not isinstance(predecessor, str):
                            return
                        assert handoff_record
                        if candidate is None:
                            handoff_record.pop("candidate", None)
                        else:
                            candidate.handoff_predecessor = predecessor
                            handoff_record["candidate"] = candidate.session_id
                            if automatic is not None and automatic.progress is not None:
                                handoff_record["automatic_progress"] = automatic.progress
                        await self.start_requests.update_handoff(predecessor, handoff_record)

                    async def finish_handoff(response: dict[str, Any]) -> None:
                        assert isinstance(predecessor, str) and handoff_record
                        published = response["status"] in {"running", "completed"}
                        if published or response["status"] == "failed":
                            await run_file_operation(
                                session_registry.finish_handoff,
                                predecessor,
                                response["session_id"] if published else None,
                                state_root=state_root,
                            )
                        if published:
                            successor = response["session_id"]
                            origin.started_children.add(successor)
                            self.managers.publish_handoff_children(origin, predecessor, successor, prepared)
                            handoff_record["result"] = {
                                **public_start_response(response),
                                "cwd": response["cwd"],
                                "model_type": response["model_type"],
                            }
                        elif response["status"] == "failed":
                            handoff_record["diagnostics"] = handoff_failure_diagnostics(response)
                        else:
                            return
                        handoff_record.pop("candidate", None)
                        handoff_record["state"] = "started" if published else "failed"
                        await self.start_requests.update_handoff(predecessor, handoff_record)

                    resolved_documents: list[pathlib.Path] = []
                    with (
                        launch_requests.ON_TASK_DOCUMENT_RESOLVED.set(
                            resolved_documents.append if params.name == "start" else None
                        ),
                        manager_start.START_RESOURCE_GUARD.set(guard if epoch is not None else None),
                        manager_start.HANDOFF_RESERVE.set(reserve_handoff if isinstance(predecessor, str) else None),
                        manager_start.HANDOFF_CANDIDATE.set(record_candidate if isinstance(predecessor, str) else None),
                        manager_start.HANDOFF_FINISH.set(finish_handoff if isinstance(predecessor, str) else None),
                        mcp_tools._SELECTED_MANAGER.set(manager),
                    ):
                        operation = mcp_tools.mcp._call_registered_tool(context, params)
                        if force_id is not None and unconfirmed_launcher is None:
                            result = await self._force_dispatch(force_id, float(arguments.get("timeout", 270)), operation)
                        else:
                            result = await operation
                    if params.name in {"show", "send_message"} and manager is not caller_manager:
                        result = _with_caller_root(result, caller_manager)
                    if handoff_record and isinstance(predecessor, str) and handoff_record["state"] == "pending":
                        handoff_record["state"] = "unknown"
                        await self.start_requests.update_handoff(predecessor, handoff_record)
                    if params.name == "show" and isinstance(identifier, str):
                        return _show_handoff(result, origin, identifier, attempt, registered)
                    if params.name == "start":
                        if isinstance(result, CallToolResult):
                            origin.last_start_rejection, result = note_start_result(
                                origin.last_start_rejection,
                                arguments,
                                result,
                                resolved_role=resolved_documents[-1] if resolved_documents else None,
                            )
                        else:
                            origin.last_start_rejection = None
                    if params.name == "start" and isinstance(result, CallToolResult) and not result.is_error:
                        details = result.structured_content or {}
                        successor = details.get("session_id")
                        if isinstance(successor, str) and successor in manager.sessions:
                            await guard(manager.sessions[successor])
                            origin.started_children.add(successor)
                            if (
                                isinstance(predecessor, str)
                                and predecessor not in origin.handoff_successors
                                and details.get("status") in {"running", "completed"}
                            ):
                                await run_file_operation(
                                    session_registry.finish_handoff, predecessor, successor, state_root=state_root
                                )
                                self.managers.publish_handoff_children(origin, predecessor, successor, prepared)
                    if (
                        force_id is not None
                        and unconfirmed_launcher is not None
                        and isinstance(result, CallToolResult)
                        and not result.is_error
                    ):
                        await self._force_children(
                            force_id, float(arguments.get("timeout", 270)), unconfirmed_launcher=unconfirmed_launcher
                        )
                    return result

    def _admit_start(self) -> None:
        if self.registration_lost():
            raise ActionableError(
                "管理サービスが世代の記録から外れているため、新しい委譲を起動していません",
                next_action="管理サービスへ接続し直し、現在の受付先から起動する",
            )

    async def _require_handoff_owner(
        self, state_root: pathlib.Path, predecessor: str, parent: str, launcher: str, started_children: set[str]
    ) -> None:
        current = await run_file_operation(ownership.lookup, predecessor, state_root)
        if current is not None:
            allowed = parent == current.owner or await self.start_requests.succeeds(current.owner, parent)
        elif predecessor in started_children:
            allowed = True
        else:
            record = session_registry.registry_directory(state_root) / f"{predecessor}.json"
            recorded = await run_file_operation(session_launchers.read_launcher, record)
            allowed = recorded == launcher or await self.start_requests.succeeds(recorded, launcher)
        if not allowed:
            raise ActionableError(
                "現在の所有者と一致せず、引き継ぎは未受付です"
                if current is not None
                else "前任を起動した会話と一致せず、引き継ぎは未受付です",
                next_action="所有会話から起動するか、移譲できる場合はtransfer_ownershipで引き取ってから試す",
            )

    async def _start_detached(self, request: CallToolRequestParams) -> Any:
        caller = runtime_environment.current()
        assert caller is not None
        with runtime_environment.bind(dataclasses.replace(caller, connection_id=None)):
            return await self.call_tool(None, request)

    async def _owns(self, owner: dict, parent: str, identifier: str) -> bool:
        """所有世代へ所有を照会する。応答しない世代を待ち続けず、終了済みの世代は登録簿による判定へ委ねる。

        2026-11-17、所有世代が停止・終了した後の照会と停止が、内部の待機上限（270秒）まで戻らないか生の接続エラーで終わった。
        """
        try:
            return bool(
                await service_rpc.request(
                    owner, "owns", {"parent": parent, "session_id": identifier}, timeout=_OWNER_PROBE_SECONDS
                )
            )
        except (OSError, EOFError, TimeoutError) as error:
            if not service_transport.process_alive(owner["process"]):
                # 所有世代が終了している。登録簿の所有者喪失の判定（中断の公開・委譲先CLIの停止）を使う。
                return False
            raise ActionableError(
                f"session {identifier}の所有照会に失敗し、要求は未配送です: owner_generation={owner['generation']}; "
                f"owner_server_instance={owner.get('server_instance')}; owner_process={owner['process']}; "
                f"queried_generation={self.generation}; error={type(error).__name__}: {error}",
                next_action=(
                    "同じ前提で待機や再発行を繰り返さない。"
                    "所有世代のプロセスが応答を再開するかをagents_serverの`list`が返す`server_generations`と`show`で確かめ、"
                    "応答しないままなら所有世代のプロセスを処置する。処置の前に、そのプロセスが自身のMCP接続先"
                    "（`queried_server_instance`）ではないことを確かめる"
                ),
            ) from error

    def _known_owner(self, instance: str, *, generation: str | None = None) -> dict | None:
        for key, entry in self.registry.generations().items():
            if generation is not None and key != generation:
                continue
            if not entry.get("ready"):
                continue
            with contextlib.suppress(OSError, ValueError):
                target = service_rpc.discovery(self.directory, key)
                if target.get("server_instance") == instance:
                    return target
        return None

    async def _owner(self, identifier: str) -> dict | None:
        resolution = await asyncio.to_thread(session_registry.resolve, identifier, state_root=self.directory.parent.parent)
        if resolution.server_instance is None:
            return None
        if (target := self._known_owner(resolution.server_instance)) is not None:
            return target
        issues = await self.managers.foreign_owner_issues({resolution.server_instance})
        if error := issues.get(resolution.server_instance):
            assert error.next_action is not None
            raise ActionableError(f"{error} 要求は未配送です。", next_action=error.next_action)
        if os.name == "nt" and resolution.state is session_registry.Resolution.RUNNING:
            raise ActionableError(
                f"session {identifier}の所有世代は現在の管理サービスの名前空間にありません",
                next_action=(
                    "元のセッションと同じ昇格状態で動くホストから、MCPの`show`を実行してください。"
                    "所有状況を確認するまでは、同じ送信や停止を繰り返さないでください。"
                ),
            )
        return None
