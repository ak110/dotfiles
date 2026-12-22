from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import logging
import pathlib
import time
import types
import uuid
import weakref
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Literal, NotRequired, TypedDict, cast

from mcp.types import CallToolRequestParams

from agent_toolkit._agents_server import (
    api_credits,
    effort_control,
    service_io,
    service_rpc,
    service_transport,
    service_turns,
    shared_roots,
    state,
    status_file,
)
from agent_toolkit._agents_server import delegation_ownership as ownership
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.mcp_tools import _manager_lifespan
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_projection import ProjectionHub, ServiceStatusWriter
from agent_toolkit._common import (
    connection_limit,
    delegated_session,
    effort_requests,
    process_identity,
    runtime_environment,
    service_distribution,
    session_registry,
    session_release,
)
from agent_toolkit._common.next_action import ActionableError

# Managerの起動・監視・終了を所有する協調役として、その内部操作を呼ぶ。
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.service")
_EXPIRED_ONLY_RECONNECT_GRACE_SECONDS = 300.0


def _foreign_owner_scopes(directory: pathlib.Path, instances: set[str]) -> dict[str, pathlib.Path]:
    known = {
        owner
        for row in GenerationRegistry(directory).generations().values()
        if isinstance((owner := row.get("server_instance")), str)
    }
    pending = instances - known
    if not pending:
        return {}
    matches = {}
    for sibling in directory.parent.iterdir():
        if sibling == directory or not service_distribution.NAMESPACE_NAME.fullmatch(sibling.name):
            continue
        if not (sibling / "generations.json").is_file():
            continue
        with contextlib.suppress(OSError, ValueError):
            for entry in GenerationRegistry(sibling).generations().values():
                if (
                    isinstance((owner := entry.get("server_instance")), str)
                    and owner in pending
                    and entry.get("ready")
                    and not entry.get("retired")
                    and service_transport.process_alive(entry.get("process"))
                ):
                    matches[owner] = sibling
                    pending.remove(owner)
        if not pending:
            break
    return matches


@dataclasses.dataclass
class Conversation:
    manager: AgentsServerManager
    caller: runtime_environment.CallerContext
    runtime: service_io.Runtime | None = None
    stack: contextlib.AsyncExitStack = dataclasses.field(default_factory=contextlib.AsyncExitStack)
    hosts: dict[int, process_identity.ProcessIdentity] = dataclasses.field(default_factory=dict)
    connections: set[str] = dataclasses.field(default_factory=set)
    active: int = 0
    closing: bool = False
    moving: set[str] = dataclasses.field(default_factory=set)
    started_children: set[str] = dataclasses.field(default_factory=set)
    handoff_successors: dict[str, str] = dataclasses.field(default_factory=dict)
    last_start_rejection: bytes | None = None
    idle_since: float = dataclasses.field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        self.manager._outgoing_moves = self.moving


class _HandoffEvent(TypedDict):
    session_id: str
    status: Literal["running", "failed", "interrupted", "completed"]


class _OperationUnavailable(TypedDict):
    reason: str
    next_action: str | None


class _ListedChild(TypedDict):
    session_id: str
    owner_server_instance: NotRequired[str | None]
    operation_unavailable: NotRequired[_OperationUnavailable]


@dataclasses.dataclass
class _HandoffGrant:
    predecessor: str
    owner: Conversation
    children: frozenset[str]
    lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)
    sequence: int = 0
    expires_at: float | None = None
    response: _HandoffEvent | None = None

    def replay(self, now: float) -> _HandoffEvent | None:
        if self.expires_at is not None and now >= self.expires_at:
            self.response = None
        return self.response


class _GenerationView(TypedDict):
    generation: str
    epoch: int | None
    server_instance: str | None
    current: bool
    queried: bool


