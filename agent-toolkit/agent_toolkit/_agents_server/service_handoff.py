from __future__ import annotations

import contextlib
import pathlib
from typing import TYPE_CHECKING, Any

from agent_toolkit._agents_server import delegation_ownership as ownership
from agent_toolkit._agents_server import shared_layout, shared_roots, wait_legacy
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._common import process_loop_session, session_activity, session_launchers, session_registry, status_reader
from agent_toolkit._common.next_action import ActionableError

if TYPE_CHECKING:
    from agent_toolkit._agents_server.manager import AgentsServerManager
    from agent_toolkit._agents_server.service_context import ServiceManagers


class ServiceHandoff:
    if TYPE_CHECKING:
        directory: pathlib.Path
        managers: ServiceManagers

    async def _require_predecessor(self, previous: str, successor: str, allowed_series: frozenset[str]) -> None:
        conversation = self.managers.conversations.get(previous)
        local_hosts = tuple(conversation.hosts.values()) if conversation is not None else ()
        status = await run_file_operation(session_activity.root_activity, previous, state_root=self.directory.parent.parent)
        if any(host.exists() for host in local_hosts) or status["status"] == "稼働中":
            raise ActionableError(
                f"前任の会話 {previous} が稼働中です",
                next_action="前任の会話を終了し、同じ前任を指定して再実行する",
            )
        if not local_hosts and status["status"] != "終了" and previous not in allowed_series:
            raise ActionableError(
                f"前任の会話 {previous} の終了を確認できず、後任 {successor} と同じ交代系列にもありません",
                next_action="前任の終了を確かめるか、process-loopのランチャーが起動した後任から引き取る",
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

    def _previous_wait_route(self, previous: str) -> tuple[str, str]:
        """前任が待機に使った経路を、生きている会話か、待機側と同じ永続索引から復元する。  pyfltr: allow-comment"""
        origin = self.managers.conversations.get(previous)
        if origin is not None:
            root, writer = origin.manager.status_owner()
            if root and writer:
                return root, writer
        try:
            identity = shared_roots.persisted_wait_identity(previous, self.directory.parent.parent)
        except (OSError, ValueError) as error:
            raise ActionableError(
                f"前任 {previous} の待機の経路を索引から読めないため、移譲を確定していません: {error}",
                next_action="前任の会話のルート索引と状態ディレクトリの読取権限を確かめ、同じ移譲を再実行する",
            ) from error
        if identity is None:
            raise ActionableError(
                f"前任 {previous} の待機の経路を確定できないため、移譲を確定していません",
                next_action="前任の会話のルート索引と書込主体索引を確かめ、同じ移譲を再実行する",
            )
        return identity.root_session_id, identity.file_name

    async def _check_grandchild(self, successor: str, previous: str, manager: AgentsServerManager) -> None:
        logical = await run_file_operation(ownership.lookup, previous, self.directory.parent.parent)
        parent = logical.owner if logical is not None else await run_file_operation(self._physical_parent, previous)
        if parent != successor:
            raise ActionableError(
                f"{previous} は呼出元の子ではありません",
                next_action="前任の会話からの引き取りなら predecessor_session_id を指定して再実行する",
            )
        middle = manager.sessions.get(previous)
        if middle is not None and not middle.terminal and not middle.turn_completed:
            active = True
        elif middle is None:
            resolution = await run_file_operation(session_registry.resolve, previous, state_root=self.directory.parent.parent)
            active = resolution.state is session_registry.Resolution.RUNNING
        else:
            active = False
        if active:
            raise ActionableError(
                f"中間の子 {previous} がturnを実行中です",
                next_action="中間の子のturn終了を待つか、認可済みならkillしてから再実行する",
            )

    async def _handoff_sessions(
        self,
        successor: str,
        manager: AgentsServerManager,
        *,
        predecessor: str | None,
        identifier: str | None,
        inspect: bool = False,
    ) -> dict[str, Any]:
        if (
            predecessor == successor
            or predecessor is None
            and identifier is None
            or any(not shared_layout.valid_session_id(value) for value in (predecessor, identifier) if value is not None)
        ):
            raise ActionableError(
                "引き取り元の会話IDまたは対象session_idが不正です",
                next_action="前任の会話ID、孫のsession_id、または前任と対象の両方を渡す",
            )
        root = self.directory.parent.parent
        series: frozenset[str] = frozenset()
        if predecessor is not None:
            series = await run_file_operation(process_loop_session.rotation_predecessors, successor, state_root=root)
            await self._require_predecessor(predecessor, successor, series)
        if identifier is None:
            assert predecessor is not None
            recorded = await run_file_operation(session_registry.delegation_children, state_root=root)
            old = self.managers.conversations.get(predecessor)
            local = set() if old is None else old.started_children - old.manager.stopped_sessions.keys()
            assigned = await run_file_operation(ownership.children, predecessor, root)
            targets = sorted(set(recorded.get(predecessor, ())) | local | {row.session_id for row in assigned})
        else:
            targets = [identifier]
        received = []
        skipped = []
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
                    if observed.released_reason == "stopped" or previous is None:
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
                    elif previous != predecessor:
                        if identifier is not None and previous in series:
                            await self._require_predecessor(previous, successor, series)
                        else:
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
                    # 旧版の後任は所有の行の待機runだけを探すため、前任の経路の退避先を足す。  # pyfltr: allow-comment
                    previous_waiter = (
                        await run_file_operation(self._previous_wait_route, previous) if existing is not None else source
                    )
                    async with wait_legacy.predecessor_wait_lock(previous_waiter, root):
                        try:
                            wait_stashes = await run_file_operation(wait_legacy.pending_stashes, previous_waiter, target, root)
                        except OSError as error:
                            raise ActionableError(
                                f"session {target}の前任の待機runを列挙できないため、移譲を確定していません: {error}",
                                next_action="前任の状態ディレクトリの読取権限を確かめ、同じ移譲を再実行する",
                            ) from error
                        refresh_statusline = True
                        result = await run_file_operation(
                            ownership.move,
                            target,
                            previous=previous,
                            successor=successor,
                            source=source,
                            wait_stashes=wait_stashes,
                            root=root,
                        )
                    if result is None:
                        raise ActionableError(
                            f"session {target}の所有者が並行更新されました",
                            next_action="listで現在の委譲元を確かめ、必要な引き取りだけ再実行する",
                        )
                    received.append({"session_id": target, "owner": successor})
        finally:
            if refresh_statusline and not inspect:
                statusline_current = await run_file_operation(ownership.refresh_statusline, root)
        response: dict[str, Any] = {"sessions": received, "skipped": skipped}
        caller_root, _writer = manager.status_owner()
        if caller_root is not None:
            response["root_session_id"] = caller_root
        if not statusline_current and received:
            response["warnings"] = [
                "移譲は確定しましたがstatusLineの参照を更新できませんでした。"
                f"同じ会話で transfer_ownership に session_id={received[0]['session_id']} を渡して表示を復元してください。"
            ]
        return response
