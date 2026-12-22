from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import errno
import functools
import logging
import os
import pathlib
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Generator, Mapping
from multiprocessing import connection
from typing import Any, cast

import anyio
from anyio.abc import ObjectReceiveStream, ObjectSendStream
from mcp.server.lowlevel import Server
from mcp.shared.message import ServerMessageMetadata, SessionMessage
from mcp.types import CallToolRequestParams, CallToolResult, JSONRPCMessage, TextContent
from pydantic import TypeAdapter

from agent_toolkit._agents_server import (
    admission,
    allocation_review,
    host_observation,
    load_breakdown,
    logging_config,
    managed_interrupt,
    mcp_tools,
    mcp_transport,
    plugin_root,
    service_io,
    service_load,
    service_owner_lookup,
    service_rpc,
    service_transport,
    service_types,
    service_wire,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.service_context import ServiceManagers
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_projection import ProjectionHub
from agent_toolkit._agents_server.service_registry import RegistryForwarder
from agent_toolkit._agents_server.service_resources import ResourceBroker, ResourceCallNotStarted
from agent_toolkit._agents_server.session_errors import DelegateBackendError
from agent_toolkit._common import (
    file_lock,
    inherited_venv,
    plugin_root_leases,
    private_directory,
    process_identity,
    registry_forwarding,
    runtime_environment,
    service_alive,
    service_distribution,
    session_registry,
)
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt
from agent_toolkit._common.next_action import with_next_action

# service内の協調役として、既存MCP定義とManagerの内部状態を一体で管理する。
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.service")
_MESSAGE = TypeAdapter(JSONRPCMessage)
_IDLE_SECONDS = 5 * 60
# 終了要求の後、作業を保持しない世代が処理中の接続の応答を待つ上限。  pyfltr: allow-comment
_SHUTDOWN_GRACE_SECONDS = 10.0
_HOLDER_PROBE_SECONDS = 3.0


@dataclasses.dataclass
class _PeerState:
    pending: set = dataclasses.field(default_factory=lambda: {"handshake"})
    sender: _SendStream | None = None
    redirect_supported: bool = False
    redirect_requested: bool = False
    redirect_acknowledged: bool = False


class _ReceiveStream(ObjectReceiveStream[SessionMessage | Exception]):
    def __init__(
        self,
        peer: service_transport.AsyncPeer,
        state: _PeerState,
        acknowledge: Callable[[], Awaitable[None]],
        settle: Callable[[Any], Awaitable[None]],
        workload: service_load.Recorder,
    ) -> None:
        self._peer = peer
        self._state = state
        self._acknowledge = acknowledge
        self._settle = settle
        self._workload = workload
        self._ended = False

    async def receive(self) -> SessionMessage | Exception:
        # pyfltr: allow-comment MCPの受信は終端の後も読み直すため、切替で終えた接続を再び読まない。
        if self._ended:
            raise anyio.EndOfStream
        while True:
            try:
                payload = await self._peer.call(service_transport.receive)
            except EOFError:
                raise anyio.EndOfStream from None
            if service_wire.kind(payload) != service_wire.REDIRECT_ACK_KIND:
                break
            if not self._state.redirect_requested:
                raise ValueError("未要求の接続切替ACKです")
            await self._acknowledge()
            self._state.redirect_acknowledged = True
            if not self._state.pending:
                self._ended = True
                raise anyio.EndOfStream from None
        metadata = None
        if "method" in payload and "id" in payload:
            self._state.pending.add(payload["id"])
            # pyfltr: allow-comment 取り消された要求にSDKは応答を送らず、ハンドラーが終わった時にこの関数を呼ぶ。
            metadata = ServerMessageMetadata(on_request_unanswered=functools.partial(self._settle, payload["id"]))
        message = SessionMessage(_MESSAGE.validate_python(payload), metadata)
        self._workload.ingress_events += 1
        return message

    async def aclose(self) -> None:
        await self._peer.close()


class _SendStream(ObjectSendStream[SessionMessage]):
    def __init__(self, peer: service_transport.AsyncPeer, state: _PeerState) -> None:
        self._peer = peer
        self._lock = asyncio.Lock()
        self._state = state

    async def send(self, item: SessionMessage) -> None:
        async with self._lock:
            payload = item.message.model_dump(by_alias=True, exclude_none=True)
            await self._peer.call(service_transport.send, payload)
            if "method" not in payload and "id" in payload:
                await self._finish(payload["id"])

    async def settle(self, request_id: Any) -> None:
        """応答を送らずに終わった要求を、応答待ちから外す。  pyfltr: allow-comment"""
        async with self._lock:
            await self._finish(request_id)

    async def _finish(self, request_id: Any) -> None:
        self._state.pending.discard(request_id)
        if self._state.redirect_acknowledged and not self._state.pending:
            await self._peer.close()

    async def redirect(self, target: dict) -> None:
        async with self._lock:
            await self._peer.call(service_transport.send, service_wire.redirect(target))

    async def aclose(self) -> None:
        await self._peer.close()


def _caller(payload: Mapping[str, Any], *, allow_detached: bool = False) -> runtime_environment.CallerContext:
    env = payload.get("environment")
    cwd = payload.get("cwd")
    if not isinstance(env, dict) or not all(isinstance(key, str) and isinstance(value, str) for key, value in env.items()):
        raise ValueError("管理サービスへ渡す環境は文字列のmapで指定する")
    if not isinstance(cwd, str):
        raise ValueError("管理サービスへ渡すcwdが不正")
    connection_id = payload.get("connection_id")
    if not isinstance(connection_id, str) and not (allow_detached and connection_id is None):
        raise ValueError("管理サービスの接続識別子が不正")
    settings = payload.get("parent_settings")
    if settings is not None and not isinstance(settings, str):
        raise ValueError("呼出元のsettingsが不正")
    host = payload.get("host_process")
    if host is not None:
        process_identity.ProcessIdentity.parse(host)
    return runtime_environment.CallerContext(
        env,
        pathlib.Path(cwd),
        connection_id=connection_id,
        parent_settings=settings,
        host_process=host,
    )


def _process_name(pid: int) -> str:
    try:
        return pathlib.Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip() or "unknown"
    except OSError:
        return "unknown"


def _handed_over(coordinator: ServiceCoordinator | None, *, shutdown_exit: bool) -> bool:
    """終了時にこの世代を退役と記録してよいか（移す会話が残っていないか）を返す。  pyfltr: allow-comment

    終了要求で抜けた時は実行中の作業が無く、残る会話は担当のturnが終わったものだけで、
    終了時の回収で閉じる（登録簿から再開できる）。移す会話は無いため、置き換えられた世代は退役と記録する。
    2026-12-15、終了要求で会話を残したまま終える経路を足した時に、この判定が会話の回収の前に評価され、
    置き換えられた世代が退役の記録を残さずに終わるおそれがあった。
    """
    return coordinator is None or shutdown_exit or not coordinator.holds_handover()


async def serve_peer(
    peer: connection.Connection,
    directory: pathlib.Path,
    resources: ResourceBroker,
    registry: RegistryForwarder,
    projections: ProjectionHub,
    coordinator: ServiceCoordinator,
    peer_state: _PeerState,
    workload: service_load.Recorder,
    *,
    recovery_only: bool = False,
) -> None:
    owned = service_transport.AsyncPeer(peer, load_breakdown.per_call_counter())
    connection_id = None
    attachment = None
    tracker = None
    try:
        peer_pid = service_transport.authenticate(peer, server=True)
        try:
            payload = await owned.call(service_transport.receive)
        except EOFError:
            _LOG.info("管理サービスの初回要求前に接続が閉じました: peer_pid=%s", peer_pid)
            return
        if load_breakdown.CURRENT.get() is not None:
            request = payload.get("operation") if service_wire.kind(payload) == service_wire.RPC else "session"
            load_breakdown.origin(f"{await run_file_operation(_process_name, peer_pid)}:{request}")
        if recovery_only and (service_wire.kind(payload), payload.get("operation")) != (service_wire.RPC, "recover_owner"):
            return
        if service_wire.kind(payload) == service_wire.RPC:
            workload.ingress_events += 1
            peer_state.pending.discard("handshake")
            peer_state.pending.add("rpc")
            try:
                await _rpc(owned, payload, resources, registry, projections, coordinator)
            finally:
                peer_state.pending.discard("rpc")
            return
        if coordinator.registration_lost():
            # pyfltr: allow-comment 新しい接続だけを閉じる。認証済みの単発操作と既存接続は回収と移譲に使う。
            return
        hello = cast("service_wire.Hello", payload)
        caller = _caller(hello)
        host, settings = await asyncio.to_thread(host_observation.observe_host, peer_pid)
        caller = dataclasses.replace(caller, host_process=host, parent_settings=settings or caller.parent_settings)
        connection_id = caller.connection_id
        if connection_id is not None:
            attachment = coordinator.attach(connection_id)
        peer_state.redirect_supported = hello.get("forwarder_protocol") == service_wire.FORWARDER_PROTOCOL
        caller_directory = await run_file_operation(service_transport.namespace, caller)
        if caller_directory.resolve() != directory.resolve():
            raise PermissionError(Check.OWNER.explain("異なる状態領域の要求を同じ管理サービスへ渡せません"))
        with runtime_environment.bind(caller):
            await owned.call(service_transport.send, service_wire.READY)
            peer_state.pending.discard("handshake")
            peer_state.sender = _SendStream(owned, peer_state)

            async def acknowledge() -> None:
                if connection_id is not None:
                    await coordinator.detach(connection_id, attachment)

            async def call_tool(context: Any, params: CallToolRequestParams) -> Any:
                if params.name == "send_message":
                    _LOG.info("MCP send_messageを管理サービスで受信: connection_id=%s", connection_id)
                try:
                    return await coordinator.call_tool(context, params)
                except Exception as error:  # noqa: BLE001  # MCP境界。失敗をエラー応答へ変換する
                    reason = diagnostic_excerpt(str(error) or type(error).__name__, prefix_chars=logging_config.MESSAGE_LIMIT)
                    _LOG.warning("MCP要求の処理に失敗しました: %s", reason)
                    text = with_next_action(
                        reason,
                        "管理サービスのログと`show`または`list`で状態を確認する。書込は未適用と確認できるまで再送しない",
                    )
                    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)

            mcp = mcp_tools.mcp
            server = Server(
                "agents_server",
                instructions=mcp_tools.instructions_for(caller.environment),
                lifespan=lambda _server: mcp_tools._mcp_lifespan(mcp),
                on_list_tools=mcp._list_registered_tools,
                on_call_tool=call_tool,
            )
            tracker = mcp_transport._InitializationLogTracker(connection_id)
            try:
                await server.run(
                    mcp_transport._InitializationLoggingReceiveStream(
                        _ReceiveStream(owned, peer_state, acknowledge, peer_state.sender.settle, workload), tracker
                    ),
                    mcp_transport._InitializationLoggingSendStream(peer_state.sender, tracker),
                    server.create_initialization_options(),
                )
            finally:
                tracker.transport_closed()
    except Exception as error:
        if tracker is None or not tracker.reported(error):
            _LOG.exception("管理サービスの接続が失敗しました: connection_id=%s", connection_id)
        raise
    finally:
        try:
            if connection_id is not None:
                await coordinator.detach(connection_id, attachment)
        except Exception:
            _LOG.exception("管理サービスの会話切断処理が失敗しました")
            raise
        finally:
            try:
                await owned.close()
                peer_state.pending.clear()
            except Exception:
                _LOG.exception("管理サービスの接続回収が失敗しました")
                raise


