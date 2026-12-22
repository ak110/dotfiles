from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import pathlib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from mcp.types import CallToolRequestParams, CallToolResult, InputRequiredResult, TextContent

from agent_toolkit._agents_server import (
    api_credits,
    mcp_tools,
    result_projection,
    service_owner_lookup,
    service_rpc,
    service_start_requests,
    service_transport,
    service_turns,
    service_types,
)
from agent_toolkit._agents_server import delegation_ownership as ownership
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.service_force import _force_target
from agent_toolkit._agents_server.service_session_local import _RESULT, ServiceLocalSessionControl
from agent_toolkit._agents_server.service_session_move import _caller_payload, _restore_caller
from agent_toolkit._agents_server.shared_layout import valid_session_id
from agent_toolkit._common import (
    agents_db,
    connection_limit,
    delivery_class,
    registry_forwarding,
    runtime_environment,
    session_registry,
)
from agent_toolkit._common.next_action import ActionableError

# 分割前と同じサービス内の所有状態を、このmixinと実体の間で共有する。
from agent_toolkit._common.rejection import Check

if TYPE_CHECKING:
    from agent_toolkit._agents_server.manager import AgentsServerManager
    from agent_toolkit._agents_server.service_generations import GenerationRegistry
    from agent_toolkit._agents_server.service_projection import ProjectionHub

_OWNER_PROBE_SECONDS = 10.0
_LOG = logging.getLogger("agent-toolkit.agents-server.service")


