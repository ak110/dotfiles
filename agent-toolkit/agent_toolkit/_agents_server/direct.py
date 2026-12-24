"""MCPのツールと`atk agents`の操作を、呼び出されたプロセスの中で実行する。  pyfltr: allow-comment

担当の状態は担当のDBにあり、このプロセスは呼出元の会話を見分けるだけで、担当も担当のCLIも持たない。
更新の前から動いている管理サービスの担当は、終わっていれば取り込み、動いていればその管理サービスへ操作を渡す。
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import functools
import json
import os
import pathlib
import uuid
from collections.abc import Callable, Mapping
from typing import Any, cast

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolRequestParams, CallToolResult, InputRequiredResult, TextContent

from agent_toolkit._agents_server import (
    adoption,
    caller_identity,
    delegation_ownership,
    delivery_uncertainty,
    direct_context,
    legacy_service,
    managed_interrupt,
    manager_types,
    mcp_tools,
    runner_client,
    service_rpc,
    service_transport,
    session_listing,
    session_views,
    shared_roots,
    state,
)
from agent_toolkit._agents_server.caller_conversation import CallerConversation
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.launch_requests import resolve_task_document_path
from agent_toolkit._agents_server.service_handoff import ServiceHandoff
from agent_toolkit._agents_server.service_start_requests import StartRequests, note_start_result
from agent_toolkit._common import (
    agents_db,
    agents_server_tools,
    connection_limit,
    delivery_class,
    runtime_environment,
    session_launchers,
    session_registry,
    state_paths,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check


async def _ask(tool: str, arguments: Mapping[str, Any], request: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(request)
    except service_rpc.RequestNotSentError as error:
        raise service_rpc.unsent_call(tool, error) from error
    except (OSError, EOFError, RuntimeError, TimeoutError) as error:
        raise ActionableError(
            f"{tool}の成否を確定できません: {type(error).__name__}: {error}",
            next_action=delivery_uncertainty.send_message_uncertain_action(
                arguments.get("delivery_id"), arguments.get("session_id")
            )
            if tool == "send_message"
            else "同じ操作を直ちに再発行せず、`atk agents list`と`atk agents show <session_id>`で状態を確かめる",
        ) from error


async def _interrupt_managed(arguments: dict[str, Any], environment: Mapping[str, str]) -> CallToolResult | None:
    """対話の会話からの、process-loopの古い側の担当の中断。当たらなければNoneを返す。  pyfltr: allow-comment

    呼出元の会話を基準にすると断られ、Antigravityの会話は状態の置き場所も決まらないため、会話を作る前に行う。
    """
    timeout = arguments.get("timeout", state.DEFAULT_KILL_TIMEOUT)
    if not isinstance(timeout, int | float) or isinstance(timeout, bool):
        return None
    if (owner := await asyncio.to_thread(managed_interrupt.target, arguments, environment)) is None:
        return None
    payload = {"session_id": arguments["session_id"], "timeout": timeout}
    limit = max(legacy_service.RESPONSE_SECONDS, float(timeout) + 60)
    request = functools.partial(service_rpc.request_sync, owner, managed_interrupt.OPERATION, payload, timeout=limit)
    return CallToolResult.model_validate(await _ask("kill", arguments, request))


class Conversation:
    """操作を頼んだ会話と、その会話が見てよい古い側の担当。  pyfltr: allow-comment"""

    def __init__(self, identifier: str, caller: CallerConversation, requests: StartRequests) -> None:
        self.identifier = identifier
        self.caller = caller
        self.requests = requests
        self.last_start_rejection: bytes | None = None

    async def _owns(self, session_id: str) -> bool:
        transfer = await run_file_operation(delegation_ownership.lookup, session_id)
        owner = transfer.owner if transfer else await run_file_operation(session_launchers.launcher_of, session_id)
        launcher = await run_file_operation(self.caller.launcher_session_id)
        return any([await self.requests.same_owner(owner, caller) for caller in {self.identifier, launcher}])

    async def adopt(self, session_id: str) -> str | None:
        """古い側で終わった担当を取り込み、担当のIDを返す。取り込めない時はNoneを返す。  pyfltr: allow-comment"""
        if (
            not session_launchers.valid_launcher(session_id)
            or not await run_file_operation(adoption.ready, session_id)
            or not await self._owns(session_id)
        ):
            return None
        return await runner_client.adopt(self.caller, session_id)

    async def start(self, mode: str, prompt: str, cwd: str, **options: Any) -> manager_types.Started:
        return await runner_client.start(self.caller, mode, prompt, cwd, **options)

    async def forward(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """動いている古い管理サービスへ操作を渡し、その応答を返す。  pyfltr: allow-comment"""
        caller = runtime_environment.current()
        assert caller is not None
        given = {key: value for key, value in arguments.items() if value is not None}
        launch = given.get("arguments")
        session_id = launch.get("handoff_from") if isinstance(launch, dict) else given.get("session_id")
        found = await asyncio.to_thread(legacy_service.targets, caller, session_id)
        if not found:
            raise await self._unreachable(tool, given)
        result = await _ask(tool, given, functools.partial(legacy_service.call, caller, found, tool, given))
        text = "\n".join(item["text"] for item in result.get("content", ()) if item.get("type") == "text")
        if result.get("isError"):
            raise ToolError(text)
        value = result.get("structuredContent")
        return value if isinstance(value, dict) else json.loads(text)

    async def _unreachable(self, tool: str, arguments: Mapping[str, Any]) -> ActionableError:
        session_id = arguments.get("session_id") or arguments.get("handoff_from")
        record = (
            await run_file_operation(session_registry.resolve, session_id)
            if session_launchers.valid_launcher(session_id)
            else None
        )
        if record is None or record.state is session_registry.Resolution.MISSING:
            error = runner_client.unknown(str(session_id))
        else:
            error = ActionableError(
                Check.OWNER.explain(
                    f"{session_id}は更新の前に始めた担当で、担当を持っていた管理サービスが動いていないため、{tool}を実行していません"
                ),
                next_action=(
                    "`atk agents wait`で残っている結果を受け取ってから、同じ操作をもう一度試す。"
                    "それでも続けられない時は、`atk agents show <session_id>`の内容を書いて新しい担当を起動する"
                ),
            )
        return delivery_class.mark(error, delivery_class.REJECTED) if tool == "send_message" else error

    async def kill(self, session_id: str, timeout: float, *, stop: bool, force: bool) -> dict[str, Any]:
        return await self.forward(
            "kill", {"session_id": session_id, "timeout": timeout, "stop": stop or None, "force": force or None}
        )

    async def release(self, session_id: str) -> dict[str, Any]:
        """終わった古い側の担当を破棄する。担当を持つ管理サービスがいなければ、登録だけを閉じる。  pyfltr: allow-comment"""
        caller = runtime_environment.current()
        assert caller is not None
        if await asyncio.to_thread(legacy_service.targets, caller, session_id):
            return await self.forward("stop", {"session_id": session_id})
        if not session_launchers.valid_launcher(session_id) or not await self._owns(session_id):
            raise await self._unreachable("stop", {"session_id": session_id})
        record = await run_file_operation(session_registry.resolve, session_id)
        if record.phase not in session_registry.END_PHASES | session_registry.RELEASED_PHASES or not (
            await run_file_operation(adoption.released, session_id, record)
        ):
            raise await self._unreachable("stop", {"session_id": session_id})
        return {}

    async def transfer(self, predecessor: str | None, session_id: str | None, *, inspect: bool = False) -> dict[str, Any]:
        handoff = ServiceHandoff(self.requests.directory.parent, self.requests)
        target = None if session_id is None else await run_file_operation(agents_db.seat, session_id) or session_id
        previous = predecessor
        if previous is None and target is not None and agents_db.is_agent_id(target):
            previous = await run_file_operation(session_launchers.launcher_of, target)
            if previous is None:
                raise runner_client.unknown(target)
        own = runtime_environment.environment().get(agents_db.AGENT_ENV)
        if own is not None and previous is not None and await run_file_operation(agents_db.seat, previous) == own:
            # 同じ担当のまま会話が替わった後任で、子は既に自分に属す。  # pyfltr: allow-comment
            return {"sessions": [], "skipped": [{"session_id": target, "reason": "自分が起動した子"}]}
        response: dict[str, Any] = {"sessions": [], "skipped": []}
        if not agents_db.is_agent_id(target):
            response = dict(
                await handoff._handoff_sessions(
                    self.identifier, self.caller, predecessor=predecessor, identifier=session_id, inspect=inspect
                )
            )
            if session_id is not None or previous is None:
                return response
        assert previous is not None
        await self._take_over_agents(handoff, previous, target, response, inspect=inspect)
        return response

    async def _take_over_agents(
        self, handoff: ServiceHandoff, previous: str, target: str | None, response: dict[str, Any], *, inspect: bool
    ) -> None:
        """前任の会話が起動したrunnerの担当を引き取り、応答へ足す。  pyfltr: allow-comment"""
        place = await run_file_operation(runner_client._place, self.caller, runtime_environment.environment())
        assert place is not None
        owner = place.launcher or self.identifier
        if previous == owner:
            response["skipped"].append({"session_id": target, "reason": "自分が起動した子"})
            return
        predecessors = await handoff._predecessors(owner, previous)

        def move() -> list[str] | None:
            if not agents_db.exists():
                return []
            with agents_db.connect() as connection:
                if inspect:
                    found = agents_db.launched_by(connection, predecessors, target, successor=place.parent_id)
                    return [row["id"] for row in found]
                return agents_db.take_over(
                    connection,
                    predecessors,
                    target,
                    owner_root=place.owner_root,
                    owner_writer=place.owner_writer,
                    launcher=place.launcher,
                    parent_id=place.parent_id,
                )

        if (taken := await run_file_operation(move)) is None:
            raise handoff.running(previous)
        response["sessions"] += [{"session_id": agent_id, "owner": previous if inspect else owner} for agent_id in taken]
        if target is not None and not taken:
            response["skipped"].append({"session_id": target, "reason": "前任が起動した担当ではない"})

    async def listing(self, include_terminated: bool) -> dict[str, Any]:
        environment = runtime_environment.environment()

        def read() -> dict[str, Any]:
            viewer = session_views.viewer(environment)
            return session_views.listing(*session_views.groups(viewer, human=False, include_terminated=include_terminated))

        response = await run_file_operation(read)
        response["root_session_id"] = self.caller.root_session_id
        session_listing.add_activity_summary(response, session_listing.activity_summary(response["sessions"]))
        return response

    async def show(self, session_id: str, delivery_id: str | None, *, verbose: bool = False) -> dict[str, Any]:
        del verbose
        environment = runtime_environment.environment()
        details = await run_file_operation(
            lambda: session_views.details(session_views.viewer(environment), session_id, delivery_id=delivery_id)
        )
        if successor := await run_file_operation(session_registry.handoff_successor, session_id):
            details["handoff_successor"] = successor
        return details

    async def request(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        """起動の受付と照会を、受付の記録と担当のDBから答える。  pyfltr: allow-comment"""
        launch = arguments.get("arguments")
        predecessor = launch.get("handoff_from") if isinstance(launch, dict) else None
        if name == "start_submit" and isinstance(predecessor, str) and not agents_db.is_agent_id(predecessor):
            request_id = arguments.get("request_id")
            by_predecessor = isinstance(request_id, str) and request_id.startswith("handoff-")
            adopted = None if by_predecessor else agents_db.seat(predecessor) or await self.adopt(predecessor)
            if adopted is None:
                # 前任ごとの記録で成否を答える交代は、その記録を書く古い側だけが行える。  # pyfltr: allow-comment
                value = await self.forward(name, arguments)
                return CallToolResult(
                    content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))], structured_content=value
                )
            arguments = {**arguments, "arguments": {**cast("dict[str, Any]", launch), "handoff_from": adopted}}
        return await self.requests.call(
            self.identifier,
            CallToolRequestParams(name=name, arguments=arguments),
            _START.get(),
            handoff_owners=self._handoff_owners,
        )

    async def _handoff_owners(self, predecessor: str) -> set[str]:
        transfer = await run_file_operation(delegation_ownership.lookup, predecessor)
        launcher = await run_file_operation(self.caller.launcher_session_id)
        return {value for value in (self.identifier, launcher, None if transfer is None else transfer.owner) if value}


_START: contextvars.ContextVar[Any] = contextvars.ContextVar("agents_direct_start")


class Tools:
    """1つのMCP接続か1回のCLIの間、ツールを実行する。Codexは1つの接続で複数の会話から呼ぶ。  pyfltr: allow-comment"""

    def __init__(self, caller: runtime_environment.CallerContext) -> None:
        self._caller = caller
        self._conversations: dict[str, Conversation] = {}
        self._fallback = shared_roots.create_process_root_identity().root_session_id
        self._requests: StartRequests | None = None

    def _start_requests(self) -> StartRequests:
        if self._requests is None:
            # 更新をまたぐ要求も同じ記録から答えるため、管理サービスと同じ場所に置く。  # pyfltr: allow-comment
            process = service_transport.process_identity(os.getpid())
            self._requests = StartRequests(legacy_service.directory(self._caller), process)
        return self._requests

    async def _conversation(self, identifier: str, env: dict[str, str], native_codex: bool) -> Conversation:
        if (found := self._conversations.get(identifier)) is not None:
            return found
        identity = await run_file_operation(caller_identity.status_identity, identifier, env, native_codex)
        if not identifier.startswith(shared_roots.PROCESS_ROOT_PREFIX):
            await run_file_operation(shared_roots.write_root_alias, identifier, identity.root_session_id)
        return self._conversations.setdefault(
            identifier, Conversation(identifier, CallerConversation(identity, env), self._start_requests())
        )

    async def call(self, _context: Any, params: CallToolRequestParams) -> CallToolResult | InputRequiredResult:
        try:
            return await self._call(params)
        except ActionableError as error:
            return rejection(params, error)

    async def _call(self, params: CallToolRequestParams) -> CallToolResult | InputRequiredResult:
        caller = runtime_environment.current() or self._caller
        identifier, env, native_codex = caller_identity.resolve(caller, params)
        identifier = identifier or caller.connection_id or self._fallback
        if params.name in {"start_submit", "start_status"} and identifier == self._fallback:
            raise ActionableError(
                "再接続で照合できる呼出元の会話IDがありません",
                next_action="MCP接続元の会話IDを確認する。会話IDを提供できないホストは同期のstartを使う",
            )
        env = await run_file_operation(connection_limit.bind_session, identifier, env, state_paths.state_dir())
        with runtime_environment.bind(dataclasses.replace(caller, environment=env)):
            params = await run_file_operation(to_agent, params)
            if params.name == "kill" and (ended := await _interrupt_managed(params.arguments or {}, env)) is not None:
                return ended
            conversation = await self._conversation(identifier, env, native_codex)
            with (
                direct_context.CURRENT.set(conversation),
                _START.set(self._start_detached),
                mcp_tools.CALLER.set(conversation.caller),
            ):
                if params.name in {"start_submit", "start_status"}:
                    # 受付の応答は状態ごとに形が違うため、ツールの定義を通さずに返す。  # pyfltr: allow-comment
                    return await conversation.request(params.name, params.arguments or {})
                result = await mcp_tools.mcp._call_registered_tool(None, params)
            if params.name == "start" and isinstance(result, CallToolResult):
                return self._note_start(conversation, params.arguments or {}, result)
            return result

    @staticmethod
    def _note_start(conversation: Conversation, arguments: dict[str, Any], result: CallToolResult) -> CallToolResult:
        role = None
        name = agents_server_tools.canonical_arguments(arguments).get("subagent_md_path")
        if isinstance(name, str) and result.is_error:
            try:
                role = resolve_task_document_path(name).resolve()
            except OSError, ValueError, ActionableError:
                role = None
        conversation.last_start_rejection, result = note_start_result(
            conversation.last_start_rejection, arguments, result, resolved_role=role
        )
        return result

    async def _start_detached(self, params: CallToolRequestParams) -> Any:
        caller = runtime_environment.current()
        assert caller is not None
        with runtime_environment.bind(dataclasses.replace(caller, connection_id=None)):
            return await self.call(None, params)

    async def close(self) -> None:
        if self._requests is not None:
            await self._requests.close()


def new_connection_id() -> str:
    return "mcp-" + uuid.uuid4().hex


def rejection(params: CallToolRequestParams, error: ActionableError) -> CallToolResult:
    """配送前に断った`send_message`の拒否文へ、拒否を作った箇所が付けた配送区分の行を載せる。  pyfltr: allow-comment

    区分の無い拒否は`undetermined`として載せる。ほかの操作の拒否には区分の行を付けない。
    """
    if params.name == "send_message":
        delivery_class.annotate(error)
    return CallToolResult(content=[TextContent(type="text", text=error.message)], is_error=True)


def to_agent(params: CallToolRequestParams, state_root: pathlib.Path | None = None) -> CallToolRequestParams:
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