async def _rpc(
    peer: service_transport.AsyncPeer,
    payload: service_wire.RpcRequest,
    resources: ResourceBroker,
    registry: RegistryForwarder,
    projections: ProjectionHub,
    coordinator: ServiceCoordinator,
) -> None:
    operations: dict[str, Callable[..., Awaitable[Any]]] = {
        "call": resources.call,
        "transfer": resources.transfer,
        "events": resources.events,
        "acknowledge": resources.acknowledge,
        "release": resources.release,
        "discard": resources.discard,
    }
    watcher: asyncio.Task[None] | None = None
    try:
        operation = payload.get("operation")
        arguments = payload.get("arguments")
        if operation == "ping":
            result = {"generation": resources.origin_generation}
        elif operation == "publish":
            result = await coordinator.publish()
        elif operation == "prepare_update" and isinstance(arguments, dict):
            result = await coordinator.prepare(arguments["token"], arguments["target"])
        elif operation == "abort_update" and isinstance(arguments, dict):
            result = coordinator.abort_update(arguments["token"])
        elif operation == "commit_update" and isinstance(arguments, dict):
            await coordinator.commit_update(arguments["token"], arguments["current"])
            result = None
        elif operation == "move" and isinstance(arguments, dict):
            result = await coordinator.move(arguments["session_id"])
        elif operation == "prepare_move" and isinstance(arguments, dict):
            result = coordinator.prepare_move(arguments)
        elif operation == "move_status" and isinstance(arguments, dict):
            result = coordinator.move_status(arguments["session_id"], arguments["transfer_id"])
        elif operation == "abort_move" and isinstance(arguments, dict):
            result = await coordinator.abort_move(arguments["session_id"], arguments["transfer_id"])
        elif operation == "move_context" and isinstance(arguments, dict):
            await coordinator.accept_context(arguments)
            result = None
        elif operation == "disconnect" and isinstance(arguments, dict):
            await coordinator.disconnect(arguments["connection_id"])
            result = None
        elif operation == "accept" and isinstance(arguments, dict):
            result = await coordinator.accept(arguments)
        elif operation == "force_owned" and isinstance(arguments, dict):
            await coordinator.force_owned(arguments["launcher"], arguments["session_id"], arguments["timeout"])
            result = None
        elif operation == managed_interrupt.OPERATION and isinstance(arguments, dict):
            result = await coordinator.interrupt_managed(arguments["session_id"], arguments["timeout"])
        elif operation == "request_retire":
            result = coordinator.request_retire()
        elif operation == "resource_held" and isinstance(arguments, dict):
            result = coordinator.resource_held(arguments["resource_id"])
        elif operation == "parent_sessions" and isinstance(arguments, dict):
            result = await coordinator.parent_sessions(arguments["parent"], bool(arguments["include_terminated"]))
        elif operation == "ping":
            result = {"generation": coordinator.generation}
        elif operation == "release_unheld" and isinstance(arguments, dict):
            result = await coordinator.release_unheld(arguments["session_id"], arguments["turn_seq"])
        elif operation == "release_terminal" and isinstance(arguments, dict):
            result = await coordinator.release_terminal(arguments["session_id"])
        elif operation == "owns" and isinstance(arguments, dict):
            result = coordinator.owns(arguments["parent"], arguments["session_id"])
        elif operation in {"public_call", "owned_call", "recover_owner"} and isinstance(arguments, dict):
            caller = _caller(arguments["caller"], allow_detached=operation in {"public_call", "recover_owner"})
            caller_directories = [
                directory.resolve() for directory in await run_file_operation(service_transport.namespaces, caller)
            ]
            target_directory = coordinator.directory.resolve()
            if target_directory not in caller_directories:
                raise service_rpc.scope_mismatch(caller_directories[0], target_directory)
            params = CallToolRequestParams.model_validate(arguments["params"])
            with runtime_environment.bind(caller):
                if operation == "owned_call":
                    result = await coordinator.owned_call(arguments["parent"], caller, params)
                elif operation == "recover_owner":
                    result = await coordinator.recover_owner(arguments["parent"], caller, params)
                elif params.name in {"start", "send_message"}:
                    watcher = _watch_caller(peer)
                    result = (await coordinator.call_tool(None, params)).model_dump(by_alias=True, exclude_none=True)
                else:
                    result = (await coordinator.call_tool(None, params)).model_dump(by_alias=True, exclude_none=True)
        elif operation == "projection" and isinstance(arguments, dict):
            result = await projections.apply(arguments)
        elif operation == "registry_mutation" and isinstance(arguments, dict):
            result = await registry.apply(arguments)
        elif operation not in operations or not isinstance(arguments, dict):
            raise ValueError("未対応の管理サービス内部操作")
        else:
            result = await operations[operation](**arguments)
        response: service_wire.RpcReply = {"result": result}
    except ResourceCallNotStarted as error:
        response = {"error": str(error), "category": "not_sent"}
    except service_rpc.RequestNotSentError as error:
        response = {"error": str(error), "category": "not_sent", "next_action": error.next_action}
    except service_rpc.HandoverDeferred as error:
        response = {"error": str(error), "category": "handover_deferred", "next_action": error.next_action}
        if error.abort_acknowledged_for is not None:
            response["abort_acknowledged"] = True
            response["abort_acknowledged_for"] = list(error.abort_acknowledged_for)
    except Exception as error:  # noqa: BLE001  # RPC境界。失敗を応答のerrorへ変換する
        response = {"error": f"{type(error).__name__}: {error}"}
        if isinstance(error, DelegateBackendError) or type(error).__module__.startswith("claude_agent_sdk"):
            response["category"] = "backend"
    # 移譲でevents待機を取り消したconsumerは既に切断している。未ACKのイベントはbrokerが保持する。
    try:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await peer.call(service_transport.send, response)
    finally:
        if watcher is not None:
            # 見張りの取り消しは接続を閉じるため、応答を送った後に行う。  pyfltr: allow-comment
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


