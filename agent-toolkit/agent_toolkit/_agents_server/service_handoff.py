from __future__ import annotations

import contextlib
import pathlib
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict

from agent_toolkit._agents_server import delegation_ownership as ownership
from agent_toolkit._agents_server import retained_results, shared_layout
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._atk.loop import orchestrator_identity
from agent_toolkit._common import registry_index, session_activity, session_launchers, session_registry, status_reader
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

if TYPE_CHECKING:
    from agent_toolkit._agents_server.manager import AgentsServerManager
    from agent_toolkit._agents_server.service_context import ServiceManagers
    from agent_toolkit._agents_server.service_start_requests import StartRequests


class _Received(TypedDict):
    session_id: str
    owner: str


class _Skipped(TypedDict):
    session_id: str
    reason: Literal["破棄済み", "存在しない", "自分が起動した子", "別の会話へ移譲済み"]
    owner: NotRequired[str]


class _HandoffResponse(TypedDict):
    sessions: list[_Received]
    skipped: list[_Skipped]
    root_session_id: NotRequired[str]
    warnings: NotRequired[list[str]]


class ServiceHandoff:
    if TYPE_CHECKING:
        directory: pathlib.Path
        managers: ServiceManagers
        start_requests: StartRequests

    async def _require_predecessor(self, previous: str) -> None:
        conversation = self.managers.conversations.get(previous)
        local_hosts = tuple(conversation.hosts.values()) if conversation is not None else ()
        status = await run_file_operation(session_activity.root_activity, previous, state_root=self.directory.parent.parent)
        if any(host.exists() for host in local_hosts) or status["status"] == "稼働中":
            raise ActionableError(
                Check.OWNER.explain(f"前任の会話 {previous} が稼働中です"),
                next_action="前任の会話を終了し、同じ前任を指定して再実行する",
            )
        if not local_hosts and status["status"] != "終了":
            raise ActionableError(
                Check.OWNER.explain(f"前任の会話 {previous} の終了を確認できません"),
                next_action="前任の会話の終了を確かめ、同じ前任を指定して再実行する",
            )

    def _physical_parent(self, identifier: str) -> str | None:
        root = self.directory.parent.parent
        path = session_registry.registry_directory(root) / f"{identifier}.json"
        parent = session_launchers.read_launcher(path)
        if parent is not None:
            return parent
        return next(
            (name for name, origin in self.managers.conversations.items() if identifier in origin.started_children),
            None,
        )

    def _wait_source(self, parent: str, identifier: str) -> tuple[str, str]:
        origin = self.managers.conversations.get(parent)
        if origin is not None:
            root, writer = origin.manager.status_owner()
            if root and writer:
                return root, writer
        state_root = self.directory.parent.parent
        record = session_registry.resolve(identifier, state_root=state_root)
        if record.owner_root_session_id is not None:
            root = record.owner_root_session_id
            row = status_reader.load_root(root, state_root).sessions.get(identifier, {})
            if isinstance((writer := row.get("owner_status_file")), str):
                return root, writer
            if root != parent:
                return root, f"{parent}.json"
        return parent, "root.json"

    async def _check_grandchild(self, successor: str, previous: str, manager: AgentsServerManager) -> None:
        logical = await run_file_operation(ownership.lookup, previous, self.directory.parent.parent)
        parent = logical.owner if logical is not None else await run_file_operation(self._physical_parent, previous)
        if not await self.start_requests.same_owner(parent, successor):
            raise ActionableError(
                Check.OWNER.explain(f"{previous} は呼出元の子ではありません"),
                next_action="前任の会話からの引き取りなら predecessor_session_id を指定して再実行する",
            )
        middle = manager.sessions.get(previous)
        if middle is not None and not middle.terminal and not middle.turn_completed:
            active = True
        elif middle is None:
            resolution = await run_file_operation(session_registry.resolve, previous, state_root=self.directory.parent.parent)
            active = resolution.phase in session_registry.ACTIVE_PHASES
        else:
            active = False
        if active:
            raise ActionableError(
                Check.OWNER.explain(f"中間の子 {previous} がturnを実行中です"),
                next_action="中間の子のturn終了を待つか、認可済みならkillしてから再実行する",
            )

    async def _predecessors(self, successor: str, predecessor: str) -> frozenset[str]:
        """引き取り元の会話。process-loopの交代では、途中の世代が引き取らなかった分も含めて退いた全世代を返す。

        pyfltr: allow-comment
        """
        root = self.directory.parent.parent
        retired = await run_file_operation(orchestrator_identity.retired_orchestrators, successor, root)
        if predecessor not in retired:
            await self._require_predecessor(predecessor)
            return frozenset({predecessor})
        # 退いた世代の活動記録は保持期限で消える。退いたことはスーパーバイザーの記録で分かるため、  # pyfltr: allow-comment
        # 稼働中の会話だけを除く。  # pyfltr: allow-comment
        activity = await run_file_operation(session_activity.root_activity, predecessor, state_root=root)
        conversation = self.managers.conversations.get(predecessor)
        if activity["status"] == "稼働中" or (
            conversation is not None and any(host.exists() for host in conversation.hosts.values())
        ):
            await self._require_predecessor(predecessor)
        return retired

    def _outstanding(self, identifier: str) -> bool:
        """稼働中か、受け取られていない結果か通知が残る担当か。処置済みの担当を引き取り直さない。  pyfltr: allow-comment"""
        root = self.directory.parent.parent
        record = session_registry.resolve(identifier, state_root=root)
        if record.phase in session_registry.ACTIVE_PHASES:
            return True
        transfer = ownership.lookup(identifier, root)
        source = transfer.source_root if transfer is not None else record.owner_root_session_id
        return source is not None and (
            retained_results.read_retained_result(source, identifier, root) is not None
            or any(shared_layout.notices_directory(source, root).glob(f"{identifier}.*.json"))
        )

    async def _handoff_sessions(
        self,
        successor: str,
        manager: AgentsServerManager,
        *,
        predecessor: str | None,
        identifier: str | None,
        inspect: bool = False,
    ) -> _HandoffResponse:
        if (
            predecessor == successor
            or predecessor is None
            and identifier is None
            or any(not shared_layout.valid_session_id(value) for value in (predecessor, identifier) if value is not None)
        ):
            raise ActionableError(
                Check.MISTAKE.explain("引き取り元の会話IDまたは対象session_idが不正です"),
                next_action="前任の会話ID、孫のsession_id、または前任と対象の両方を渡す",
            )
        root = self.directory.parent.parent
        successor = await run_file_operation(orchestrator_identity.supervisor_for, successor, root)
        predecessors = frozenset() if predecessor is None else await self._predecessors(successor, predecessor)
        if identifier is None:
            recorded = await run_file_operation(registry_index.delegation_children, state_root=root)
            found: set[str] = set()
            for former in predecessors:
                old = self.managers.conversations.get(former)
                local = set() if old is None else old.started_children - old.manager.stopped_sessions.keys()
                assigned = await run_file_operation(ownership.children, former, root)
                found |= {*recorded.get(former, ()), *local, *(row.session_id for row in assigned)}
            found -= predecessors
            if await run_file_operation(orchestrator_identity.retired_orchestrators, successor, root):
                found = {target for target in found if await run_file_operation(self._outstanding, target)}
            targets = sorted(found)
        else:
            targets = [identifier]
        received: list[_Received] = []
        skipped: list[_Skipped] = []
        refresh_statusline = False
        statusline_current = True
        try:
            for target in targets:
                async with ownership.transfer_lock(root, target) if not inspect else contextlib.nullcontext():
                    existing = await run_file_operation(ownership.lookup, target, root)
                    observed = await run_file_operation(session_registry.resolve, target, state_root=root)
                    previous = (
                        existing.owner if existing is not None else await run_file_operation(self._physical_parent, target)
                    )
                    if observed.phase is session_registry.Phase.STOPPED or previous is None:
                        skipped.append({"session_id": target, "reason": "破棄済み" if previous else "存在しない"})
                        continue
                    if previous == successor:
                        if existing is not None:
                            refresh_statusline = True
                            received.append({"session_id": target, "owner": successor})
                        else:
                            skipped.append({"session_id": target, "reason": "自分が起動した子"})
                        continue
                    if predecessor is None:
                        await self._check_grandchild(successor, previous, manager)
                    elif previous not in predecessors:
                        skipped.append({"session_id": target, "reason": "別の会話へ移譲済み", "owner": previous})
                        continue
                    if inspect:
                        received.append({"session_id": target, "owner": previous})
                        continue
                    source = (
                        await run_file_operation(self._wait_source, previous, target)
                        if existing is None
                        else (existing.source_root, existing.source_writer)
                    )
                    # 未案内の終了と通知は移譲前の経路に残り、後任の待機がそこから取り出す。  # pyfltr: allow-comment
                    refresh_statusline = True
                    result = await run_file_operation(
                        ownership.move, target, previous=previous, successor=successor, source=source, root=root
                    )
                    if result is None:
                        raise ActionableError(
                            Check.OWNER.explain(f"session {target}の所有者が並行更新されました"),
                            next_action="listで現在の委譲元を確かめ、必要な引き取りだけ再実行する",
                        )
                    received.append({"session_id": target, "owner": successor})
        finally:
            if refresh_statusline and not inspect:
                statusline_current = await run_file_operation(ownership.refresh_statusline, root)
        response: _HandoffResponse = {"sessions": received, "skipped": skipped}
        caller_root, _writer = manager.status_owner()
        if caller_root is not None:
            response["root_session_id"] = caller_root
        if not statusline_current and received:
            response["warnings"] = [
                "移譲は確定しましたがstatusLineの参照を更新できませんでした。"
                f"同じ会話で transfer_ownership に session_id={received[0]['session_id']} を渡して表示を復元してください。"
            ]
        return response
