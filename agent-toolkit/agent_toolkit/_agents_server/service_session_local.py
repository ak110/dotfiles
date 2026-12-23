from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import json
import logging
import os
import pathlib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from mcp.types import CallToolRequestParams, CallToolResult, InputRequiredResult, TextContent
from pydantic import TypeAdapter

from agent_toolkit._agents_server import (
    adoption,
    launch_requests,
    manager_start,
    manager_types,
    mcp_tools,
    plugin_root,
    runner_client,
    service_rpc,
    service_types,
    shared_roots,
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
from agent_toolkit._agents_server.service_session_move import ServiceSessionMove, _caller_payload
from agent_toolkit._agents_server.service_start_requests import (
    StartRequests,
    handoff_completed_error,
    handoff_failure_diagnostics,
    handoff_successor,
    note_start_result,
    pre_start_failure,
    settle_failure,
)
from agent_toolkit._common import agents_db, delivery_class, runtime_environment, session_launchers, session_registry
from agent_toolkit._common.next_action import ActionableError, recover_from_failure
from agent_toolkit._common.rejection import Check

if TYPE_CHECKING:
    from agent_toolkit._agents_server.manager import AgentsServerManager
    from agent_toolkit._agents_server.service_context import Conversation
    from agent_toolkit._agents_server.session_state import SessionState

_RESULT = TypeAdapter(CallToolResult | InputRequiredResult)
_LOG = logging.getLogger("agent-toolkit.agents-server.service")
_CALLER_SCOPE_FIELDS = (
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "AGENT_TOOLKIT_OWNER_SESSION",
    "AGENT_TOOLKIT_STATUS_HOST_SESSION",
    "AGENT_TOOLKIT_DELEGATED_SESSION",
)


def _show_recorded_owner(
    state_root: pathlib.Path, transfer: ownership.Transfer, owner: service_types.ReadyTarget, queried: dict
) -> CallToolResult | None:
    resolution = session_registry.resolve(transfer.session_id, state_root=state_root, include_recorded_at=True)
    info = resolution.resume_info or resolution.handoff_info
    if (
        info is None
        or resolution.phase not in session_registry.ACTIVE_PHASES | session_registry.END_PHASES
        or resolution.owner_root_session_id != transfer.source_root
        or not resolution.server_instance
        or resolution.server_instance != owner.get("server_instance")
        or ownership.lookup(transfer.session_id, state_root) != transfer
    ):
        return None
    status = "running" if resolution.phase in session_registry.ACTIVE_PHASES else info.status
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
    result: Any, origin: Conversation, identifier: str, attempt: service_types.StartRecord | None, registered: str | None = None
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


class ServiceLocalSessionControl(ServiceForceControl, ServiceSessionMove, ServiceHandoff):
    if TYPE_CHECKING:
        directory: pathlib.Path
        start_requests: StartRequests

        def registration_lost(self) -> bool: ...
        async def call_tool(self, context: Any, params: CallToolRequestParams) -> Any: ...
        async def _owner(self, identifier: str) -> service_types.ReadyTarget | None: ...
        async def _owns(self, owner: service_types.ReadyTarget, parent: str, identifier: str) -> bool: ...
        async def _check_handoff_send(self, parent: str, manager: AgentsServerManager, identifier: str) -> None: ...

    async def _handoff_owners(
        self,
        parent: str,
        identifier: str,
        *,
        manager: AgentsServerManager | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> set[str]:
        """追送・照会先の引き継ぎ記録を所有しうる会話。物理の親、その会話の委譲元、移譲先の所有者の3つ。  pyfltr: allow-comment

        process-loopのオーケストレーターは、MCPでは自身の会話、CLIではスーパーバイザーの会話として起動・追送・照会する。
        この2つと歴代のオーケストレーターを同じ所有者とみなす照合は、`StartRequests.same_owner`が行う。
        2026-12-14に、この経路の追送が「引き継ぎ起動が確定していない」で拒否され、4レーンが約3.5時間止まった。
        """
        owners = {parent}
        target_manager = manager
        if target_manager is None and (conversation := self.managers.conversations.get(parent)) is not None:
            target_manager = conversation.manager
        if target_manager is not None:
            if isinstance(launcher := await run_file_operation(target_manager.launcher_session_id), str) and launcher:
                owners.add(launcher)
        elif environment is not None and (identity := shared_roots.resolve_status_file_identity(environment)) is not None:
            if identity.host_session_id is not None:
                owners.add(identity.host_session_id)
            elif not identity.root_session_id.startswith(shared_roots.PROCESS_ROOT_PREFIX):
                owners.add(identity.root_session_id)
        if (transfer := await run_file_operation(ownership.lookup, identifier, self.directory.parent.parent)) is not None:
            owners.add(transfer.owner)
        return owners

    async def _read_owned_handoff(self, owners: set[str], predecessor: str) -> service_types.StartRecord | None:
        return await self.start_requests.read_owned_handoff(owners, predecessor)

    async def _has_handoff_owner_access(
        self, state_root: pathlib.Path, predecessor: str, parent: str, launcher: str, started_children: set[str]
    ) -> bool:
        current = await run_file_operation(ownership.lookup, predecessor, state_root)
        if current is not None:
            return await self.start_requests.same_owner(current.owner, parent) or await self.start_requests.succeeds(
                current.owner, parent
            )
        if predecessor in started_children:
            return True
        record = session_registry.registry_directory(state_root) / f"{predecessor}.json"
        recorded = await run_file_operation(session_launchers.read_launcher, record)
        return await self.start_requests.same_owner(recorded, launcher) or await self.start_requests.succeeds(
            recorded, launcher
        )

    async def _resolve_send_handoff_state(
        self,
        parent: str,
        origin: Conversation,
        manager: AgentsServerManager,
        identifier: str,
        *,
        owner_verified: bool,
    ) -> tuple[str | None, str | None]:
        """追送対象の交代記録から`(確定した後任session_id, 未確定のhandoff_request_id)`を返す。  pyfltr: allow-comment"""
        if (successor := origin.handoff_successors.get(identifier)) is not None:
            return successor, None
        if not session_launchers.valid_launcher(identifier):
            return None, None
        state_root = self.directory.parent.parent
        raw_launcher = manager.launcher_session_id()
        launcher = raw_launcher if isinstance(raw_launcher, str) and raw_launcher else parent
        authorized = owner_verified or await self._has_handoff_owner_access(
            state_root, identifier, parent, launcher, origin.started_children
        )
        if (
            authorized
            and (registered := await run_file_operation(session_registry.handoff_successor, identifier, state_root=state_root))
            is not None
        ):
            return registered, None
        owners = await self._handoff_owners(parent, identifier, manager=manager)
        outgoing = await self._read_owned_handoff(owners, identifier)
        if outgoing is None:
            return None, None
        if (recorded := handoff_successor(outgoing)) is not None:
            return recorded, None
        return None, StartRequests.handoff_id(identifier, outgoing.get("attempt", 1))

    async def _undelivered_send_error(
        self,
        parent: str,
        origin: Conversation,
        manager: AgentsServerManager,
        identifier: str,
        *,
        owner_verified: bool,
        failure_reason: str,
        fallback_next_action: str,
    ) -> ActionableError:
        try:
            successor, request_id = await self._resolve_send_handoff_state(
                parent, origin, manager, identifier, owner_verified=owner_verified
            )
        except OSError, KeyError, TypeError, ValueError:
            successor, request_id = None, None
        if successor is not None:
            return delivery_class.mark(
                ActionableError(
                    Check.OWNER.explain(
                        f"前任 {identifier} への追送は未配送です。後任 {successor} へ引き継ぎ済みです（{failure_reason}）"
                    ),
                    next_action=(
                        f"`show`に後任 {successor} を指定して状態を確かめ、続けるなら後任 {successor} へ`send_message`を送る"
                    ),
                ),
                delivery_class.REJECTED,
            )
        if request_id is not None:
            return delivery_class.mark(
                ActionableError(
                    Check.OWNER.explain(
                        f"前任 {identifier} への追送は未配送です。start_statusのrequest_id: {request_id}（{failure_reason}）"
                    ),
                    next_action=(
                        f"`start_status`に request_id={request_id} を指定し、`show`に {identifier} を指定して"
                        "後任の有無を確かめる。後任が確定していれば後任へ`send_message`を送る"
                    ),
                ),
                delivery_class.REJECTED,
            )
        return delivery_class.mark(
            ActionableError(Check.OWNER.explain(failure_reason), next_action=fallback_next_action),
            delivery_class.RESENDABLE,
        )

    @staticmethod
    async def _forward_owned(
        owner: service_types.ReadyTarget,
        parent: str,
        caller: runtime_environment.CallerContext,
        params: CallToolRequestParams,
    ) -> dict:
        caller_data = _caller_payload(caller)
        if caller.connection_id is None:
            # pyfltr: allow-comment 旧世代のowned_callは文字列を要求する。接続を持たないCLIは空文字列で伝える。
            caller_data["connection_id"] = ""
        return await service_rpc.forward_tool_call(owner, "owned_call", params, {"parent": parent, "caller": caller_data})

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
            owner, env, _native_codex = self.managers.caller_identity(caller, params)
            if not owner:
                raise ActionableError(
                    "再接続で照合できる呼出元の会話IDがありません",
                    next_action="MCP接続元の会話IDを確認する。会話IDを提供できないホストは同期のstartを使う",
                )
            return await self.start_requests.call(
                owner,
                params,
                self._start_detached,
                admit=self._admit_start,
                handoff_owners=functools.partial(self._handoff_owners, owner, environment=env),
            )
        async with contextlib.AsyncExitStack() as scopes:
            try:
                caller_manager = await scopes.enter_async_context(self.managers.scope(params))
            except Exception as error:  # noqa: BLE001  # この局所境界では起動処理を呼んでいない
                if params.name != "start" or "handoff_from" in (params.arguments or {}):
                    raise
                try:
                    resolved, _, native = self.managers.caller_identity(caller, params)
                except Exception:  # noqa: BLE001  # 診断できなくても元の起動失敗を返す
                    has_identifier = is_codex = "unconfirmed"
                else:
                    has_identifier = str(bool(resolved))
                    is_codex = str(native)
                present = ",".join(key for key in _CALLER_SCOPE_FIELDS if key in caller.environment)
                _LOG.error(
                    "ローカルの起動処理を呼ぶ前に失敗しました: stage=caller_scope tool=start "
                    "reason=%s trusted_top_level=unconfirmed connection_present=%s identity_keys=%s "
                    "identifier_present=%s native_codex=%s",
                    "actionable_error" if isinstance(error, ActionableError) else "unexpected_error",
                    caller.connection_id is not None,
                    present or "-",
                    has_identifier,
                    is_codex,
                )
                return pre_start_failure(error, stage="caller_scope")
            manager = caller_manager
            if transfer is not None:
                manager = await scopes.enter_async_context(self.managers.scope(params, transfer=transfer))
            parent = next(key for key, item in self.managers.conversations.items() if item.manager is manager)
            if params.name == "send_message":
                _LOG.info("MCP send_messageの親会話を確定: connection_id=%s parent=%s", caller.connection_id, parent)
            arguments = params.arguments or {}
            if (adopted := await self._adopted(params, manager, parent, transfer)) is not None:
                return await self._call_local(context, adopted, caller)
            identifier = arguments.get("session_id")
            predecessor = arguments.get("handoff_from") if params.name == "start" else None
            if agents_db.is_agent_id(predecessor):
                # runnerの担当の交代は、DBで1人に決まるため、前任ごとの予約を作らない。  # pyfltr: allow-comment
                predecessor = None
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
                try:
                    launch_ticket, epoch = await scopes.enter_async_context(_pending_launch(state_root, launcher))
                    if epoch != await self._require_unfenced(launcher):
                        raise ActionableError(
                            "強制停止と競合したため起動は未配送です", next_action="停止結果を確認してから起動する"
                        )
                except Exception as error:  # noqa: BLE001  # 起動票は担当を呼ぶ前に用意する
                    if predecessor is not None:
                        raise
                    return pre_start_failure(error, stage="launch_ticket")
            force_id = _force_target(params.name, arguments)
            inherited_owner = (
                self.managers.handoff_child_owner(parent, identifier)
                if params.name in {"show", "send_message"} and isinstance(identifier, str)
                else None
            )
            if inherited_owner is not None and isinstance(identifier, str):
                await scopes.enter_async_context(self.managers.handoff_scope(inherited_owner))
                manager = inherited_owner.manager
            if (
                params.name == "send_message"
                and transfer is None
                and inherited_owner is None
                and isinstance(identifier, str)
                and (running := self.managers.running_holder(identifier)) is not None
                and running[1].manager is not manager
                and await self.start_requests.same_owner(running[0], parent)
            ):
                # 同じ所有者の別の会話が実行中の担当を持つ時は、その会話のmanagerから届ける。  # pyfltr: allow-comment
                await scopes.enter_async_context(self.managers.handoff_scope(running[1]))
                manager = running[1].manager
            if inherited_owner is None and isinstance(identifier, str) and identifier not in manager.sessions:
                owner = await self._owner(identifier)
                foreign = owner is not None and owner["generation"] != self.generation
                held = foreign and owner is not None and await self._owns(owner, parent, identifier)
                if foreign and owner is not None and not held and params.name == "send_message" and transfer is None:
                    # 別の世代に残る同じ所有者の会話が実行中の担当を持つ時は、その会話へ届ける。  # pyfltr: allow-comment
                    for other in await self.start_requests.other_owner_conversations(parent):
                        if not await self._owns(owner, other, identifier):
                            continue
                        value = await self._forward_owned(owner, other, caller, params)
                        if not value.get("move_required"):
                            relayed = _RESULT.validate_python(value["result"])
                            return _with_caller_root(
                                mcp_tools.relay_result(params.name, relayed, dict(owner), self.target), caller_manager
                            )
                if held and owner is not None:
                    fence = (
                        _force_launch_fence(self.directory.parent.parent, force_id)
                        if force_id is not None
                        else contextlib.nullcontext()
                    )
                    async with fence:
                        operation = self._forward_owned(owner, parent, caller, params)
                        value = (
                            await self._force_dispatch(force_id, float(arguments.get("timeout", 270)), operation)
                            if force_id is not None
                            else await operation
                        )
                    if not value.get("move_required"):
                        result = _with_caller_root(
                            mcp_tools.relay_result(
                                params.name, _RESULT.validate_python(value["result"]), dict(owner), self.target
                            ),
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
                        if params.name == "send_message":
                            raise (
                                await self._undelivered_send_error(
                                    parent,
                                    origin,
                                    manager,
                                    identifier,
                                    owner_verified=True,
                                    failure_reason=(
                                        f"session {identifier}の所有世代からの移譲を確認できず、追送は未配送です: "
                                        f"owner_generation={owner['generation']}; error={type(error).__name__}: {error}"
                                    ),
                                    fallback_next_action=(
                                        f"`show`に {identifier} を指定して状態・所有世代と引き継ぎの有無"
                                        "（`handoff_successor`・`handoff_request_id`）または`list`を確認し、"
                                        "後任が確定していれば後任へ`send_message`を送り、"
                                        "交代していなければ所有世代での失敗の原因を解消してから送り直す"
                                    ),
                                )
                            ) from error
                        raise delivery_class.mark(
                            ActionableError(
                                Check.OWNER.explain(
                                    f"session {identifier}の所有世代からの移譲を確認できず、新しい入力は未配送: "
                                    f"owner_generation={owner['generation']}; error={type(error).__name__}: {error}"
                                ),
                                next_action=(
                                    "showで状態と所有世代を確認してから同じ入力を送り直す。"
                                    "同じ失敗が続く場合は、errorが示す所有世代での失敗の原因を解消してから送り直す"
                                ),
                            ),
                            delivery_class.RESENDABLE,
                        ) from error
                    if not moved.get("moved"):
                        if params.name == "send_message":
                            raise await self._undelivered_send_error(
                                parent,
                                origin,
                                manager,
                                identifier,
                                owner_verified=True,
                                failure_reason="移譲可能な終了境界を待っているか移譲対象外のため、追送は未配送です",
                                fallback_next_action=(
                                    f"`show`に {identifier} を指定して状態と引き継ぎの有無"
                                    "（`handoff_successor`・`handoff_request_id`）または`list`を確認し、"
                                    "後任が確定していれば後任へ`send_message`を送り、"
                                    "交代しておらず実行中なら現在の処理の終了後に同じ入力を送る"
                                ),
                            )
                        raise delivery_class.mark(
                            ActionableError(
                                Check.OWNER.explain("移譲可能な終了境界を待っています。新しい入力は未配送です"),
                                next_action="showで状態を確認し、現在の処理の終了後に同じ入力を送る",
                            ),
                            delivery_class.RESENDABLE,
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
                # pyfltr: allow-comment 巡回が予約した所有確認に合流する。照会自身は再試行を増やさない。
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
                # pyfltr: allow-comment 先行の追送を待つと、停止の上限が受付前の待機だけで尽きる。
                raise ActionableError(
                    Check.OWNER.explain("同じsessionへの先行要求が受付中のため停止要求は未配送です"),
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
                if isinstance(predecessor, str) and (existing := origin.handoff_successors.get(predecessor)) is not None:
                    async with ownership.operation_lock(state_root, predecessor):
                        await self._require_handoff_owner(state_root, predecessor, parent, launcher, origin.started_children)
                        raise handoff_completed_error(predecessor, existing)
                if isinstance(identifier, str):
                    if identifier in self._pending_restores or identifier in self._uncertain:
                        if params.name == "send_message":
                            local_owned = (
                                identifier in manager.sessions
                                or (
                                    isinstance(expired := getattr(manager, "expired_sessions", None), Mapping)
                                    and identifier in expired
                                )
                                or (
                                    isinstance(stopped := getattr(manager, "stopped_sessions", None), Mapping)
                                    and identifier in stopped
                                )
                            )
                            raise await self._undelivered_send_error(
                                parent,
                                origin,
                                manager,
                                identifier,
                                owner_verified=local_owned,
                                failure_reason=f"session {identifier}の所有を確認できず、追送は未配送です",
                                fallback_next_action=(
                                    f"`show`に {identifier} を指定して状態・所有世代と引き継ぎの有無"
                                    "（`handoff_successor`・`handoff_request_id`）を確認し、"
                                    "後任が確定していれば後任へ`send_message`を送り、"
                                    "交代していなければ管理サービスの登録簿で所有世代を確認して通信の復旧後に再照会する"
                                ),
                            )
                        raise delivery_class.mark(
                            ActionableError(
                                Check.OWNER.explain(f"session {identifier}の所有を確認できず、要求は未配送です"),
                                next_action="管理サービスの登録簿で所有世代を確認し、通信の復旧後に再照会する",
                            ),
                            delivery_class.RESENDABLE,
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
                            raise delivery_class.mark(
                                ActionableError(
                                    "所有managerの子sessionに絶対cwdの記録がなく、追送は未配送です",
                                    next_action="所有managerの起動記録でcwdを確認し、確認できるまで追送しない",
                                ),
                                delivery_class.RESENDABLE,
                            )
                        inherited_launcher = inherited_owner.manager.launcher_session_id()
                        if (
                            inherited_launcher is None
                            or self.managers.conversations.get(inherited_launcher) is not inherited_owner
                        ):
                            raise delivery_class.mark(
                                ActionableError(
                                    Check.OWNER.explain("引き継いだ子の所有会話を確認できず、操作は未実行です"),
                                    next_action=(
                                        "未回収の子はcollect_handoffで回収する。応答欠落時は同じ collection_seq で取り直す"
                                    ),
                                ),
                                delivery_class.RESENDABLE,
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

                    handoff_record: service_types.StartRecord | None = None
                    handoff_claimed = False
                    handoff_finished = False

                    async def reserve_handoff(cwd: str) -> None:
                        nonlocal handoff_record, handoff_claimed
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
                                    Check.OWNER.explain(f"前任 {predecessor} の後任を別の要求が起動中です"),
                                    next_action="同じ前任から重ねて起動しない。`show`で前任を照会し、後任の確定を待つ",
                                )
                            handoff_claimed = claim == "claimed"
                            retry = arguments.get("handoff_retry_failed")
                            try:
                                handoff_record = await self.start_requests.reserve_handoff(
                                    parent, predecessor, cwd, retry_failed=retry if isinstance(retry, str) else None
                                )
                            except BaseException:
                                if handoff_claimed:
                                    handoff_claimed = False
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
                        await self.start_requests.update_handoff(predecessor, handoff_record)

                    async def finish_handoff(response: manager_types.HandoffOutcome) -> None:
                        nonlocal handoff_finished, handoff_record
                        assert isinstance(predecessor, str) and handoff_record
                        published = response if manager_types.published(response) else None
                        if published is not None or response["status"] == "failed":
                            await run_file_operation(
                                session_registry.finish_handoff,
                                predecessor,
                                published["session_id"] if published is not None else None,
                                state_root=state_root,
                            )
                            handoff_finished = True
                        if published is not None:
                            successor = published["session_id"]
                            origin.started_children.add(successor)
                            self.managers.publish_handoff_children(origin, predecessor, successor, prepared)
                            result_data: service_types.StartResult = {
                                **cast("service_types.StartResult", public_start_response(response)),
                                "cwd": published["cwd"],
                                "model_type": published["model_type"],
                            }
                            handoff_record = service_types.started(handoff_record, result_data)
                        elif response["status"] == "failed":
                            handoff_record = service_types.failed(handoff_record, handoff_failure_diagnostics(response))
                        else:
                            return
                        handoff_record.pop("candidate", None)
                        await self.start_requests.update_handoff(predecessor, handoff_record)

                    resolved_documents: list[pathlib.Path] = []
                    start_outcome: object = None
                    try:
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
                            start_outcome = result
                        if params.name in {"show", "send_message"} and manager is not caller_manager:
                            result = _with_caller_root(result, caller_manager)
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
                                    handoff_finished = True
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
                    except BaseException as error:
                        start_outcome = error
                        raise
                    finally:
                        if handoff_record and isinstance(predecessor, str) and handoff_record["state"] == "pending":
                            settled = settle_failure(handoff_record, start_outcome)
                            handoff_record = settled if settled is not None else service_types.unknown(handoff_record)
                            await self.start_requests.update_handoff(predecessor, handoff_record)
                        if handoff_claimed and not handoff_finished and isinstance(predecessor, str):
                            await run_file_operation(session_registry.finish_handoff, predecessor, None, state_root=state_root)

    async def _adopted(
        self, params: CallToolRequestParams, manager: AgentsServerManager, parent: str, transfer: ownership.Transfer | None
    ) -> CallToolRequestParams | None:
        """終わった担当への追送と交代なら、会話をrunnerの担当に取り込み、宛先を替えた依頼を返す。  pyfltr: allow-comment"""
        name = {"send_message": "session_id", "start": "handoff_from"}.get(params.name)
        arguments = params.arguments or {}
        target = None if name is None else arguments.get(name)
        if (
            name is None
            or not isinstance(target, str)
            or agents_db.is_agent_id(target)
            or not session_launchers.valid_launcher(target)
            # 前任ごとの記録で成否を返す非同期の交代は、今の側の経路のまま進める。  # pyfltr: allow-comment
            or target in self.start_requests.reserving
        ):
            return None
        root = self.directory.parent.parent
        if not await run_file_operation(adoption.ready, target, root):
            return None
        owner = (
            transfer.owner
            if transfer is not None
            else await run_file_operation(session_launchers.launcher_of, target, state_root=root)
        )
        launcher = await run_file_operation(manager.launcher_session_id)
        if not any([await self.start_requests.same_owner(owner, caller) for caller in {parent, launcher}]):
            return None
        agent_id = await runner_client.adopt(manager, target, only_side=False)
        return None if agent_id is None else params.model_copy(update={"arguments": {**arguments, name: agent_id}})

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
        allowed = await self._has_handoff_owner_access(state_root, predecessor, parent, launcher, started_children)
        if not allowed:
            raise ActionableError(
                Check.OWNER.explain(
                    "現在の所有者と一致せず、引き継ぎは未受付です"
                    if current is not None
                    else "前任を起動した会話と一致せず、引き継ぎは未受付です"
                ),
                next_action="所有会話から起動するか、移譲できる場合はtransfer_ownershipで引き取ってから試す",
            )

    async def _start_detached(self, request: CallToolRequestParams) -> Any:
        caller = runtime_environment.current()
        assert caller is not None
        with runtime_environment.bind(dataclasses.replace(caller, connection_id=None)):
            return await self.call_tool(None, request)