def _watch_caller(peer: service_transport.AsyncPeer) -> asyncio.Task[None]:
    """起動か追送の応答を待つ依頼元が接続を閉じたら、起動枠の許可を待つ処理を取り消す事象を設定する。

    依頼元（`atk agents start`・`send-message`）は応答まで何も送らないため、受信は接続の終了で戻る。
    想定外の受信は依頼元が去った証拠にならないので、事象を設定せずに見張りをやめる。
    事象は起動の許可を待つ間だけ見られ、許可の後に始めた起動は依頼元が去っても続ける。  pyfltr: allow-comment
    """
    gone = asyncio.Event()
    admission.CALLER_GONE.set(gone)

    async def watch() -> None:
        with contextlib.suppress(ValueError):
            try:
                await peer.call(service_transport.receive)
            except EOFError, OSError:
                gone.set()

    return asyncio.create_task(watch())


async def run(
    directory: pathlib.Path,
    generation: str,
    *,
    stop: asyncio.Event | None = None,
    shutdown_requested: asyncio.Event | None = None,
    unpublished_grace: float | None = None,
    resources: ResourceBroker | None = None,
) -> None:
    address = service_transport.endpoint(directory, generation)
    directory.mkdir(parents=True, exist_ok=True, mode=private_directory.MODE)
    # 共有起動の診断をsupervisorへ結び付ける。会話や認証の環境は診断へ渡さない。
    environment = {name: os.environ[name] for name in (logging_config.LAUNCH_RECORD_ENV,) if name in os.environ}
    instance = logging_config.start_server_instance(environment=environment, state_root=directory.parent.parent)
    session_registry.set_owner_server_instance(instance.instance_id)
    tasks: set[asyncio.Task[None]] = set()
    peers: set[connection.Connection] = set()
    peer_states: dict[connection.Connection, _PeerState] = {}
    stop = stop or asyncio.Event()
    resources = resources or ResourceBroker(generation, owner_identity=instance.instance_id)
    registry = RegistryForwarder(generation, directory)
    projections = ProjectionHub(generation, directory)

    loop = asyncio.get_running_loop()
    publish_deadline = None if unpublished_grace is None else loop.time() + unpublished_grace
    idle_since: float | None = None
    shutdown_since: float | None = None
    reported_holdings: list[str] = []
    registry_unreadable = False
    idle_exit = contextlib.ExitStack()

    handed_over = True
    shutdown_exit = False
    try:
        process = service_transport.process_identity(os.getpid())
        workload = service_load.Recorder(directory, generation, process)
        with (
            registry_forwarding.bind(registry.forward),
            load_breakdown.CURRENT.set(workload.totals),
            load_breakdown.ThreadSampler(workload.totals),
        ):
            async with ServiceManagers(state_root=directory.parent.parent, projections=projections) as managers:
                mcp_tools._SERVICE_MANAGERS = managers
                coordinator: ServiceCoordinator | None = None
                try:
                    target: service_types.ReadyTarget = {
                        "generation": generation,
                        "endpoint": address,
                        "process": process,
                        "server_instance": instance.instance_id,
                        "root": str(pathlib.Path(__file__).resolve().parents[2]),
                        "epoch": GenerationRegistry(directory).generations().get(generation, {}).get("epoch", 0),
                    }
                    target_data = cast("dict[str, Any]", target)
                    coordinator = ServiceCoordinator(target_data, directory, managers, projections, registry)
                    managers.review_on_start = allocation_review.on_start(coordinator.start_requests, coordinator.call_tool)
                    coordinator.mcp_connections = lambda: sum(1 for state in peer_states.values() if state.sender is not None)

                    async def observe_load(active: int) -> None:
                        await workload.sample(
                            at=loop.time(),
                            wall_time=time.time(),
                            active=active,
                            events=workload.ingress_events + resources.emitted_events,
                        )

                    managers.observe_load = observe_load
                    runtime = coordinator.bind_runtime(service_io.Runtime(generation, target_data, resources))
                    with (
                        service_alive.hold(directory, target["process"]),
                        _listen_or_join(address, generation) as listener,
                        service_io.bind(runtime),
                        contextlib.ExitStack() as owner_discovery,
                    ):
                        owner_socket = service_owner_lookup.socket_path(directory, instance.instance_id)
                        alternate = None
                        try:
                            alternate = owner_discovery.enter_context(service_transport.owner_listener(listener, owner_socket))
                        except OSError:
                            _LOG.warning("所有元の補助接続口を作成できません: %s", owner_socket, exc_info=True)
                        try:
                            owner_discovery.enter_context(service_owner_lookup.advertise(directory, target, alternate))
                        except OSError:
                            _LOG.warning("起動別の所有元を記録できません: %s", instance.instance_id, exc_info=True)
                        coordinator.record_discovery()
                        while not stop.is_set():
                            try:
                                if coordinator.can_retire():
                                    unredirected = [
                                        (peer_state, peer_state.sender)
                                        for peer_state in peer_states.values()
                                        if peer_state.redirect_supported
                                        and peer_state.sender is not None
                                        and not peer_state.redirect_requested
                                    ]
                                    redirect_target = coordinator._current() if unredirected else {}
                                    for peer_state, sender in unredirected:
                                        # pyfltr: allow-comment ACKの受理は要求済みが前提のため送る前に要求済みにし、
                                        # pyfltr: allow-comment 送れなければ次の周回で送り直す。
                                        peer_state.redirect_requested = True
                                        try:
                                            await sender.redirect(redirect_target)
                                        except EOFError:
                                            # pyfltr: allow-comment 終了処理に入った接続は、その回収が状態ごと外す。
                                            _LOG.info("終了処理中の接続へは切替を通知しません")
                                        except OSError:
                                            peer_state.redirect_requested = False
                                            _LOG.warning("接続切替を通知できないため、次の周回で送り直します", exc_info=True)
                                    if (
                                        not any(state.pending for state in peer_states.values())
                                        and all(
                                            state.sender is None or state.redirect_acknowledged
                                            for state in peer_states.values()
                                        )
                                        and coordinator.can_retire()
                                        and coordinator.registry.begin_stop(generation, target["process"])
                                    ):
                                        coordinator.registry.confirm_handover(generation, target["process"])
                                        shutdown_exit = True
                                        stop.set()
                                        break
                                if shutdown_requested is not None and shutdown_requested.is_set():
                                    # pyfltr: allow-comment 取り消せる準備だけを取り消し、作業を保持する間は終了しない。
                                    # pyfltr: allow-comment 作業がなければ、応答のない接続やturnが終わった担当だけの会話が
                                    # pyfltr: allow-comment 残っても終了し、会話は終了時の回収で担当のCLIごと閉じる。
                                    coordinator.cancel_preparations()
                                    held = coordinator.holdings(working_only=True)
                                    if held != reported_holdings:
                                        reported_holdings = held
                                        if held:
                                            _LOG.info("終了要求を受けたが、保持する作業の終了を待つ: %s", "、".join(held))
                                    if not held:
                                        if shutdown_since is None:
                                            shutdown_since = loop.time()
                                        if (
                                            not any(state.pending - {"handshake"} for state in peer_states.values())
                                            or loop.time() - shutdown_since >= _SHUTDOWN_GRACE_SECONDS
                                        ):
                                            # pyfltr: allow-comment 受付先でも終了する。終了後の復元は、残る世代から選ぶ。
                                            coordinator.registry.begin_stop(generation, target["process"])
                                            shutdown_exit = True
                                            break
                                    else:
                                        shutdown_since = None
                                if not peer_states and coordinator.can_shutdown():
                                    if publish_deadline is not None and loop.time() >= publish_deadline:
                                        entry = coordinator.registry.generations().get(generation, {})
                                        if not entry.get("ready") or entry.get("process") != target["process"]:
                                            break
                                        publish_deadline = None
                                    now = loop.time()
                                    if idle_since is None:
                                        idle_since = now
                                    elif coordinator.retire_requested or now - idle_since >= _IDLE_SECONDS:
                                        if _lock_idle_exit(coordinator, idle_exit):
                                            break
                                        idle_since = now
                                else:
                                    idle_since = None
                            except OSError:
                                # pyfltr: allow-comment 登録簿の一時的な読み取りの失敗では止まらず、受付の待機の後に確かめ直す。
                                if not registry_unreadable:
                                    _LOG.warning("受付世代の状態を読めないため、次の周回で確かめ直します", exc_info=True)
                                registry_unreadable = True
                            else:
                                registry_unreadable = False
                            accepting = asyncio.create_task(asyncio.to_thread(service_transport.accept_with_origin, listener))
                            stopping = asyncio.create_task(stop.wait())
                            try:
                                done, _ = await asyncio.wait({accepting, stopping}, return_when=asyncio.FIRST_COMPLETED)
                                if stopping in done:
                                    listener.close()
                                    await asyncio.gather(accepting, return_exceptions=True)
                                    break
                                peer, recovery_only = accepting.result()
                            except TimeoutError:
                                continue
                            except BaseException:
                                listener.close()
                                await asyncio.gather(accepting, return_exceptions=True)
                                raise
                            finally:
                                stopping.cancel()
                                await asyncio.gather(stopping, return_exceptions=True)
                            idle_since = None
                            peers.add(peer)
                            peer_states[peer] = _PeerState()
                            task = asyncio.create_task(
                                serve_peer(
                                    peer,
                                    directory,
                                    resources,
                                    registry,
                                    projections,
                                    coordinator,
                                    peer_states[peer],
                                    workload,
                                    recovery_only=recovery_only,
                                )
                            )
                            tasks.add(task)

                            def completed(finished: asyncio.Task[None], owned: connection.Connection = peer) -> None:
                                peers.discard(owned)
                                peer_states.pop(owned, None)
                                _finished(finished, tasks)

                            task.add_done_callback(completed)
                finally:
                    handed_over = _handed_over(coordinator, shutdown_exit=shutdown_exit)
                    mcp_tools._SERVICE_MANAGERS = None
                    for peer in peers:
                        service_transport.disconnect(peer)
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    if coordinator is not None:
                        await coordinator.start_requests.close()
            # pyfltr: allow-comment 会話の回収の後も残る、終了した担当のCLIの資源を閉じてから終える。
            if shutdown_exit and coordinator is not None:
                await coordinator.release_idle_resources()
    finally:
        with idle_exit:
            try:
                await projections.close()
            finally:
                try:
                    if handed_over:
                        GenerationRegistry(directory).retire(generation, service_transport.process_identity(os.getpid()))
                finally:
                    error = sys.exception()
                    if error is None:
                        _LOG.info("manager closeが完了しました: scope=service")
                    logging_config.record_instance_event(
                        "exited",
                        outcome="normal" if error is None else "exception",
                        exception_type=type(error).__name__ if error is not None else None,
                        message=(
                            diagnostic_excerpt(str(error), prefix_chars=logging_config.MESSAGE_LIMIT)
                            if error is not None
                            else None
                        ),
                    )
                    session_registry.set_owner_server_instance(None)
                    logging_config.end_server_instance()