class ServiceManagers:
    def __init__(self, *, state_root: pathlib.Path | None = None, projections: ProjectionHub | None = None) -> None:
        self.conversations: dict[str, Conversation] = {}
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._state_root = state_root
        self._handoff_children: dict[str, _HandoffGrant] = {}
        self._retained_credit_shortages: dict[str, dict[str, float]] = {}
        self._monitor_task: asyncio.Task[None] | None = None
        self._projections = projections
        self.before_controls: Callable[[], Awaitable[bool]] | None = None
        self.review_on_start: Callable[[str | None], None] | None = None
        self.observe_load: Callable[[int], Awaitable[None]] | None = None

        self.foreign_sessions: Callable[[str, bool], Awaitable[dict[str, list]]] | None = None
        self.owner_release: Callable[[str, session_registry.SessionResolution | None], Awaitable[bool]] | None = None
        self.terminal_release: Callable[[str], Awaitable[bool]] | None = None

    async def release_by_owner(self, session_id: str, expected: session_registry.SessionResolution | None) -> bool:
        release = self.owner_release
        return release is not None and await release(session_id, expected)

    def holder(self, identifier: str) -> Conversation | None:
        return next(
            (
                item
                for item in self.conversations.values()
                if identifier in item.manager.sessions
                or identifier in item.manager.expired_sessions
                or identifier in item.manager.stopped_sessions
                or identifier in item.manager._pending_resumes
                or identifier in item.manager._active_sends
            ),
            None,
        )

    def running_holder(self, identifier: str) -> tuple[str, Conversation] | None:
        """実行中か再開の途中のsessionを持つ会話と、その会話IDを返す。  pyfltr: allow-comment"""
        for key, item in self.conversations.items():
            manager = item.manager
            session = manager.sessions.get(identifier)
            if not item.closing and (
                (session is not None and (not session.terminal or session.awaiting_auto_resume))
                or identifier in manager._pending_resumes
                or identifier in manager._active_sends
            ):
                return key, item
        return None

    async def other_generation_sessions(self, manager: object, *, include_terminated: bool) -> dict[str, list]:
        parent = next((key for key, item in self.conversations.items() if item.manager is manager), None)
        collect = self.foreign_sessions
        if parent is None or collect is None:
            return {"sessions": [], "unreachable": []}

        return await collect(parent, include_terminated)

    async def logical_children(
        self, manager: object, listed: list[_ListedChild], *, include_terminated: bool
    ) -> list[_ListedChild]:
        owner = next((key for key, item in self.conversations.items() if item.manager is manager), None)
        if owner is None:
            return listed
        incoming = await run_file_operation(ownership.children, owner, self._state_root)
        outgoing = await run_file_operation(ownership.physical_children, owner, self._state_root)
        removed = {item.session_id for item in outgoing if item.owner != owner}
        result = [item for item in listed if item["session_id"] not in removed]
        by_parent: dict[str, set[str]] = {}
        for grant in incoming:
            by_parent.setdefault(grant.physical_parent, set()).add(grant.session_id)
        for physical_parent, targets in by_parent.items():
            origin = self.conversations.get(physical_parent)
            if origin is not None:
                with self._bound(origin):
                    source = await origin.manager.list_sessions(include_terminated=include_terminated)
                result.extend(item for item in source["sessions"] if item["session_id"] in targets)
            if self.foreign_sessions is not None:
                foreign = await self.foreign_sessions(physical_parent, include_terminated)
                local_ids = {item["session_id"] for item in result}
                result.extend(
                    item
                    for item in foreign["sessions"]
                    if item["session_id"] in targets and item["session_id"] not in local_ids
                )
        return result

    async def generations(self) -> list[_GenerationView]:
        if self._projections is None:
            return []
        queried = self._projections.generation
        entries = await run_file_operation(self._projections.registry.generations)
        current = await run_file_operation(self._projections.registry.current)
        return [
            {
                "generation": name,
                "epoch": entry.get("epoch"),
                "server_instance": entry.get("server_instance"),
                "current": current is not None and current.get("generation") == name,
                "queried": name == queried,
            }
            for name, entry in sorted(entries.items(), key=lambda item: item[1].get("epoch", 0))
            if not entry.get("retired") and ("process" not in entry or service_transport.process_alive(entry["process"]))
        ]

    async def foreign_owner_issues(self, instances: set[str]) -> dict[str, service_rpc.RequestNotSentError]:
        if not instances or self._projections is None:
            return {}
        directory = self._projections.registry.directory
        scopes = await run_file_operation(_foreign_owner_scopes, directory, instances)
        return {owner: service_rpc.scope_mismatch(directory, scope) for owner, scope in scopes.items()}

    async def annotate_foreign_owners(self, sessions: list[_ListedChild]) -> None:
        queried = session_registry.owner_server_instance()
        owners = {
            owner
            for session in sessions
            if isinstance((owner := session.get("owner_server_instance")), str) and owner != queried
        }
        if issues := await self.foreign_owner_issues(owners):
            for session in sessions:
                owner = session.get("owner_server_instance")
                if isinstance(owner, str) and (error := issues.get(owner)):
                    session["operation_unavailable"] = {"reason": str(error), "next_action": error.next_action}

    async def __aenter__(self) -> ServiceManagers:
        self._monitor_task = asyncio.create_task(self._monitor())
        return self

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None, traceback: types.TracebackType | None
    ) -> None:
        if self._monitor_task is not None:
            self._monitor_task.cancel()
            await asyncio.gather(self._monitor_task, return_exceptions=True)
        failures = []
        for key in tuple(self.conversations):
            try:
                await self.close_conversation(key)
            except Exception as failure:  # noqa: BLE001  # 失敗を集めて回収後にまとめて再送出する
                failures.append(failure)
        if failures:
            raise ExceptionGroup("会話の資源を回収できませんでした", failures)

    def disconnect(self, connection_id: str) -> None:
        for item in self.conversations.values():
            if connection_id in item.connections:
                item.connections.discard(connection_id)
                item.idle_since = time.monotonic()

    async def close_conversation(self, key: str, *, disconnected_only: bool = False) -> None:
        async with self._locks.setdefault(key, asyncio.Lock()):
            item = self.conversations.get(key)
            if item is None or item.moving:
                return
            if disconnected_only and (await self._holds_transferred_work(key) or not self._retirable(item)):
                return
            # pyfltr: allow-comment 移譲の予約と同じイベントループで、最後の判定から停止の予約まで待機しない。
            item.closing = True
            if disconnected_only:
                _LOG.info("接続と実行中のturnがない会話を回収します: parent=%s", key)
            with self._bound(item):
                await item.stack.aclose()
            self._retain_credit_shortages(key, item.caller.credit_shortages)
            self.conversations.pop(key, None)
            self._handoff_children = {
                successor: grant
                for successor, grant in self._handoff_children.items()
                if successor != key and grant.owner is not item
            }

    def _retain_credit_shortages(self, key: str, observations: dict[str, float]) -> None:
        """回収する会話の残高不足の観測を、期限まで同じ会話IDの次の会話へ引き継げるよう残す。  pyfltr: allow-comment

        CLIの委譲元は接続を保たず、子がすべて終わるたびに会話が回収されて次の`start`で作り直される。
        2026-12-07に、この回収で観測を失った同じ委譲元が22分後に再び`credits`で残高不足になった。
        """
        now = time.monotonic()
        self._retained_credit_shortages[key] = dict(observations)
        for retained_key, retained in tuple(self._retained_credit_shortages.items()):
            for engine, observed_at in tuple(retained.items()):
                if now - observed_at >= api_credits.CREDIT_SHORTAGE_TTL_SECONDS:
                    del retained[engine]
            if not retained:
                del self._retained_credit_shortages[retained_key]

    async def _holds_transferred_work(self, owner: str) -> bool:
        """`transfer_ownership`で引き取った子が終わるまで、引き取った会話を回収しない。  pyfltr: allow-comment

        引き取った子の状態は物理的な親（前任）の会話の管理に残り、引き取った会話の管理には入らない。
        2026-12-04に、稼働中の子を引き取ったオーケストレーターの会話が回収され、MCPからの追送が失敗し続けた。
        """
        for row in await run_file_operation(ownership.children, owner, self._state_root):
            origin = self.conversations.get(row.physical_parent)
            session = None if origin is None else origin.manager.sessions.get(row.session_id)
            if session is not None and (not session.terminal or session.awaiting_auto_resume):
                return True
        return False

    async def _collect_disconnected_conversations(self) -> None:
        now = asyncio.get_running_loop().time()
        for grant in self._handoff_children.values():
            grant.replay(now)
        for key, conversation in tuple(self.conversations.items()):
            if self._retirable(conversation):
                await self.close_conversation(key, disconnected_only=True)

    async def prepare_handoff_children(
        self, origin: Conversation, predecessor: str
    ) -> tuple[Conversation, frozenset[str]] | None:
        caller = origin.manager
        if predecessor not in origin.started_children or self._handoff_child_state(caller, predecessor) is None:
            return None
        owner = self.conversations.get(predecessor)
        if (
            owner is None
            or caller.status_owner()[0] is None
            or owner.manager.launcher_session_id() != predecessor
            or owner.manager.status_owner()[0] != caller.status_owner()[0]
        ):
            return None
        manager = owner.manager
        direct: set[str] = set()
        async with self.handoff_scope(owner):
            for identifier in owner.started_children.intersection(manager._wait_target_ids()):
                child = self._uncollected_handoff_child(manager, identifier)
                if child is None:
                    continue
                if await self._handoff_result_unavailable(manager, child):
                    continue
                direct.add(identifier)
        return owner, frozenset(direct)

    def publish_handoff_children(
        self, origin: Conversation, predecessor: str, successor: str, prepared: tuple[Conversation, frozenset[str]] | None
    ) -> None:
        origin.handoff_successors[predecessor] = successor
        if prepared is None:
            return
        owner, direct = prepared
        if self.conversations.get(predecessor) is owner:
            direct = frozenset(
                identifier for identifier in direct if self._uncollected_handoff_child(owner.manager, identifier) is not None
            )
            if direct:
                self._handoff_children[successor] = _HandoffGrant(predecessor, owner, direct)

    @staticmethod
    def _handoff_child_state(
        manager: AgentsServerManager, identifier: str
    ) -> state.SessionState | state.SessionResumeState | None:
        if (session := manager.sessions.get(identifier)) is not None:
            return session
        pending = manager._pending_resumes.get(identifier)
        previous = (
            pending.state
            if pending is not None
            else (manager.expired_sessions.get(identifier) or manager.stopped_sessions.get(identifier))
        )
        return None if manager._is_registry_resume_state(previous) else previous

    @classmethod
    def _uncollected_handoff_child(
        cls, manager: AgentsServerManager, identifier: str
    ) -> state.SessionState | state.SessionResumeState | None:
        child = cls._handoff_child_state(manager, identifier)
        return child if child is not None and not child.result_delivered else None

    @staticmethod
    async def _handoff_result_unavailable(
        manager: AgentsServerManager, child: state.SessionState | state.SessionResumeState
    ) -> bool:
        writer = manager._status_writer
        return (
            child.finalized_at is not None
            and writer is not None
            and await writer.result_state_async(child.session_id, session=child) in {"consumed", "unreadable"}
        )

    async def authorize_handoff_child(
        self, successor: str, identifier: str, owner: Conversation
    ) -> state.SessionState | state.SessionResumeState:
        manager = owner.manager
        child = self._uncollected_handoff_child(manager, identifier)
        if child is not None:
            turn = child.turn_seq, child.finalized_at
            unavailable = await self._handoff_result_unavailable(manager, child)
            if (
                not unavailable
                and self.handoff_child_owner(successor, identifier) is owner
                and self._uncollected_handoff_child(manager, identifier) is child
                and (child.turn_seq, child.finalized_at) == turn
            ):
                return child
        raise ActionableError(
            Check.OWNER.explain(f"引き継いだ子 {identifier} の未回収状態を確認できず、操作は未実行です"),
            next_action="未回収の子は `collect_handoff` で回収する。応答欠落時は同じ collection_seq で取り直す",
        )

    def handoff_child_owner(self, successor: str, identifier: str) -> Conversation | None:
        grant = self._handoff_children.get(successor)
        if grant is None:
            return None
        if (
            identifier in grant.children
            and self.conversations.get(grant.predecessor) is grant.owner
            and self._handoff_child_state(grant.owner.manager, identifier) is not None
        ):
            return grant.owner
        return None

    async def poll_handoff_children(
        self, successor: AgentsServerManager, deadline: float, collection_seq: int | None = None
    ) -> dict:
        identifier = next((key for key, item in self.conversations.items() if item.manager is successor), None)
        grant = None if identifier is None else self._handoff_children.get(identifier)
        if grant is None or identifier is None:
            return {"status": "expired"}
        if collection_seq is None:
            return await self._poll_handoff(identifier, grant, deadline)
        try:
            async with asyncio.timeout_at(deadline):
                await grant.lock.acquire()
        except TimeoutError:
            return {"status": "running", "progress": ""}
        try:
            if (
                self._handoff_children.get(identifier) is not grant
                or self.conversations.get(grant.predecessor) is not grant.owner
            ):
                return {"status": "expired"}
            if collection_seq < grant.sequence:
                return {"status": "expired"}
            if collection_seq == grant.sequence and grant.expires_at is not None:
                response = grant.replay(asyncio.get_running_loop().time())
                return cast("dict", copy.deepcopy(response)) if response is not None else {"status": "expired"}
            if collection_seq > grant.sequence + 1 or (
                collection_seq > grant.sequence and grant.sequence > 0 and grant.expires_at is None
            ):
                raise ActionableError(
                    Check.MISTAKE.explain("回収番号が順番に続いていません"),
                    next_action=f"初回は1、未受領なら同じ番号を使う。この会話の回収番号は{grant.sequence}です",
                )
            grant.sequence = collection_seq
            grant.expires_at = None
            grant.response = None
            # 応答側の取消で、排他回収だけ確定して再取得用の記録を失わせない。 pyfltr: allow-comment
            return await finish_task(asyncio.create_task(self._poll_handoff(identifier, grant, deadline, capture=True)))
        finally:
            grant.lock.release()

    async def _poll_handoff(self, identifier: str, grant: _HandoffGrant, deadline: float, *, capture: bool = False) -> dict:
        owner = grant.owner
        targets = [child for child in grant.children if self.handoff_child_owner(identifier, child) is owner]
        if not targets:
            return {"status": "expired"}
        async with self.handoff_scope(owner):
            response = await owner.manager.wait(inherited_targets=targets, inherited_deadline=deadline)
            if capture and ("notices" in response or "agent_message" in response):
                expires = asyncio.get_running_loop().time() + state.RESULT_RETENTION_SECONDS
                # 退避済み結果は資源解放後も初回回収でき、その資源期限は応答の保持期限ではない。 pyfltr: allow-comment
                child = owner.manager.sessions.get(response["session_id"])
                if child is not None and child.retention_deadline is not None:
                    expires = min(expires, child.retention_deadline)
                grant.response = cast("_HandoffEvent", copy.deepcopy(response))
                grant.expires_at = expires
            return response

    @contextlib.asynccontextmanager
    async def handoff_scope(self, owner: Conversation) -> AsyncGenerator[None]:
        owner.active += 1
        try:
            with self._bound(owner):
                yield
        finally:
            owner.active -= 1
            owner.idle_since = time.monotonic()

    @staticmethod
    def _unfinished(manager: AgentsServerManager, *, shutting_down: bool = False) -> bool:
        """実行中のturn、自動再開待ち、預かり追送、再開・復旧の途中のどれかを持つか。  pyfltr: allow-comment"""
        return bool(
            manager._pending_resumes
            or manager._recovery_attempts
            or manager.has_held_replies()
            or any(
                (not session.result_available and not manager.abandoned_turn(session))
                if shutting_down
                else (not session.terminal or session.awaiting_auto_resume)
                for session in manager.sessions.values()
            )
        )

    def holds_work(self, conversation: Conversation) -> bool:
        """終了要求でも失えない作業（実行中の操作・turn、自動再開待ち、移譲、再開・復旧）を持つか。  pyfltr: allow-comment

        turnが終わった担当（完了・失敗・中断）だけの会話は、終了時の回収で担当のCLIを止めても登録簿から再開できる。
        2026-12-15、呼出元のCLIが動き続ける隔離の管理サービスが、完了した担当だけの会話を保持してSIGTERMの後も終了しなかった。
        """
        return bool(conversation.moving or conversation.active or self._unfinished(conversation.manager, shutting_down=True))

    def _retirable(self, conversation: Conversation) -> bool:
        if conversation.moving or conversation.active or conversation.connections:
            return False
        launcher = conversation.manager.launcher_session_id()
        now = asyncio.get_running_loop().time()
        if any(
            (grant.owner is conversation or successor == launcher) and grant.replay(now) is not None
            for successor, grant in self._handoff_children.items()
        ):
            return False
        if any(
            successor == launcher
            and any(self._uncollected_handoff_child(grant.owner.manager, child) is not None for child in grant.children)
            for successor, grant in self._handoff_children.items()
        ):
            return False
        manager = conversation.manager
        if self._unfinished(manager):
            # 祖先として観測したCLIの終了だけでは、再接続先や進行中の子の終了を確認できない。
            return False
        if (
            conversation.started_children
            and launcher is not None
            and self.conversations.get(launcher) is conversation
            and (
                any(grant.owner is conversation for grant in self._handoff_children.values())
                or any(
                    launcher in parent.started_children and self._handoff_child_state(parent.manager, launcher) is not None
                    for parent in self.conversations.values()
                )
            )
            and any(
                self._uncollected_handoff_child(manager, identifier) is not None
                for identifier in conversation.started_children.intersection(manager._wait_target_ids())
            )
        ):
            return False
        dead = bool(conversation.hosts) and not any(host.exists() for host in conversation.hosts.values())
        if dead or not (manager.sessions or manager.expired_sessions):
            return True
        # pyfltr: allow-comment 期限切れのsessionは登録簿から復元できるため、生存し続けるホストを待たない。
        return (
            not manager.sessions
            and time.monotonic() - conversation.idle_since >= _EXPIRED_ONLY_RECONNECT_GRACE_SECONDS
            and not self._descendant_result_pending(conversation)
        )

    def _descendant_result_pending(self, conversation: Conversation) -> bool:
        seen: set[str] = set()
        pending = [conversation]
        while pending:
            item = pending.pop()
            manager = item.manager
            for identifier in item.started_children | manager.sessions.keys() | manager.expired_sessions.keys():
                if identifier in seen:
                    continue
                seen.add(identifier)
                if self._uncollected_handoff_child(manager, identifier) is not None:
                    return True
                if (child := self.conversations.get(identifier)) is not None:
                    pending.append(child)
        return False

    async def _monitor(self) -> None:
        async with asyncio.TaskGroup() as group:
            await self._monitor_requests(group)

    async def _monitor_requests(self, group: asyncio.TaskGroup) -> None:
        active_controls: dict[str, asyncio.Task[None]] = {}
        next_heartbeat = 0.0
        # 毎巡（1秒）同じ例外の全文を記録するとログが埋まるため、失敗の種類が変わった時と回復したときだけ記録する。
        migration_failure: tuple[str, str] | None = None
        repeated_failures = 0
        next_full = 0.0
        allow_resume = True
        awaiting = False
        while True:
            if awaiting and asyncio.get_running_loop().time() < next_full:
                try:
                    awaiting = await self._advance_auto_resume(allow_resume)
                except Exception:  # noqa: BLE001  # 監視ループの境界。例外ログに残し次の巡回で再確認する
                    _LOG.exception("自動再開の待ちの前進が失敗しました。次の巡回で再確認します")
                    awaiting = False
                await asyncio.sleep(0.1 if awaiting else max(0.0, next_full - asyncio.get_running_loop().time()))
                continue
            next_full = asyncio.get_running_loop().time() + 1.0
            try:
                owners = {}
                active = 0
                observe_load = self.observe_load
                for conversation in self.conversations.values():
                    for session_id, session in conversation.manager.sessions.items():
                        owners[session_id] = conversation
                        if observe_load is not None and session.status == "running":
                            active += 1
                if observe_load is not None:
                    await observe_load(active)
                effort_requests_found = await run_file_operation(effort_requests.pending, state_root=self._state_root)
                release_requests_found = await run_file_operation(session_release.pending, self._state_root)
                active_controls = {identifier: task for identifier, task in active_controls.items() if not task.done()}
                for effort_request, requests in ((True, effort_requests_found), (False, release_requests_found)):
                    for path, payload in requests:
                        identifier = payload.get("session_id")
                        if not isinstance(identifier, str) or identifier in active_controls:
                            continue
                        conversation = owners.get(identifier)
                        if conversation is not None or not effort_request:
                            active_controls[identifier] = group.create_task(
                                self._process_control(conversation, path, payload, effort_request=effort_request)
                            )
                heartbeat = asyncio.get_running_loop().time() >= next_heartbeat
                awaiting = False
                before_controls = self.before_controls

                try:
                    allow_resume = before_controls is None or await before_controls()
                except Exception as error:  # noqa: BLE001  # 移行前処理の失敗を記録し、再開を見送る
                    # 世代移行の1件の失敗で全会話の状態保存まで毎巡止めない（2026-11-17に旧世代の
                    # 状態がrunningのまま固定された）。再開は移行の成否が確定するまで見送る。
                    allow_resume = False
                    failure = (type(error).__qualname__, str(error))
                    if failure == migration_failure:
                        repeated_failures += 1
                    else:
                        migration_failure, repeated_failures = failure, 1
                        _LOG.exception(
                            "世代移行の確認が失敗しました。自動再開を見送り、状態保存は続けます。"
                            "次の巡回（約1秒後）で自動的に再確認し、同じ失敗が続く間はこの記録を繰り返さず、回復時に失敗の回数を記録します。"
                            "次の操作: 回復の記録が続かない場合、旧世代の会話を新世代へ移せず自動再開も止まったままになる。"
                            "agents_serverの`list`が返す`server_generations`で退出していない世代を確かめ、"
                            "この記録の例外（状態の符号化・移譲先との通信）を直してからサーバーを更新する"
                        )
                else:
                    if migration_failure is not None:
                        _LOG.info("世代移行の確認が回復しました（連続失敗%d回）。自動再開を再開します", repeated_failures)
                        migration_failure, repeated_failures = None, 0
                awaiting = await self._advance_auto_resume(allow_resume)
                if heartbeat:
                    for conversation in tuple(self.conversations.values()):
                        with self._bound(conversation):
                            if not any(identifier in active_controls for identifier in conversation.manager.sessions):
                                await conversation.manager.refresh_control_heartbeat()
                if heartbeat:
                    next_heartbeat = asyncio.get_running_loop().time() + status_file.HEARTBEAT_INTERVAL_SECONDS
                await self._collect_disconnected_conversations()
            except Exception:  # noqa: BLE001  # 監視ループの境界。例外ログに残し次の巡回で再確認する
                _LOG.exception("共有監視の1巡が失敗しました。所有状態を保持して次の巡回で再確認します")
                awaiting = False
            await asyncio.sleep(0.1 if awaiting else max(0.0, next_full - asyncio.get_running_loop().time()))

    async def _advance_auto_resume(self, allow_resume: bool) -> bool:
        awaiting = False
        if not allow_resume:
            return awaiting
        for conversation in tuple(self.conversations.values()):
            with self._bound(conversation):
                gate = conversation.runtime.gate if conversation.runtime else None
                try:
                    async with gate.admit(new_turn=True) if gate else contextlib.nullcontext():
                        awaiting |= await conversation.manager._process_auto_resume(process_controls=False)
                except service_turns.MoveRequired:
                    pass
        return awaiting

    async def _process_control(
        self, conversation: Conversation | None, path: pathlib.Path, payload: dict, *, effort_request: bool
    ) -> None:
        if conversation is None:
            await session_release.process_requests(
                {},
                self._stop_session,
                state_root=self._state_root,
                requests=[(path, payload)],
                release_unheld=None if effort_request else self.terminal_release,
            )
            return
        conversation.active += 1
        try:
            with self._bound(conversation):
                manager = conversation.manager
                if not effort_request:
                    await session_release.process_requests(
                        manager.sessions, self._stop_session, state_root=self._state_root, requests=[(path, payload)]
                    )
                    return
                identifier = payload["session_id"]
                if identifier in manager._service_paused:
                    return
                gate = conversation.runtime.gate if conversation.runtime else None
                async with gate.admit(new_turn=False, session_id=identifier) if gate else contextlib.nullcontext():
                    await effort_control.process_requests(
                        manager.sessions,
                        manager._effort_catalog,
                        manager._apply_effort,
                        state_root=self._state_root,
                        requests=[(path, payload)],
                    )
                    await manager.save_control_state()
        except service_turns.MoveRequired:
            return
        except Exception:  # noqa: BLE001  # 操作リクエストの境界。例外ログに残す
            _LOG.exception("操作リクエストを処理できませんでした: path=%s。リクエストの所在と所有状態を確認してください", path)
        finally:
            conversation.active -= 1
            conversation.idle_since = time.monotonic()

    async def _stop_session(self, identifier: str, *, retain_result: bool = False) -> dict:
        conversation = next(item for item in self.conversations.values() if identifier in item.manager.sessions)
        with self._bound(conversation):
            gate = conversation.runtime.gate if conversation.runtime else None
            try:
                if identifier in conversation.manager._service_paused:
                    raise service_turns.MoveRequired()
                async with gate.admit(new_turn=False, session_id=identifier) if gate else contextlib.nullcontext():
                    return dict(await conversation.manager.stop(identifier, retain_result=retain_result))
            except service_turns.MoveRequired:
                raise ActionableError(
                    Check.OWNER.explain("対象会話の所有を移譲中のため解放は未実行"),
                    next_action="所有の移譲完了後に登録簿と終了状態を確認して解放を再要求する",
                ) from None

    @staticmethod
    @contextlib.contextmanager
    def _bound(conversation: Conversation):
        resources = service_io.bind(conversation.runtime) if conversation.runtime else contextlib.nullcontext()
        gate = conversation.runtime.gate if conversation.runtime else None
        with (
            resources,
            runtime_environment.bind(conversation.caller),
            service_turns.bind(gate) if gate is not None else contextlib.nullcontext(),
            service_io.save_with(conversation.manager.save_control_state, conversation.manager.save_session_state),
        ):
            yield

    @contextlib.asynccontextmanager
    async def scope(
        self,
        params: CallToolRequestParams,
        *,
        identifier_override: str | None = None,
        transfer: ownership.Transfer | None = None,
    ) -> AsyncGenerator[AgentsServerManager]:
        caller = runtime_environment.current()
        if caller is None:
            raise RuntimeError("管理サービスの呼出元contextがありません")
        identifier, env, native_codex = self.caller_identity(
            caller, params, identifier_override=transfer.physical_parent if transfer is not None else identifier_override
        )
        if not identifier:
            identifier = caller.connection_id or "mcp-" + uuid.uuid4().hex
        if not shared_roots.valid_session_id(identifier):
            raise ActionableError(
                Check.MISTAKE.explain("MCP接続の会話IDが不正"), next_action="接続元の会話識別子を確認して再接続する"
            )
        async with self._locks.setdefault(identifier, asyncio.Lock()):
            env = await run_file_operation(connection_limit.bind_session, identifier, env, self._state_root)
            conversation = self.conversations.get(identifier)
            if conversation is None:
                runtime = service_io.current()
                gate = runtime.gate if runtime else None

                async with gate.admit(new_turn=True) if gate else contextlib.nullcontext():
                    conversation = await self._create_conversation(identifier, caller, env, native_codex, transfer=transfer)
                    self.conversations[identifier] = conversation
            if transfer is None:
                bound = runtime_environment.CallerContext(
                    connection_limit.preserve(conversation.caller.environment, env),
                    caller.cwd,
                    conversation.caller.credit_shortages,
                    caller.connection_id,
                    caller.parent_settings,
                    caller.host_process,
                )
                conversation.caller = bound
                conversation.manager._caller_context = bound
                if caller.connection_id:
                    conversation.connections.add(caller.connection_id)
                if caller.host_process is not None:
                    host = process_identity.ProcessIdentity.parse(caller.host_process)
                    conversation.hosts[host.pid] = host
            conversation.active += 1
        try:
            with self._bound(conversation):
                yield conversation.manager
        finally:
            conversation.active -= 1
            conversation.idle_since = time.monotonic()

    @staticmethod
    def caller_identity(
        caller: runtime_environment.CallerContext,
        params: CallToolRequestParams,
        *,
        identifier_override: str | None = None,
    ) -> tuple[str | None, dict[str, str], bool]:
        env = dict(caller.environment)
        metadata = params.meta
        identifier = metadata.get("threadId") if metadata else None
        if identifier is not None and (not isinstance(identifier, str) or not shared_roots.valid_session_id(identifier)):
            raise ActionableError(
                Check.MISTAKE.explain("MCPリクエストのthreadIdが不正"),
                next_action="ホストのMCPリクエストの会話IDを確認して再接続する",
            )
        if identifier is not None:
            env["CODEX_THREAD_ID"] = identifier
        elif env.get("CLAUDE_CODE_SESSION_ID"):
            env.pop("CODEX_THREAD_ID", None)
        native_codex = bool(env.get("CODEX_THREAD_ID"))
        if identifier_override is not None:
            identifier = identifier_override
        if identifier is None:
            identifier = delegated_session.current_conversation_session_id(env)
            writer = env.get("AGENT_TOOLKIT_STATUS_HOST_SESSION")
            if not identifier or (writer and not native_codex and not env.get("CLAUDE_CODE_SESSION_ID")):
                identifier = writer
        if identifier and not shared_roots.valid_session_id(identifier):
            raise ActionableError(
                Check.MISTAKE.explain("MCP接続の会話IDが不正"), next_action="接続元の会話識別子を確認して再接続する"
            )
        return identifier, env, native_codex

    async def _create_conversation(
        self,
        identifier: str,
        caller: runtime_environment.CallerContext,
        env: dict[str, str],
        native_codex: bool,
        *,
        transfer: ownership.Transfer | None = None,
    ) -> Conversation:
        if transfer is not None:
            host = None if transfer.source_writer == "root.json" else identifier
            identity = shared_roots.StatusFileIdentity(transfer.source_root, transfer.source_writer, host)
            if native_codex:
                env["CODEX_THREAD_ID"] = identifier
            else:
                env["CLAUDE_CODE_SESSION_ID"] = identifier
        elif native_codex and not env.get("AGENT_TOOLKIT_STATUS_HOST_SESSION"):
            env["CODEX_THREAD_ID"] = identifier
            identity = shared_roots.StatusFileIdentity(identifier, "root.json", None)
        else:
            writer = env.get("AGENT_TOOLKIT_STATUS_HOST_SESSION")
            identity_env = env
            if writer and writer == identifier:
                # agyの実会話IDは通知の送信元に使うため保持する。  # pyfltr: allow-comment
                identity_env = {key: value for key, value in env.items() if key != "ANTIGRAVITY_CONVERSATION_ID"}
            identity = shared_roots.resolve_status_file_identity(identity_env)
            if identity is None and not identifier.startswith(shared_roots.PROCESS_ROOT_PREFIX):
                root = shared_roots.resolve_root_session_id(identity_env)
                host = delegated_session.current_conversation_session_id(identity_env) or writer
                if root is None or host != identifier:
                    raise ActionableError(
                        Check.OWNER.explain("呼出元の会話と状態を所有するrootの組を特定できません"),
                        next_action="接続元の会話IDと所有会話を確認してから再接続する",
                    )
                identity = shared_roots.StatusFileIdentity(root, f"{identifier}.json", identifier)
            identity = identity or shared_roots.create_process_root_identity()
        sessions: dict[str, state.SessionState] = {}
        writer = (
            status_file.StatusFileWriter(sessions, identity)
            if self._projections is None
            else ServiceStatusWriter(
                sessions,
                identity,
                self._projections,
            )
        )
        manager = AgentsServerManager(writer, launcher_environment=env)
        bound = runtime_environment.CallerContext(
            env,
            caller.cwd,
            self._retained_credit_shortages.pop(identifier, {}),
            connection_id=caller.connection_id,
            parent_settings=caller.parent_settings,
            host_process=caller.host_process,
        )
        manager._caller_context = bound
        manager.release_by_owner = self.release_by_owner
        stack = contextlib.AsyncExitStack()
        with runtime_environment.bind(bound), service_io.save_with(manager.save_control_state, manager.save_session_state):
            await stack.enter_async_context(
                _manager_lifespan(
                    manager,
                    ready_for_requests=not identifier.startswith(shared_roots.PROCESS_ROOT_PREFIX),
                    shared_monitor=True,
                )
            )
        return Conversation(manager, bound, service_io.current(), stack=stack)