class ServiceSessionControl(ServiceLocalSessionControl):
    if TYPE_CHECKING:
        directory: pathlib.Path
        projections: ProjectionHub
        registry: GenerationRegistry
        _contexts: set[str]
        _attached: dict[str, set[object]]

        def _has_held_replies(self, session: Any) -> bool: ...
        def holdings(self, *, working_only: bool = False) -> list[str]: ...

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

    def attach(self, identifier: str) -> object:
        """MCP接続の開始を記録し、終了時に`detach`へ渡す標識を返す。  pyfltr: allow-comment"""
        token = object()
        self._attached.setdefault(identifier, set()).add(token)
        return token

    async def detach(self, identifier: str, token: object) -> None:
        """MCP接続の終了を記録し、同じ識別子の接続が残らなければ会話から切断する。  pyfltr: allow-comment

        転送プロセスは再接続でも同じ識別子を使うため、旧接続の終了処理が再接続の後に実行されることがある。
        """
        tokens = self._attached.get(identifier)
        if tokens is None or token not in tokens:
            return
        tokens.discard(token)
        if not tokens:
            del self._attached[identifier]
            await self.disconnect(identifier)

    async def disconnect(self, identifier: str) -> None:
        if identifier in self._attached:
            # pyfltr: allow-comment 旧世代から転送された切断でも、この世代に同じ識別子の接続が残る間は登録を消さない。
            return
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

    async def _owner_release(self, identifier: str, expected: session_registry.SessionResolution | None) -> bool:
        """生存中の別の世代に終了済みの登録か、実行権を失ったまま残る登録の解放を求める。  pyfltr: allow-comment

        依頼を受けられない版の世代、応答しない世代、解放を断った世代では偽を返し、呼び出し側は従来の拒否を返す。
        """
        if expected is not None:
            resolution, executing = expected, bool(expected.live_executors)
        else:
            resolution, executing = await run_file_operation(_terminal_record, identifier, self.directory.parent.parent)
            if resolution.phase not in session_registry.END_PHASES:
                return False
        instance = resolution.server_instance
        if (
            resolution.phase is session_registry.Phase.RESUMING
            or instance is None
            or instance == self.target["server_instance"]
            or executing
        ):
            return False
        target = self._known_owner(instance)
        if target is None or target["generation"] == self.generation:
            return False
        operation = "release_unheld" if expected is not None else "release_terminal"
        try:
            reply = await service_rpc.request(
                target,
                operation,
                {"session_id": identifier, "turn_seq": resolution.recorded_turn_seq},
                timeout=_OWNER_PROBE_SECONDS,
            )
        except (OSError, EOFError, TimeoutError, RuntimeError) as error:
            _LOG.warning(
                "終了済みsessionの登録の解放を記録元の世代へ依頼できませんでした: session_id=%s generation=%s %s: %s",
                identifier,
                target["generation"],
                type(error).__name__,
                error,
            )
            return False
        return isinstance(reply, dict) and reply.get("released") is True

    async def release_unheld(self, identifier: str, turn_seq: int) -> dict:
        root = self.directory.parent.parent
        async with self._locks.setdefault(identifier, asyncio.Lock()):
            record = await run_file_operation(session_registry.resolve, identifier, state_root=root, include_recorded_at=True)
            if (
                record.server_instance != self.target["server_instance"]
                or record.recorded_turn_seq != turn_seq
                or record.resume_info is None
                or record.resume_info.status != "running"
                or not record.recorded_at
                or not result_projection.elapsed_seconds(record.recorded_at)
                or not self._superseded()
                or self.managers.holder(identifier) is not None
                or self._pending_restores
                or self._uncertain
                or self.holdings(working_only=True)
                or self._runtime is None
                or self._runtime.broker._resources
            ):
                return {"released": False}
            released = await run_file_operation(
                _release_unheld, identifier, root, (self.target["server_instance"], turn_seq), record.recorded_at
            )
            return {"released": released}

    async def _release_unheld_terminal(self, identifier: str) -> bool:
        return (await self.release_terminal(identifier, retain_result=True)).get("released") is True

    async def release_terminal(self, identifier: str, *, retain_result: bool = False) -> dict:
        """別の世代が`stop`を受けた終了済みsessionについて、この世代が書き手である登録を解放する。  pyfltr: allow-comment

        会話がsessionの状態を持てば、その会話の`stop`で破棄する（`retain_result`は`stop`と同じ意味）。
        どの会話も持たなければ、登録の書き手はこの世代だけなので、登録だけを解放する。
        実行中、再開の受付中、移譲中、実行プロセスの生存中、記録の書き手が別の世代のsessionは解放しない。
        """
        if not valid_session_id(identifier):
            return {"released": False}
        state_root = self.directory.parent.parent
        async with self._locks.setdefault(identifier, asyncio.Lock()):
            resolution, executing = await run_file_operation(_terminal_record, identifier, state_root)
            moving = self._moving.get(identifier)
            if (
                resolution.phase not in session_registry.END_PHASES
                or resolution.server_instance != self.target["server_instance"]
                or executing
                or (moving is not None and not moving.done())
            ):
                return {"released": False}
            conversation = self.managers.holder(identifier)
            if conversation is None:
                released = await run_file_operation(
                    _release_unheld, identifier, state_root, (self.target["server_instance"], resolution.recorded_turn_seq)
                )
                return {"released": released}
            manager = conversation.manager
            session = manager.sessions.get(identifier)
            if (session is not None and not session.terminal) or identifier in manager._service_paused:
                return {"released": False}
            gate = conversation.runtime.gate if conversation.runtime else None
            with self.managers._bound(conversation):
                try:
                    async with gate.admit(new_turn=False, session_id=identifier) if gate else contextlib.nullcontext():
                        await manager.stop(identifier, retain_result=retain_result)
                except service_turns.MoveRequired:
                    return {"released": False}
            return {"released": True}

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
        if not await self.start_requests.same_owner(expected, requesting) or (
            transfer is not None and parent != transfer.physical_parent
        ):
            return {"move_required": True}
        return await self.owned_call(parent, caller, params, recover=True)

    async def _check_handoff_send(self, parent: str, manager: AgentsServerManager, identifier: str) -> None:
        current = (
            manager.sessions.get(identifier)
            or (expired.get(identifier) if isinstance(expired := getattr(manager, "expired_sessions", None), Mapping) else None)
            or (stopped.get(identifier) if isinstance(stopped := getattr(manager, "stopped_sessions", None), Mapping) else None)
        )
        try:
            owners = await self._handoff_owners(parent, identifier, manager=manager)
            if current is None:
                info = await run_file_operation(session_registry.resolve, identifier, state_root=self.directory.parent.parent)
                if info.phase is session_registry.Phase.UNREADABLE:
                    raise ValueError("sessionの登録を読み取れません")
                retained = info.resume_info or info.handoff_info
                predecessor = retained.launch_info.handoff_predecessor if retained is not None else None
            else:
                predecessor = current.handoff_predecessor
            if predecessor is not None:
                previous = await self._read_owned_handoff(owners, predecessor)
                if previous is None or previous["state"] != "started" or previous["result"]["session_id"] != identifier:
                    raise delivery_class.mark(
                        ActionableError(
                            Check.OWNER.explain("引き継ぎ起動が確定していないため、追送は未配送です"),
                            next_action="前任を起動した会話からstart_statusで同じ要求を照会する",
                        ),
                        delivery_class.RESENDABLE,
                    )
            if current is None or current.status not in {"starting", "running"}:
                origin = self.managers.conversations.get(parent)
                if origin is not None:
                    successor, request_id = await self._resolve_send_handoff_state(
                        parent, origin, manager, identifier, owner_verified=current is not None
                    )
                else:
                    outgoing = await self._read_owned_handoff(owners, identifier)
                    successor = service_start_requests.handoff_successor(outgoing) if outgoing is not None else None
                    request_id = (
                        self.start_requests.handoff_id(identifier, outgoing.get("attempt", 1))
                        if outgoing is not None and successor is None
                        else None
                    )
                if successor is not None:
                    raise delivery_class.mark(
                        ActionableError(
                            Check.OWNER.explain(f"前任 {identifier} への追送は未配送です。後任 {successor} へ引き継ぎ済みです"),
                            next_action=(
                                f"`show`に後任 {successor} を指定して状態を確かめ、続けるなら後任へ`send_message`を送る"
                            ),
                        ),
                        delivery_class.REJECTED,
                    )
                if request_id is not None:
                    # pyfltr: allow-comment 引き継ぎの記録がある前任は、起動の成否によらず追送を受け付けない。
                    raise delivery_class.mark(
                        ActionableError(
                            Check.OWNER.explain(
                                f"前任 {identifier} への追送は未配送です。start_statusのrequest_id: {request_id}"
                            ),
                            next_action=f"request_id={request_id} をstart_statusで照会する",
                        ),
                        delivery_class.REJECTED,
                    )
        except ActionableError:
            raise
        except (OSError, KeyError, TypeError, ValueError) as error:
            raise delivery_class.mark(
                ActionableError(
                    "引き継ぎ起動の照会が成立せず、追送は未配送です",
                    next_action="起動照会を復旧し、start_statusで同じ要求を照会する",
                ),
                delivery_class.RESENDABLE,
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
        next_turn = (
            params.name == "send_message"
            and session is not None
            and not self._has_held_replies(session)
            and (session.terminal or self._ended_turn(session))
        )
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
                        or not await self.start_requests.same_owner(parent if transfer is None else transfer.owner, requesting)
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
                                Check.OWNER.explain("実行中または終了結果が未回収のため、資源を破棄していません"),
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
                    if (
                        not await self.start_requests.same_owner(transfer.owner, requesting)
                        or parent != transfer.physical_parent
                    ):
                        raise delivery_class.mark(
                            ownership.transferred_error(identifier, transfer.owner), delivery_class.REJECTED
                        )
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
            return {"result": _rejection(params, error).model_dump(by_alias=True, exclude_none=True)}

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
            return _rejection(params, error)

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
        params = await run_file_operation(_to_agent, params, self.directory.parent.parent)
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
                    raise ActionableError(
                        Check.MISTAKE.explain("識別子は文字列で渡す必要があります"), next_action="会話IDとsession_idを確認する"
                    )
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
                    raise delivery_class.mark(
                        ActionableError(
                            Check.OWNER.explain(f"先行の操作を待機中または所有の確認ができません: {error}"),
                            next_action="showでsessionと処理中の操作を確認し、先行処理の後に再実行する",
                        ),
                        delivery_class.RESENDABLE,
                    ) from error
                transfer = await run_file_operation(ownership.lookup, identifier, root)
                if transfer is not None:
                    authority, _environment, _native = self.managers.caller_identity(caller, params)
                    if not await self.start_requests.same_owner(transfer.owner, authority):
                        raise delivery_class.mark(
                            ownership.transferred_error(identifier, transfer.owner), delivery_class.REJECTED
                        )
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
            raise delivery_class.mark(
                ActionableError(
                    "記録された所有元では操作の受付を確認できず、要求は未配送です",
                    next_action="showで同じsessionの状態と所有元を確認する",
                ),
                delivery_class.RESENDABLE,
            )
        return _RESULT.validate_python(value["result"])

    async def _owns(self, owner: service_types.ReadyTarget, parent: str, identifier: str) -> bool:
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
            raise delivery_class.mark(
                ActionableError(
                    f"session {identifier}の所有照会に失敗し、要求は未配送です: owner_generation={owner['generation']}; "
                    f"owner_server_instance={owner.get('server_instance')}; owner_process={owner['process']}; "
                    f"queried_generation={self.generation}; error={type(error).__name__}: {error}",
                    next_action=(
                        "同じ前提で待機や再発行を繰り返さない。"
                        "所有世代のプロセスが応答を再開するかをagents_serverの`list`が返す`server_generations`と`show`で確かめ、"
                        "応答しないままなら所有世代のプロセスを処置する。処置の前に、そのプロセスが自身のMCP接続先"
                        "（`queried_server_instance`）ではないことを確かめる"
                    ),
                ),
                delivery_class.RESENDABLE,
            ) from error

    def _known_owner(self, instance: str, *, generation: str | None = None) -> service_types.ReadyTarget | None:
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

    async def _owner(self, identifier: str) -> service_types.ReadyTarget | None:
        resolution = await asyncio.to_thread(session_registry.resolve, identifier, state_root=self.directory.parent.parent)
        if resolution.server_instance is None:
            return None
        if (target := self._known_owner(resolution.server_instance)) is not None:
            return target
        issues = await self.managers.foreign_owner_issues({resolution.server_instance})
        if error := issues.get(resolution.server_instance):
            assert error.next_action is not None
            raise delivery_class.mark(
                ActionableError(f"{error} 要求は未配送です。", next_action=error.next_action), delivery_class.RESENDABLE
            )
        if os.name == "nt" and resolution.phase in session_registry.ACTIVE_PHASES:
            raise delivery_class.mark(
                ActionableError(
                    Check.OWNER.explain(f"session {identifier}の所有世代は現在の管理サービスの名前空間にありません"),
                    next_action=(
                        "元のセッションと同じ昇格状態で動くホストから、MCPの`show`を実行してください。"
                        "所有状況を確認するまでは、同じ送信や停止を繰り返さないでください。"
                    ),
                ),
                delivery_class.RESENDABLE,
            )
        return None


def _rejection(params: CallToolRequestParams, error: ActionableError) -> CallToolResult:
    """配送前に断った`send_message`の拒否文へ、拒否を作った箇所が付けた配送区分の行を載せる。  pyfltr: allow-comment

    区分の無い拒否は`undetermined`として載せる。ほかの操作の拒否には区分の行を付けない。
    """
    if params.name == "send_message":
        delivery_class.annotate(error)
    return CallToolResult(content=[TextContent(type="text", text=error.message)], is_error=True)


def _terminal_record(identifier: str, state_root: pathlib.Path) -> tuple[session_registry.SessionResolution, bool]:
    resolution = session_registry.resolve(identifier, state_root=state_root)
    return resolution, any(process.exists() for process in resolution.executor_processes)


def _to_agent(params: CallToolRequestParams, state_root: pathlib.Path) -> CallToolRequestParams:
    """runnerの担当に取り込んだ会話のIDへの操作を、担当のIDへ替える。  pyfltr: allow-comment"""
    changed = {
        name: seat
        for name in ("session_id", "handoff_from")
        if params.name not in {"start_submit", "start_status", "transfer_ownership"}
        and isinstance(target := (params.arguments or {}).get(name), str)
        and not agents_db.is_agent_id(target)
        and (seat := agents_db.seat(target, state_root)) is not None
    }
    return params.model_copy(update={"arguments": {**(params.arguments or {}), **changed}}) if changed else params


def _release_unheld(
    identifier: str, state_root: pathlib.Path, expected_owner: tuple[str, int | None], unheld_since: str | None = None
) -> bool:
    owner = registry_forwarding.PublicationIdentity(
        session_registry.owner_process(), session_registry.owner_server_instance(), session_registry.effort_receiver()
    )
    with registry_forwarding.bind(None, owner=owner):
        return session_registry.release(
            identifier, reason="stopped", state_root=state_root, expected_owner=expected_owner, unheld_since=unheld_since
        )