def _lock_idle_exit(coordinator: ServiceCoordinator, cleanup: contextlib.ExitStack) -> bool:
    # pyfltr: allow-comment 起動・公開と排他し、発見レコードだけを削除して受付世代は次回の起動先に残す。
    with contextlib.ExitStack() as locks:
        for name in ("startup.lock", "publish.lock"):
            try:
                handle = locks.enter_context((coordinator.directory / name).open("a+", encoding="utf-8"))
                file_lock.acquire_lock(handle, blocking=False)
            except OSError:
                return False
        current = coordinator.registry.current()
        if (
            current is not None
            and current["generation"] == coordinator.generation
            and current["process"] == coordinator.target["process"]
        ):
            if coordinator.has_dependent_generation():
                return False
            try:
                root = pathlib.Path(current["root"])
                source = service_distribution.source_root(root)
                # pyfltr: allow-comment 複製元の更新で内容が一致しなくても終了し、次回の起動は複製元から世代を決め直す。
                if (
                    source != root
                    and "-isolated-" not in coordinator.directory.name
                    and service_distribution.isolated_scope(coordinator.directory, source)
                    # pyfltr: allow-comment 公開の記録がない保存先（試行など）では動作中の版も未公開で、守る公開版がない。
                    and not service_distribution.isolated_scope(coordinator.directory, root)
                ):
                    return False
                coordinator.registry.withdraw_idle(current, source)
            except OSError, ValueError, KeyError, TypeError:
                return False
        elif not coordinator.registry.begin_stop(coordinator.generation, coordinator.target["process"]):
            return False
        cleanup.enter_context(locks.pop_all())
        cleanup.callback(coordinator.registry.remove_ready, coordinator.generation, coordinator.target["process"])
        return True


