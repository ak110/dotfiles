"""移譲で受け取った会話の生I/Oを取り込み、取り込まない生I/Oと移していない資源を元の世代で閉じる。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import pathlib
import weakref
from abc import abstractmethod
from typing import TYPE_CHECKING, Any

from agent_toolkit._agents_server import retained_results, service_io, service_state, service_transport, shared_layout
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.service_claude_io import SdkResource
from agent_toolkit._common import session_registry

if TYPE_CHECKING:
    from agent_toolkit._agents_server.service_context import Conversation, ServiceManagers

_LOG = logging.getLogger("agent-toolkit.agents-server.service")


class ServiceAdoption:
    if TYPE_CHECKING:
        directory: pathlib.Path
        managers: ServiceManagers
        _runtime: service_io.Runtime | None
        _locks: weakref.WeakValueDictionary[str, asyncio.Lock]
        _moving: dict[str, asyncio.Task[dict]]
        _ended_sdk_clients: dict[str, Any]
        _pending_adoptions: dict[str, dict]

        @abstractmethod
        def _conversation(self, identifier: str) -> tuple[str, Conversation] | None: ...
        @abstractmethod
        def _client(self, backend: Any, identifier: str) -> Any: ...

    async def _close_unmoved_client(self, identifier: str) -> bool:
        """会話を離れた終了済みの会話のうち、移譲の印を付けたまま移していないSDK資源を元の世代で閉じる。  pyfltr: allow-comment

        移譲の印を付けた資源は所有taskが切断せずに終わるため、移す前に保持期限の解放などで会話が離れると、
        CLIを切断する主体が残らない。参照だけを捨てると、CLIは元の世代の子として残り、
        元の世代も資源の回収を待って終了しない（2026-12-07、euryaleのsession bb448500のCLIが解放後も残った）。
        所有が別の世代へ移った資源は移した先が使うため閉じない。戻り値は参照を捨ててよいか。
        登録の無い資源は、別のプロセスの元の世代ではRPCの失敗として返り、例外の型からは区別できない。
        失敗した時は、登録が無いか解放済みの時だけ成功するdiscardで、閉じ終えたかを確かめる。
        """
        client = self._ended_sdk_clients.get(identifier)
        if not isinstance(client, SdkResource) or not client.transferred:
            return True
        if (moving := self._moving.get(identifier)) is not None and not moving.done():
            return False
        resource = client.resource
        try:
            if not resource.local and not service_transport.process_alive(resource.origin.get("process")):
                return True
            if not await resource.operation(
                "transfer", expected_owner=resource.runtime.owner, new_owner=resource.runtime.owner
            ):
                return True
            await client.disconnect()
        except (KeyError, OSError, EOFError, RuntimeError) as error:
            with contextlib.suppress(OSError, EOFError, RuntimeError):
                await resource.operation("discard")
                return True
            _LOG.warning(
                "移していない終了済みの会話の資源を閉じられないため、次の巡回で再試行します: session=%s 資源=%s %s: %s",
                identifier,
                resource.identifier,
                type(error).__name__,
                error,
            )
            return False
        _LOG.warning(
            "移していないまま会話を離れた終了済みの委譲先のCLIを元の世代で閉じました: session=%s 資源=%s",
            identifier,
            resource.identifier,
        )
        return True

    async def _retry_adoptions(self) -> None:
        for identifier in tuple(self._pending_adoptions):
            lock = self._locks.setdefault(identifier, asyncio.Lock())
            if not lock.locked():
                async with lock:
                    await self._finish_adoption(identifier)

    async def _reclaim_unadopted(self, packet: dict) -> bool:
        assert self._runtime is not None
        descriptor = packet["resource"]
        resource = service_io.Resource.attach(self._runtime, descriptor)
        if (snapshot := packet.get("session")) is not None and not service_transport.process_alive(resource.origin["process"]):
            return bool(descriptor.get("closed")) or await self._ended_unadopted(snapshot)
        if not descriptor.get("closed"):
            try:
                await resource.operation("release")
            except KeyError, OSError, EOFError, RuntimeError:
                # 前回の応答だけを失った場合、releaseは解放済みの資源を拒む。  pyfltr: allow-comment
                # discardは未解放や所有者違いなら失敗し、解放済みか登録がなければ成功する。  pyfltr: allow-comment
                _LOG.debug("未取り込み資源の解放結果を確認します: %s", resource.identifier, exc_info=True)
            else:
                descriptor["closed"] = True
        try:
            await resource.operation("discard")
        except OSError, EOFError, RuntimeError:
            if not descriptor.get("closed") or service_transport.process_alive(resource.origin["process"]):
                _LOG.warning("未取り込み資源の回収を再試行します: %s", resource.identifier, exc_info=True)
                return False
        return True

    async def _reclaim_superseded(self, packet: dict, session: Any) -> bool:
        """取り込む前に別のCLIで次のturnが始まった会話の、旧世代に残る未取り込みのraw資源を閉じる。  pyfltr: allow-comment

        取り込みが初期化の期限で失敗すると旧資源は保留のまま残り、その間の追送は新しいCLIで会話を再開する。
        旧資源を閉じずに保留だけを外すと、旧CLIは解放済みの会話の子として元の世代に残り、
        元の世代も資源の回収を待って終了しない（2026-12-08、euryaleのlane-13のClaude CLIが約5時間半残った）。
        """
        if await self._reclaim_unadopted(packet):
            return True
        _LOG.warning(
            "置き換わった未取り込み資源を閉じられないため、次の巡回で再試行します: session=%s pid=%s cwd=%s 元の世代=%s",
            session.session_id,
            packet["resource"].get("pid"),
            session.cwd,
            packet["resource"]["origin"].get("generation"),
        )
        return False

    async def _ended_unadopted(self, snapshot: dict) -> bool:
        session = service_state.restore(snapshot)
        if (
            not session.terminal
            or session.awaiting_auto_resume
            or session.turn_start_ambiguous
            or session.effort_resuming
            or session.effort_resume_turn == session.turn_seq
            or (session.executor_process is not None and session.executor_process.exists())
        ):
            return False
        state_root = self.directory.parent.parent
        resolution = await run_file_operation(session_registry.resolve, session.session_id, state_root=state_root)
        if (
            resolution.state in {session_registry.Resolution.RUNNING, session_registry.Resolution.UNREADABLE}
            or resolution.resume_pending
            or resolution.recorded_turn_seq not in {None, session.turn_seq}
            or any(process.exists() for process in resolution.executor_processes)
        ):
            return False
        if session.result_delivered or (not session.result_available and session.finalized_at is None):
            return True
        root, finalized = resolution.owner_root_session_id, session.finalized_at
        if root is None or finalized is None:
            return False
        path = shared_layout.results_directory(root, state_root) / f"{session.session_id}.json"
        return await run_file_operation(retained_results.result_state, path, (session.turn_seq, finalized)) == "consumed"

    async def _finish_adoption(self, identifier: str) -> None:
        """移譲で受け取ったsessionのraw資源を取り込み、状態を保存してから制御を受け付ける。

        保存の失敗などで残った取り込み待ちは、本体が保持期限や会話の回収で解放された後も残る。
        取り込み済みのraw資源は本体の解放が回収し、再開情報は会話のコンテキストに残るため、失うものはなく待ちを終える。
        元のbrokerが終了していれば、実行と未受領結果が残っていないときだけ待ちを終える。  pyfltr: allow-comment
        """
        packet = self._pending_adoptions.get(identifier)
        if packet is None:
            return
        found = self._conversation(identifier)
        if found is None:
            if packet["resource"] is not None and not await self._reclaim_unadopted(packet):
                return
            conversation = self.managers.conversations.get(packet["parent"])
            if conversation is not None:
                conversation.manager._service_paused.discard(identifier)
            self._pending_adoptions.pop(identifier, None)
            return
        manager = found[1].manager
        with self.managers._bound(found[1]):
            session = manager.sessions[identifier]
            backend: Any = manager._backend(session.engine)
            client = self._client(backend, identifier)
            if packet["resource"] is not None and (client is None or client.transferred):
                await backend.adopt_session(session, packet["resource"], packet["auxiliary"])
                if packet["writer_session_id"] is not None:
                    backend._writer_session_ids[identifier] = packet["writer_session_id"]
            elif (
                packet["resource"] is not None
                and getattr(getattr(client, "resource", None), "identifier", None) != packet["resource"]["identifier"]
                and not await self._reclaim_superseded(packet, session)
            ):
                return

            packet["resource"] = None
            await manager.save_control_state()
            manager._service_paused.discard(identifier)
            self._pending_adoptions.pop(identifier, None)
