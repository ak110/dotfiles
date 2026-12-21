"""状態ファイルの書込主体が持つ、終了結果と通知の保存・回収。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import logging
import pathlib
from typing import TYPE_CHECKING, Any

from agent_toolkit._agents_server import (
    result_types,
    retained_results,
    status_descendants,
)
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._agents_server.notice_inbox import PendingNotice, consume_notices, read_notices
from agent_toolkit._agents_server.retained_results import read_retained_result, take_result
from agent_toolkit._agents_server.shared_layout import (
    results_directory,
    valid_session_id,
)
from agent_toolkit._agents_server.shared_roots import StatusFileIdentity, resolve_host_writer
from agent_toolkit._agents_server.state import (
    TERMINAL_STATUSES,
    RegistryResumeState,
    SessionResumeState,
    SessionState,
    terminal_result_payload,
)
from agent_toolkit._agents_server.status_rows import _serialize_retained_session
from agent_toolkit._agents_server.wait_targets import release_wait_target
from agent_toolkit._common import session_launchers, session_registry
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.status-file")


class StatusResults:
    """書込主体の終了結果と通知の保存・回収。  pyfltr: allow-comment"""

    if TYPE_CHECKING:
        _identity: StatusFileIdentity
        _state_root: pathlib.Path | None
        _projection_path: pathlib.Path
        _sessions: dict[str, SessionState]
        _expired_sessions: dict[str, SessionResumeState]
        _published_results: set[str]
        _missing_end_reported: set[tuple[str, object]]
        _write_lock: asyncio.Lock
        _legacy_scan: retained_results.LegacyScan

        @property
        def root_session_id(self) -> str: ...
        @property
        def sessions(self) -> dict[str, SessionState]: ...
        @property
        def expired_sessions(self) -> dict[str, SessionResumeState]: ...
        def launcher_session_id(self) -> str | None: ...

    def retain_result(self, session: SessionState | SessionResumeState) -> None:
        if (
            session.finalized_at is not None
            and session.status in {"completed", "failed", "interrupted"}
            and not session.result_delivered
        ):
            self._write_terminal_result(session)

    async def retain_result_async(self, session: SessionState | SessionResumeState) -> None:
        async with self._write_lock:
            turn = session.turn_seq, session.finalized_at
            if (
                session.finalized_at is not None
                and session.status in TERMINAL_STATUSES
                and not session.result_delivered
                and await self.result_state_async(session.session_id, session=session) == "unpublished"
                and turn == (session.turn_seq, session.finalized_at)
                and session.finalized_at is not None
            ):
                await self._write_terminal_result_async(session)

    def _expose_legacy_slots(self, sessions: set[str] | None = None) -> None:
        directory = results_directory(self.root_session_id, self._state_root)
        self._legacy_scan.expose(
            directory, self._identity.file_name, sessions=sessions, interval=status_descendants._DESCENDANT_RESCAN_SECONDS
        )

    def _result_path(self, session_id: str) -> pathlib.Path:
        if not valid_session_id(session_id):
            raise ValueError(Check.MISTAKE.explain(f"invalid session_id: {session_id}"))
        return results_directory(self.root_session_id, self._state_root) / f"{session_id}.json"

    async def _discard_delivered_async(self, session: SessionState | SessionResumeState) -> None:
        if session.finalized_at is None:
            return
        end = session.turn_seq, session.finalized_at
        if await self.result_state_async(session.session_id, session=session) != "consumed":
            await run_file_operation(self.delete_result, session.session_id, collector="status-sync", expected_end=end)

    async def delete_result_async(
        self, session_id: str, *, collector: str, expected_end: retained_results.ResultEnd | None = None
    ) -> bool:
        async with self._write_lock:
            return await run_file_operation(self.delete_result, session_id, collector=collector, expected_end=expected_end)

    def stopped_result_writer(self, session_id: str, root: str) -> StatusFileIdentity:
        path = session_registry.registry_directory(self._state_root) / f"{session_id}.json"
        launcher = session_launchers.read_launcher(path)
        if launcher is None and root == self.root_session_id:
            return self._identity
        if launcher is None or launcher == root:
            return StatusFileIdentity(root, "root.json", None)
        return resolve_host_writer(StatusFileIdentity(root, f"{launcher}.json", launcher), self._state_root)

    async def discard_stopped_session_async(
        self, session: SessionResumeState, *, expected_owner: tuple[str | None, int | None]
    ) -> None:
        root = self.root_session_id
        owner = self._identity.file_name
        if isinstance(session, RegistryResumeState) and session.result_root_session_id is not None:
            root = session.result_root_session_id
            owner = session.result_owner_status_file
        async with self._write_lock:
            forget_session = await run_file_operation(
                retained_results.discard_stopped_session,
                root,
                session.session_id,
                owner,
                through_turn=session.turn_seq,
                finalized_at=session.finalized_at,
                state_root=self._state_root,
                expected_owner=expected_owner,
            )
            if forget_session and (root, owner) == (self.root_session_id, self._identity.file_name):
                self._published_results.discard(session.session_id)

    async def result_state_async(
        self, session_id: str, *, session: SessionState | SessionResumeState | None = None
    ) -> result_types.ResultState:
        session = session or self._sessions.get(session_id) or self._expired_sessions.get(session_id)
        if session is not None and session.finalized_at is not None:
            end = session.turn_seq, session.finalized_at
            path = self._result_path(session_id)
            if isinstance(session, RegistryResumeState) and session.result_root_session_id is not None:
                path = results_directory(session.result_root_session_id, self._state_root) / path.name
            observed = await run_file_operation(retained_results.result_state, path, end)
            return observed if end == (session.turn_seq, session.finalized_at) else "unpublished"
        return "unpublished"

    async def take_result_async(
        self, session_id: str, *, collector: str, expected_turn_seq: int | None = None, expected_finalized_at: str | None = None
    ) -> tuple[dict[str, Any] | None, str | None]:
        """結果の排他回収を待ち、公開管理表をloop上で更新する。  pyfltr: allow-comment"""
        async with self._write_lock:
            result = await retained_results.take_for_response(
                self.root_session_id,
                session_id,
                self._identity.file_name,
                collector=collector,
                state_root=self._state_root,
                expected_turn_seq=expected_turn_seq,
                expected_finalized_at=expected_finalized_at,
            )
            if result[0] is not None:
                self._published_results.discard(session_id)
            return result

    async def read_notices_async(self, session_id: str) -> list[PendingNotice]:
        return await run_file_operation(self.read_notices, session_id)

    async def take_notices_async(self, session_id: str) -> list[dict[str, str]]:
        return consume_notices(await self.read_notices_async(session_id))

    def delete_result(self, session_id: str, *, collector: str, expected_end: retained_results.ResultEnd | None = None) -> bool:
        path = self._result_path(session_id)
        if expected_end is None:
            payload, error = self.take_result(session_id, collector=collector)
            if error is not None:
                raise OSError(error)
            return payload is not None
        removed = retained_results.discard_result(path, self._identity.file_name, expected_end)
        self._published_results.discard(session_id)
        if removed:
            _LOG.info("result_deleted session_id=%s writer=%s collector=%s", session_id, self._identity.file_name, collector)
        return removed

    def delete_wait_target(self, session_id: str) -> None:
        """自身の書込主体が登録した待機対象を明示破棄する。  pyfltr: allow-comment"""
        release_wait_target(self.root_session_id, self._identity.file_name, session_id, self._state_root)

    def result_exists(self, session_id: str) -> bool:
        path = self._result_path(session_id)
        return path.is_file() or any(path.parent.glob(f"{session_id}.*.json"))

    def read_result(self, session_id: str, *, expected_turn_seq: int | None = None) -> retained_results.ReadResult | None:
        self._result_path(session_id)
        payload = read_retained_result(self.root_session_id, session_id, self._state_root, expected_turn_seq=expected_turn_seq)
        return retained_results.checked_result(payload)

    def take_result(self, session_id: str, *, collector: str) -> tuple[dict[str, Any] | None, str | None]:
        result = take_result(
            self.root_session_id,
            session_id,
            self._identity.file_name,
            collector=collector,
            state_root=self._state_root,
        )
        if result[0] is not None:
            self._published_results.discard(session_id)
        return result

    def result_state(self, session_id: str) -> result_types.ResultState:
        session = self.sessions.get(session_id) or self.expired_sessions.get(session_id)
        if session is None:
            return "published" if self.result_exists(session_id) else "unpublished"
        if session.finalized_at is None or session.result_delivered:
            return "unpublished"
        return retained_results.result_state(self._result_path(session_id), (session.turn_seq, session.finalized_at))

    def take_notices(self, session_id: str) -> list[dict[str, str]]:
        """待機対象sessionの正常な通知を回収する。  pyfltr: allow-comment"""
        return consume_notices(self.read_notices(session_id))

    def read_notices(self, session_id: str) -> list[PendingNotice]:
        return read_notices(
            self._identity.root_session_id,
            session_id,
            self._state_root,
            recipient_session_id=self.launcher_session_id(),
            owner_status_file=self._projection_path.name,
        )

    def _write_terminal_results(self) -> None:
        for session in self._sessions.values():
            if session.result_delivered:
                if session.finalized_at is not None:
                    self.delete_result(
                        session.session_id, collector="status-sync", expected_end=(session.turn_seq, session.finalized_at)
                    )
                continue
            if not session.result_available:
                continue
            if self.result_state(session.session_id) == "consumed":
                session.result_delivered = True
                self._published_results.discard(session.session_id)
                continue
            self._write_terminal_result(session)

    def _write_terminal_result(self, session: SessionState | SessionResumeState) -> None:
        payload = self._result_payload(session)
        if retained_results.skip_missing_end(session.session_id, payload, self._identity.file_name, self._missing_end_reported):
            return
        retained_results.publish_result(self._result_path(session.session_id), payload)
        self._published_results.add(session.session_id)
        _LOG.info("result_written session_id=%s writer=%s", session.session_id, self._identity.file_name)

    def _result_payload(self, session: SessionState | SessionResumeState) -> result_types.StoredResult:
        return {
            **terminal_result_payload(session),
            "owner_status_file": self._identity.file_name,
            "session": _serialize_retained_session(session),
        }

    async def _write_terminal_result_async(self, session: SessionState | SessionResumeState) -> None:
        payload = self._result_payload(session)
        if retained_results.skip_missing_end(session.session_id, payload, self._identity.file_name, self._missing_end_reported):
            return
        path = self._result_path(session.session_id)

        async def write_and_reflect() -> None:
            await run_file_operation(retained_results.publish_result, path, payload)
            self._published_results.add(session.session_id)
            if session.result_delivered and (session.turn_seq, session.finalized_at) == (
                payload["turn_seq"],
                payload["finalized_at"],
            ):
                await self._discard_delivered_async(session)
            _LOG.info("result_written session_id=%s writer=%s", session.session_id, self._identity.file_name)

        await finish_task(asyncio.create_task(write_and_reflect()))