@contextlib.contextmanager
def _listen_or_join(address: str, generation: str) -> Generator[Any]:
    """受付口を開き、同じ世代の受付口を応答する常駐が持つときは、その常駐へ受付を任せて終える。  pyfltr: allow-comment

    受付口の名前は状態ディレクトリと世代から決まるため、同じ世代の常駐が生きていれば同じ名前の受付口を持つ。
    常駐は受付記録から外れても自分で取り戻すため、新しい起動は`AcceptanceHeld`で終わり、起動した側が常駐の記録を待つ。

    2026-12-10、受付を奪われた常駐が受付口を持ったまま、同じ世代の起動15回が`Address already in use`で失敗した。
    """
    with contextlib.ExitStack() as stack:
        try:
            listener = stack.enter_context(service_transport.listen(address))
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            if _responding_generation(address) == generation:
                raise service_transport.AcceptanceHeld(generation) from error
            raise OSError(
                error.errno,
                with_next_action(
                    f"同じ世代の受付口を、応答しない別のプロセスが持っています: generation={generation}",
                    "`ss -xlp`で受付口（`@agent-toolkit-`で始まる名前）を持つプロセスを確かめて終了し、再接続する",
                ),
            ) from error
        yield listener


def _responding_generation(address: str) -> str | None:
    try:
        with connection.Client(address, family="AF_UNIX", authkey=None) as peer:
            service_transport.authenticate(peer, server=False)
            service_transport.send(peer, service_wire.rpc_request("ping", {}))
            if not peer.poll(_HOLDER_PROBE_SECONDS):
                return None
            response = service_transport.receive(peer)
    except OSError, EOFError, ValueError:
        return None
    result = response.get("result")
    return result.get("generation") if isinstance(result, dict) else None


