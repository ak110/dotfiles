from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import functools
import os
import pathlib
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from typing import Any, cast

from agent_toolkit._agents_server import (
    adoption,
    agent_operations,
    caller_identity,
    delegation_ownership,
    delivery_uncertainty,
    direct_context,
    legacy_service,
    managed_interrupt,
    manager_types,
    runner_client,
    service_rpc,
    service_transport,
    session_views,
    shared_roots,
    state,
)
from agent_toolkit._agents_server.caller_conversation import CallerConversation
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.operation_results import OperationRequest, OperationResult, OperationText
from agent_toolkit._agents_server.service_handoff import ServiceHandoff
from agent_toolkit._agents_server.service_start_requests import StartRequests
from agent_toolkit._common import (
    agents_db,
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


async def _interrupt_managed(arguments: Mapping[str, Any], environment: Mapping[str, str]) -> OperationResult | None:
    timeout = arguments.get("timeout", state.DEFAULT_KILL_TIMEOUT)
    if not isinstance(timeout, int | float) or isinstance(timeout, bool):
        return None
    if (owner := await asyncio.to_thread(managed_interrupt.target, dict(arguments), environment)) is None:
        return None
    payload = {"session_id": arguments["session_id"], "timeout": timeout}
    limit = max(legacy_service.RESPONSE_SECONDS, float(timeout) + 60)
    request = functools.partial(service_rpc.request_sync, owner, managed_interrupt.OPERATION, payload, timeout=limit)
    return OperationResult.from_old_service(await _ask("kill", arguments, request))


class Conversation:
    def __init__(self, identifier: str, caller: CallerConversation, requests: StartRequests) -> None:
        self.identifier = identifier
        self.caller = caller
        self.requests = requests

    async def _owns(self, session_id: str) -> bool:
        transfer = await run_file_operation(delegation_ownership.lookup, session_id)
        owner = transfer.owner if transfer else await run_file_operation(session_launchers.launcher_of, session_id)
        launcher = await run_file_operation(self.caller.launcher_session_id)
        return any([await self.requests.same_owner(owner, caller) for caller in {self.identifier, launcher}])

    async def adopt(self, session_id: str) -> str | None:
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
        caller = runtime_environment.current()
        assert caller is not None
        given = {key: value for key, value in arguments.items() if value is not None}
        launch = given.get("arguments")
        session_id = launch.get("handoff_from") if isinstance(launch, dict) else given.get("session_id")
        found = await asyncio.to_thread(legacy_service.targets, caller, session_id)
        if not found:
            raise await self._unreachable(tool, given)
        result = await _ask(tool, given, functools.partial(legacy_service.call, caller, found, tool, given))
        answer = OperationResult.from_old_service(result)
        if answer.error is not None:
            raise OperationText(answer.error)
        assert answer.value is not None
        return answer.value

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

    async def transfer(self, predecessor: str | None, session_id: str | None) -> dict[str, Any]:
        handoff = ServiceHandoff(self.requests.directory.parent, self.requests)
        target = None if session_id is None else await run_file_operation(agents_db.seat, session_id) or session_id
        previous = predecessor
        if previous is None and target is not None and agents_db.is_agent_id(target):
            previous = await run_file_operation(session_launchers.launcher_of, target)
            if previous is None:
                raise runner_client.unknown(target)
        own = runtime_environment.environment().get(agents_db.AGENT_ENV)
        if own is not None and previous is not None and await run_file_operation(agents_db.seat, previous) == own:
            return {"sessions": [], "skipped": [{"session_id": target, "reason": "自分が起動した子"}]}
        response: dict[str, Any] = {"sessions": [], "skipped": []}
        if not agents_db.is_agent_id(target):
            response = dict(
                await handoff._handoff_sessions(self.identifier, self.caller, predecessor=predecessor, identifier=session_id)
            )
            if session_id is not None or previous is None:
                return response
        assert previous is not None
        await self._take_over_agents(handoff, previous, target, response)
        return response

    async def _take_over_agents(
        self, handoff: ServiceHandoff, previous: str, target: str | None, response: dict[str, Any]
    ) -> None:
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
        response["sessions"] += [{"session_id": agent_id, "owner": owner} for agent_id in taken]
        if target is not None and not taken:
            response["skipped"].append({"session_id": target, "reason": "前任が起動した担当ではない"})

    async def listing(self, include_terminated: bool) -> dict[str, Any]:
        environment = runtime_environment.environment()

        def read() -> dict[str, Any]:
            viewer = session_views.viewer(environment)
            return session_views.listing(session_views.groups(viewer, human=False, include_terminated=include_terminated))

        return await run_file_operation(read)

    async def request(self, name: str, arguments: Mapping[str, Any]) -> OperationResult:
        launch = arguments.get("arguments")
        predecessor = launch.get("handoff_from") if isinstance(launch, dict) else None
        if name == "start_submit" and isinstance(predecessor, str) and not agents_db.is_agent_id(predecessor):
            request_id = arguments.get("request_id")
            by_predecessor = isinstance(request_id, str) and request_id.startswith("handoff-")
            adopted = None if by_predecessor else agents_db.seat(predecessor) or await self.adopt(predecessor)
            if adopted is None:
                return OperationResult(await self.forward(name, arguments))
            arguments = {**arguments, "arguments": {**cast("dict[str, Any]", launch), "handoff_from": adopted}}
        return await self.requests.call(
            self.identifier,
            OperationRequest(name, arguments),
            _START.get(),
            handoff_owners=self._handoff_owners,
        )

    async def _handoff_owners(self, predecessor: str) -> set[str]:
        transfer = await run_file_operation(delegation_ownership.lookup, predecessor)
        launcher = await run_file_operation(self.caller.launcher_session_id)
        return {value for value in (self.identifier, launcher, None if transfer is None else transfer.owner) if value}


_START: contextvars.ContextVar[Any] = contextvars.ContextVar("agents_direct_start")


class Conversations:
    """1つの呼び出し元から来る操作を、頼んだ会話ごとに分ける。Codexは1つの接続で複数の会話の操作を送る。
    pyfltr: allow-comment(外部制約)
    """

    def __init__(self, caller: runtime_environment.CallerContext) -> None:
        self._caller = caller
        self._conversations: dict[str, Conversation] = {}
        self.fallback = shared_roots.create_process_root_identity().root_session_id
        self._requests: StartRequests | None = None

    def _start_requests(self) -> StartRequests:
        if self._requests is None:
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

    @contextlib.asynccontextmanager
    async def environment(
        self, metadata: Mapping[str, Any] | None = None
    ) -> AsyncGenerator[Callable[[], Awaitable[Conversation]]]:
        caller = runtime_environment.current() or self._caller
        identifier, env, native_codex = caller_identity.resolve(caller, metadata)
        identifier = identifier or caller.connection_id or self.fallback
        env = await run_file_operation(connection_limit.bind_session, identifier, env, state_paths.state_dir())
        with runtime_environment.bind(dataclasses.replace(caller, environment=env)):
            yield functools.partial(self._conversation, identifier, env, native_codex)

    @contextlib.asynccontextmanager
    async def bound(self, metadata: Mapping[str, Any] | None = None) -> AsyncGenerator[Conversation]:
        async with self.environment(metadata) as find:
            conversation = await find()
            with direct_context.CURRENT.set(conversation):
                yield conversation

    async def close(self) -> None:
        if self._requests is not None:
            await self._requests.close()


class Operations:
    def __init__(self, caller: runtime_environment.CallerContext) -> None:
        self._conversations = Conversations(caller)

    async def call(self, request: OperationRequest) -> OperationResult:
        try:
            return await self._call(request)
        except OperationText as error:
            return OperationResult.refused(str(error), error)
        except ActionableError as error:
            return agent_operations.refused(request.name, error)

    async def _call(self, request: OperationRequest) -> OperationResult:
        async with self._conversations.environment() as find:
            request = await run_file_operation(to_agent, request)
            # 介入した会話は状態を所有するルートを持たないことがあるため、呼出元の会話を決める前に中断する。
            # pyfltr: allow-comment(判断の理由)
            if request.name == "kill" and (
                ended := await _interrupt_managed(request.arguments, runtime_environment.environment())
            ):
                return ended
            conversation = await find()
            with direct_context.CURRENT.set(conversation):
                return await self._perform(conversation, request)

    async def _perform(self, conversation: Conversation, request: OperationRequest) -> OperationResult:
        if request.name in {"start_submit", "start_status"}:
            if conversation.identifier == self._conversations.fallback:
                raise ActionableError(
                    "起動の結果を後から照合できる、呼出元の会話IDがありません",
                    next_action="会話の中から実行する。会話IDのない端末からは`atk agents start`を使う",
                )
            with _START.set(self.call):
                return await conversation.request(request.name, request.arguments)
        return await agent_operations.perform(request.name, request.arguments)

    async def close(self) -> None:
        await self._conversations.close()


def to_agent(request: OperationRequest, state_root: pathlib.Path | None = None) -> OperationRequest:
    changed = {
        name: seat
        for name in ("session_id", "handoff_from")
        if request.name not in {"start_submit", "start_status", "transfer_ownership"}
        and isinstance(target := request.arguments.get(name), str)
        and not agents_db.is_agent_id(target)
        and (seat := agents_db.seat(target, state_root)) is not None
    }
    return OperationRequest(request.name, {**request.arguments, **changed}) if changed else request