def _finished(task: asyncio.Task[None], tasks: set[asyncio.Task[None]]) -> None:
    tasks.discard(task)
    if not task.cancelled():
        task.exception()


def main() -> int:
    """内部起動の状態領域・世代だけを受け取り、設定や認証値を保存しない。"""
    if len(sys.argv) != 3:
        raise ValueError(Check.MISTAKE.explain("管理サービスの内部起動には状態領域と世代が必要"))
    directory = pathlib.Path(sys.argv[1])
    generation = sys.argv[2]
    if not directory.is_absolute() or directory.parent.name != "services":
        raise ValueError(Check.MISTAKE.explain("管理サービスには絶対パスの状態領域が必要"))

    root = pathlib.Path(__file__).resolve().parents[2]
    if (root.parent / ".agent-toolkit-plugin-root.json").is_file():
        with plugin_root_leases.plugin_root_lock(root.parent):
            plugin_root_leases.register_plugin_root_use(root.parent)
    logging_config.configure_logging(state_root=directory.parent.parent)
    plugin_root.retain_existing_copies()
    # 委譲先のSDKとApp Serverは本プロセスの環境を継承し、キーの削除を表現できない。
    # 起動層が設定した共有依存環境やコード配置の値を、委譲先へ渡る前に呼出元の値へ戻す。
    inherited_venv.strip_inherited_venv(os.environ)

    async def execute() -> None:
        shutdown_requested = asyncio.Event()
        loop = asyncio.get_running_loop()
        previous = signal.signal(signal.SIGTERM, lambda *_args: loop.call_soon_threadsafe(shutdown_requested.set))
        restore_recording = logging_config.install_signal_recording()
        try:
            await run(
                directory,
                generation,
                shutdown_requested=shutdown_requested,
                unpublished_grace=35.0 if os.environ.get(service_transport.AUTO_PUBLISH_ENV) == "1" else None,
            )
        finally:
            restore_recording()
            signal.signal(signal.SIGTERM, previous)

    try:
        asyncio.run(execute())
    except service_transport.AcceptanceHeld as held:
        _LOG.warning("同じ世代の受付口を応答する常駐が持つため、起動せずに受付を任せます: generation=%s", held.generation)
        return service_transport.ACCEPTANCE_HELD_EXIT
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
