"""agents_serverのsession状態を、Claude Codeのstatuslineと`atk agents`のCLIが読む状態ファイルへ出力する。

状態ファイルは書込主体ごとに`<状態ディレクトリ>/<ルートsession識別子>/<書込主体>.json`へ置き、生存の印を定期的に更新する。
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import pathlib
import time
from typing import Any

from agent_toolkit._agents_server import context_usage, load_breakdown, result_projection, retained_results, turn_state
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._agents_server.notice_inbox import PendingNotice, consume_notices, read_notices
from agent_toolkit._agents_server.retained_results import read_retained_result, take_result
from agent_toolkit._agents_server.shared_layout import (
    RESERVED_DIRECTORY_NAMES,
    hosts_directory,
    list_root_session_ids,
    list_status_files,
    notices_directory,
    result_session_id,
    results_directory,
    status_directory,
    valid_session_id,
    wait_targets_directory,
)
from agent_toolkit._agents_server.shared_roots import PROCESS_ROOT_PREFIX, StatusFileIdentity, resolve_host_writer
from agent_toolkit._agents_server.shared_sweep import sweep_stale_shared_state
from agent_toolkit._agents_server.state import (
    RESULT_RETENTION_SECONDS,
    TERMINAL_STATUSES,
    RegistryResumeState,
    SessionResumeState,
    SessionState,
    fast_mode_fields,
    has_uncollected_result,
    local_now,
    terminal_result_payload,
)
from agent_toolkit._agents_server.wait_targets import release_wait_target
from agent_toolkit._common import display_time, interval_gate, quota_failure, session_launchers, session_registry, status_reader
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.process_identity import ProcessPayload
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.status-file")

HEARTBEAT_INTERVAL_SECONDS = 30
_DESCENDANT_RESCAN_SECONDS = 1.0
HEARTBEAT_EXPIRY_SECONDS = status_reader.HEARTBEAT_EXPIRY_SECONDS
SHARED_SWEEP_INTERVAL_SECONDS = 24 * 60 * 60
"""起動時の共有状態の期限掃引の間隔。

掃引は全rootと登録簿の全件を読み、2026-11-19の実測（root 194、登録簿1,605件）で1回0.4〜0.9 CPU秒かかった。
保持期限（7日）に対し1日遅れても回収の結果は変わらないため、ホストのいずれかの起動が1日1回だけ行う。
"""


def _sweep_shared_state(keep_root_session_id: str, state_root: pathlib.Path | None) -> None:
    root = _state_paths.state_dir() if state_root is None else state_root
    if interval_gate.claim(root / "sweeps" / "agents-server-activation", interval_seconds=SHARED_SWEEP_INTERVAL_SECONDS):
        sweep_stale_shared_state(keep_root_session_id=keep_root_session_id, state_root=state_root)


def live_writer_holds_session(
    session_id: str,
    state_root: pathlib.Path | None = None,
    *,
    recorded_root: str | None = None,
) -> bool:
    cutoff = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=HEARTBEAT_EXPIRY_SECONDS)

    def has_writer(root_session_id: str) -> bool:
        for path in list_status_files(root_session_id, state_root):
            entry = _read_live_status_file(path, cutoff)
            if entry is not None and any(child == session_id for child, _ in entry[1]):
                return True
        return False

    # 登録時と別のrootが保持している場合や、先行照会の後に反映された場合も従来の走査で検出する。pyfltr: allow-comment
    if (
        recorded_root is not None
        and valid_session_id(recorded_root)
        and recorded_root not in RESERVED_DIRECTORY_NAMES
        and has_writer(recorded_root)
    ):
        return True
    return any(has_writer(root_session_id) for root_session_id in list_root_session_ids(state_root))


class ProjectionWriteError(OSError):
    pass


class StatusFileWriter:
    def __init__(
        self,
        sessions: dict[str, SessionState],
        identity: StatusFileIdentity,
        *,
        state_root: pathlib.Path | None = None,
        aggregate_seconds: float = 1.0,
        expired_sessions: dict[str, SessionResumeState] | None = None,
        reuse_projection_rows: bool = False,
    ) -> None:
        self._sessions = sessions
        # 回収競合で起動を保留した直接の子。表示だけに使い、登録簿や結果を書かない。
        self._recovering: dict[str, SessionState] = {}
        self._expired_sessions: dict[str, SessionResumeState] = {} if expired_sessions is None else expired_sessions
        self._identity = identity
        self._state_root = state_root
        self._directory = status_directory(identity.root_session_id, state_root)
        self._path = self._directory / identity.file_name

        self._projection_path = self._path
        self._aggregate_seconds = aggregate_seconds
        self._flush_handle: asyncio.TimerHandle | None = None
        self._retention_handle: asyncio.TimerHandle | None = None

        self._published_results: set[str] = set()
        self._missing_end_reported: set[tuple[str, object]] = set()
        self._next_status_sweep = 0.0
        self._legacy_scan = retained_results.LegacyScan()
        self._descendants = _DescendantFiles(self._directory)
        self._rows: dict[str, tuple[SessionState | SessionResumeState, dict[str, Any]]] | None = (
            {} if reuse_projection_rows else None
        )
        self._projected_host_session_id: str | None = None
        self._written: tuple[dict[str, Any], float, tuple[int, int, int, int] | None] | None = None
        self._active = False
        self._write_lock = asyncio.Lock()
        self._flush_tasks: set[asyncio.Task[None]] = set()

    @property
    def state_root(self) -> pathlib.Path | None:
        return self._state_root

    @property
    def path(self) -> pathlib.Path:
        return self._path

    @property
    def root_session_id(self) -> str:
        return self._identity.root_session_id

    def launcher_session_id(self) -> str | None:
        host_session_id = self._resolve_host_session_id()
        if host_session_id is not None:
            return host_session_id
        root_session_id = self.root_session_id
        return None if root_session_id.startswith(PROCESS_ROOT_PREFIX) else root_session_id

    async def launcher_session_id_async(self) -> str | None:
        host = await self._host_session_id_async()
        if host is not None:
            return host
        return None if self.root_session_id.startswith(PROCESS_ROOT_PREFIX) else self.root_session_id

    async def _host_session_id_async(self) -> str | None:
        host = await run_file_operation(self._resolve_host_session_id)
        if host is not None and host != self._identity.host_session_id:
            self._projected_host_session_id = host
        return host

    @property
    def sessions(self) -> dict[str, SessionState]:
        return self._sessions

    @property
    def expired_sessions(self) -> dict[str, SessionResumeState]:
        """保持期限で本体を解放したsessionの再開状態を返す。稼働中の子孫を持つ祖先の表示に使う。"""
        return self._expired_sessions

    def activate(self) -> None:
        try:
            _sweep_shared_state(self.root_session_id, self._state_root)
        except OSError as exc:
            _LOG.warning("共有状態の期限掃引を開始できませんでした: error=%s", exc)
        self._active = True
        self._remove_owned_and_expired_files()
        self.flush()

    def schedule_session(self, _identifier: str, /) -> None:
        self.schedule()

    def schedule(self) -> None:
        if not self._active or self._flush_handle is not None:
            return
        loop = asyncio.get_running_loop()
        self._flush_handle = loop.call_later(self._aggregate_seconds, self._flush_scheduled)

    def _flush_scheduled(self) -> None:
        if not self._active:
            return
        if self._flush_handle is not None:
            self._flush_handle.cancel()
        self._flush_handle = None
        task = asyncio.create_task(self._flush_scheduled_async())
        self._flush_tasks.add(task)
        task.add_done_callback(self._flush_tasks.discard)

    async def _flush_pending(self) -> None:
        await self.flush_async()

    async def _flush_scheduled_async(self) -> None:
        try:
            await self._flush_pending()
        except OSError:
            _LOG.exception(
                "予約した共有状態の保存に失敗しました。次の状態更新またはheartbeatで再試行します: writer=%s sessions=%s",
                self._path,
                sorted(self._sessions),
            )

    def flush(self) -> None:
        if not self._active:
            return
        self._flush_handle = None
        self._remove_stale_status_files()
        for session in self._sessions.values():
            session.publish_registration()
        self._expose_legacy_slots()
        self._write_terminal_results()
        visible, now, payload = self._projection()
        self._write_projection(payload)
        self._schedule_retention(visible, now)

    async def activate_async(self) -> None:
        await self._sweep_expired_shared_state()
        self._active = True
        await run_file_operation(self._remove_owned_and_expired_files)
        await self.flush_async()

    async def _sweep_expired_shared_state(self) -> None:
        try:
            await run_file_operation(_sweep_shared_state, self.root_session_id, self._state_root)
        except OSError as exc:
            _LOG.warning("共有状態の期限掃引を開始できませんでした: error=%s", exc)

    async def flush_sessions(self, _identifiers: set[str], /) -> None:
        await self.flush_async()

    async def flush_heartbeat(self) -> None:
        await self.flush_async()

    async def flush_async(self) -> None:
        async with self._write_lock:
            if not self._active:
                return
            if self._flush_handle is not None:
                self._flush_handle.cancel()
                self._flush_handle = None
            if time.monotonic() >= self._next_status_sweep:
                await run_file_operation(self._remove_stale_status_files)
            for session in tuple(self._sessions.values()):
                await session.drain_registration()
                await session.publish_registration_async()
            await run_file_operation(self._expose_legacy_slots)
            result_states: dict[str, str] = {}
            for session in tuple(self._sessions.values()):
                if session.result_delivered:
                    await self._discard_delivered_async(session)
                elif session.result_available:
                    turn = session.turn_seq, session.finalized_at
                    result_state = await self.result_state_async(session.session_id)
                    if turn != (session.turn_seq, session.finalized_at) or not session.result_available:
                        continue
                    if result_state == "consumed":
                        session.result_delivered = True
                        self._published_results.discard(session.session_id)
                    elif result_state != "published":
                        await self._write_terminal_result_async(session)
                        result_states[session.session_id] = await self.result_state_async(session.session_id)
                    else:
                        result_states[session.session_id] = result_state
            live_hosts = (
                await run_file_operation(self._descendants.live_hosts, self._projection_path)
                if self._has_ancestors()
                else set()
            )
            for session in tuple(self._sessions.values()):
                if session.result_available and not session.result_delivered and session.session_id not in result_states:
                    result_states[session.session_id] = await self.result_state_async(session.session_id)
            host_session_id = await self._host_session_id_async()
            visible, now, payload = self._projection(live_hosts, result_states, host_session_id)
            await run_file_operation(self._write_projection, payload)
            self._schedule_retention(visible, now)

    async def drain(self, *, cancel_scheduled: bool = False) -> None:
        await finish_task(asyncio.create_task(self._drain(cancel_scheduled=cancel_scheduled)))

    async def _drain(self, *, cancel_scheduled: bool) -> None:
        if cancel_scheduled:
            for handle in (self._flush_handle, self._retention_handle):
                if handle is not None:
                    handle.cancel()
            self._flush_handle = None
            self._retention_handle = None
        error: BaseException | None = None
        while self._flush_tasks:
            tasks = tuple(self._flush_tasks)
            results = await asyncio.gather(*tasks, return_exceptions=True)

            self._flush_tasks.difference_update(tasks)
            for result in results:
                if error is None and isinstance(result, BaseException):
                    error = result
        async with self._write_lock:
            results = await asyncio.gather(
                *(session.drain_registration() for session in tuple(self._sessions.values())), return_exceptions=True
            )
            for result in results:
                if error is None and isinstance(result, BaseException):
                    error = result
        if error is not None:
            raise error

    def show_recovery_wait(self, previous: SessionResumeState) -> None:
        if (waiting := self._recovering.get(previous.session_id)) is not None and waiting.turn_seq == previous.turn_seq:
            return
        waiting = SessionState(
            session_id=previous.session_id,
            cwd=previous.cwd,
            engine=previous.engine,
            model=previous.model,
            effort=previous.effort,
            fast_mode=previous.fast_mode,
            model_type=previous.model_type,
            model_override_record=previous.model_override_record,
            launch_kind=previous.launch_kind,
            startup_profile=previous.startup_profile,
            turn_seq=previous.turn_seq,
            announced=True,
            status=previous.status,
            started_at=previous.started_at or previous.updated_at or local_now(),
            last_action="中断結果の回収後に同じ会話を自動で再開する",
        )
        session_registry.LaunchInfo.of(previous).apply_to(waiting)
        self._recovering[previous.session_id] = waiting
        self.schedule()

    def clear_recovery_wait(self, identifier: str) -> None:
        if self._recovering.pop(identifier, None) is not None:
            self.schedule()

    def _has_ancestors(self) -> bool:
        return bool(self._expired_sessions) or any(
            session.retention_deadline is not None or session.result_available for session in self._sessions.values()
        )

    def _projection(
        self,
        live_hosts: set[str] | None = None,
        result_states: dict[str, str] | None = None,
        host_session_id: str | None = None,
    ) -> tuple[list[SessionState | SessionResumeState], float, dict[str, Any]]:
        now = asyncio.get_running_loop().time()
        # 稼働中の子孫を持つsessionは、自身の結果回収と表示期限によらず祖先の行として残す。
        # 結果の再公開や期限の延長はせず、子孫の終了後の次回flushで通常の判定へ戻る。
        if live_hosts is None:
            live_hosts = self._descendants.live_hosts(self._projection_path) if self._has_ancestors() else set()
            host_session_id = self._resolve_host_session_id()
        if result_states is None:
            result_states = {key: self.result_state(key) for key in self._sessions}
        visible: list[SessionState | SessionResumeState] = [
            session
            for session in self._sessions.values()
            if (session.announced or session.session_id in self._recovering)
            and (
                session.session_id in live_hosts
                or (
                    (session.retention_deadline is None or session.retention_deadline > now)
                    and (
                        not session.result_available
                        or has_uncollected_result(session, result_states.get(session.session_id) == "consumed")
                    )
                )
            )
        ]
        visible.extend(waiting for key, waiting in self._recovering.items() if key not in self._sessions)
        visible.extend(
            session
            for session in self._expired_sessions.values()
            if session.session_id in live_hosts
            and session.session_id not in self._sessions
            and session.session_id not in self._recovering
            and session.started_at is not None
        )
        visible.sort(key=lambda session: display_time.iso_sort_key(session.started_at))
        payload: dict[str, Any] = {
            "version": 1,
            "host_session_id": host_session_id,
            "heartbeat_at": datetime.datetime.now().astimezone().isoformat(),
            "updated_at": _updated_at(visible),
            "writer_process": _writer_process_payload(),
            "sessions": self._projection_rows(visible),
        }
        if self._rows is not None:
            payload["aggregate_projection"] = True
        return visible, now, payload

    @load_breakdown.measure("projection_rows")
    def _projection_rows(self, visible: list[SessionState | SessionResumeState]) -> list[dict[str, Any]]:
        if self._rows is None:
            return [_serialize_session(session) for session in visible]
        rows = {}
        for session in visible:
            cached = self._rows.get(session.session_id)
            rows[session.session_id] = cached if cached and cached[0] is session else (session, _serialize_session(session))
        self._rows = rows
        return [row for _, row in rows.values()]

    @load_breakdown.measure("write_projection")
    def _write_projection(self, payload: dict[str, Any]) -> None:
        body = {key: value for key, value in payload.items() if key != "heartbeat_at"}
        now = time.monotonic()
        if (
            self._written is not None
            and self._written[0] == body
            and now - self._written[1] < HEARTBEAT_INTERVAL_SECONDS
            and self._written[2] is not None
            and self._written[2] == _file_stamp(self._projection_path)
        ):
            # 内容は既にディスクにあり、heartbeat_atは周期2回分（期限より短い）以内に更新される。  pyfltr: allow-comment
            return
        try:
            before = self._descendants.directory_stamp()
            atomic_write(self._projection_path, json.dumps(payload, ensure_ascii=False) + "\n")
            self._descendants.note_own_write(before)
            self._written = body, now, _file_stamp(self._projection_path)
        except OSError as error:
            _LOG.exception("表示用状態の保存に失敗しました: writer=%s sessions=%s", self._path, sorted(self._sessions))
            raise ProjectionWriteError(str(error)) from error

    def deactivate(self) -> None:
        self._active = False
        for handle in (self._flush_handle, self._retention_handle):
            if handle is not None:
                handle.cancel()
        self._flush_handle = None
        self._retention_handle = None
        self._remove_owned_and_expired_files()
        self._published_results.clear()
        if self._directory.exists() and not any(self._directory.iterdir()):
            self._directory.rmdir()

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
        self._legacy_scan.expose(directory, self._identity.file_name, sessions=sessions, interval=_DESCENDANT_RESCAN_SECONDS)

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

    async def result_state_async(self, session_id: str, *, session: SessionState | SessionResumeState | None = None) -> str:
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

    async def deactivate_async(self) -> None:
        self._active = False
        for handle in (self._flush_handle, self._retention_handle):
            if handle is not None:
                handle.cancel()
        self._flush_handle = None
        self._retention_handle = None
        await run_file_operation(self._remove_owned_and_expired_files)
        self._published_results.clear()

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
        """自身の書込主体が登録した待機対象を明示破棄する。"""
        release_wait_target(self.root_session_id, self._identity.file_name, session_id, self._state_root)

    def result_exists(self, session_id: str) -> bool:
        path = self._result_path(session_id)
        return path.is_file() or any(path.parent.glob(f"{session_id}.*.json"))

    def read_result(self, session_id: str, *, expected_turn_seq: int | None = None) -> dict[str, Any] | None:
        self._result_path(session_id)
        payload = read_retained_result(self.root_session_id, session_id, self._state_root, expected_turn_seq=expected_turn_seq)
        if (
            not isinstance(payload, dict)
            or payload.get("status") not in TERMINAL_STATUSES
            or not isinstance(payload.get("agent_message"), str)
            or not isinstance(payload.get("turn_seq"), int)
            or isinstance(payload.get("turn_seq"), bool)
            or not isinstance(payload.get("finalized_at"), str)
        ):
            return None
        return payload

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

    def result_state(self, session_id: str) -> str:
        session = self.sessions.get(session_id) or self.expired_sessions.get(session_id)
        if session is None:
            return "published" if self.result_exists(session_id) else "unpublished"
        if session.finalized_at is None or session.result_delivered:
            return "unpublished"
        return retained_results.result_state(self._result_path(session_id), (session.turn_seq, session.finalized_at))

    def take_notices(self, session_id: str) -> list[dict[str, str]]:
        """待機対象sessionの正常な通知を回収する。"""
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

    def _result_payload(self, session: SessionState | SessionResumeState) -> dict[str, Any]:
        payload = terminal_result_payload(session)
        payload["owner_status_file"] = self._identity.file_name
        payload["session"] = _serialize_retained_session(session)
        return payload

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

    def _remove_owned_and_expired_files(self) -> None:
        """自身の状態ファイルと保持期限を超えた通知だけを削除する。

        同名のファイルを、生存の印が有効なまま生存中の別プロセスが書いている場合は削除しない。
        同じ会話で起動単位が交代し旧起動単位が残ると（Claude Codeの`<会話ID>/root.json`）、削除は旧起動単位が
        所有するsessionを状態ファイルから削除し、そのsessionを書ける所有者がいないと誤って判定させるためである。
        この場合は自身の射影を`<書込主体>-p<pid>.json`へ書く。
        """
        if self._projection_path == self._path and _held_by_other_live_writer(self._path):
            self._projection_path = self._path.with_name(f"{self._path.stem}-p{os.getpid()}.json")
            _LOG.warning(
                "同名の状態ファイルを生存中の別プロセスが書いているため削除せず、別名へ書きます: path=%s projection=%s",
                self._path,
                self._projection_path,
            )
        self._projection_path.unlink(missing_ok=True)
        for path in self._directory.glob(f".{self._projection_path.name}.*.tmp"):
            # 同じ名前へ書く別の書込主体の一時ファイルは、列挙の後にrenameで消えることがある。
            path.unlink(missing_ok=True)
        results = results_directory(self.root_session_id, self._state_root)
        if results.exists() and not any(results.iterdir()):
            results.rmdir()
        cutoff = datetime.datetime.now(datetime.UTC).timestamp() - RESULT_RETENTION_SECONDS
        notices = notices_directory(self.root_session_id, self._state_root)
        if notices.exists():
            for path in notices.iterdir():
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
            if not any(notices.iterdir()):
                notices.rmdir()
        hosts = hosts_directory(self.root_session_id, self._state_root)
        if hosts.exists():
            retained_owners = {
                payload.get("owner_status_file")
                for path in results.glob("*.json")
                if (identifier := result_session_id(path)) is not None
                and (payload := read_retained_result(self.root_session_id, identifier, self._state_root)) is not None
            }
            for path in hosts.iterdir():
                if not path.is_file() or path.stat().st_mtime >= cutoff:
                    continue
                owner = path.name
                if owner in retained_owners or (self._directory / owner).is_file():
                    continue
                targets = wait_targets_directory(self.root_session_id, owner, self._state_root)
                if targets.is_dir() and any(targets.glob("*.json")):
                    continue
                path.unlink()
            if not any(hosts.iterdir()):
                hosts.rmdir()

    def _resolve_host_session_id(self) -> str | None:
        if self._projected_host_session_id is not None:
            return self._projected_host_session_id
        writer_session_id = self._identity.host_session_id
        if writer_session_id is None:
            return None
        path = hosts_directory(self.root_session_id, self._state_root) / f"{writer_session_id}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError:
            return writer_session_id
        host_session_id = payload.get("host_session_id") if isinstance(payload, dict) else None
        if (
            isinstance(payload, dict)
            and payload.get("version") == 1
            and isinstance(host_session_id, str)
            and valid_session_id(host_session_id)
        ):
            return host_session_id
        return writer_session_id

    def _remove_stale_status_files(self) -> None:
        now = time.monotonic()
        if now < self._next_status_sweep:
            return
        cutoff = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=HEARTBEAT_EXPIRY_SECONDS)
        for path in self._directory.glob("*.json"):
            if path == self._projection_path:
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                heartbeat_at = payload.get("heartbeat_at") if isinstance(payload, dict) else None
                heartbeat = datetime.datetime.fromisoformat(heartbeat_at) if isinstance(heartbeat_at, str) else None
            except OSError, UnicodeError, json.JSONDecodeError, ValueError:
                continue
            if heartbeat is not None and heartbeat.tzinfo is not None and heartbeat < cutoff:
                path.unlink(missing_ok=True)
        self._next_status_sweep = now + HEARTBEAT_INTERVAL_SECONDS

    def _schedule_retention(self, sessions: list[SessionState | SessionResumeState], now: float) -> None:
        if self._retention_handle is not None:
            self._retention_handle.cancel()
        deadlines = [
            session.retention_deadline
            for session in sessions
            if session.retention_deadline is not None and session.retention_deadline > now
        ]
        self._retention_handle = None
        if deadlines:
            self._retention_handle = asyncio.get_running_loop().call_at(min(deadlines), self._flush_scheduled)


def _writer_process_payload() -> ProcessPayload | None:
    process = session_registry.owner_process()
    return None if process is None else session_registry.process_payload(process)


def _held_by_other_live_writer(path: pathlib.Path) -> bool:
    try:
        payload = status_reader.read_payload(path)
    except OSError, UnicodeError, ValueError:
        return False
    writer = payload.get("writer_process")
    if not isinstance(writer, dict) or not status_reader.heartbeat_is_current(payload, status_reader.heartbeat_cutoff()):
        return False
    pid = writer.get("pid")
    create_time = writer.get("create_time")
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or not isinstance(create_time, (int, float))
        or isinstance(create_time, bool)
    ):
        return False
    identity = session_registry.ProcessIdentity(pid, float(create_time), writer.get("start_id"))
    owner = session_registry.owner_process()
    return (owner is None or not identity.compatible_with(owner)) and identity.exists()


type _ChildFile = tuple[datetime.datetime | None, str | None, list[tuple[str, str]]]


def _file_stamp(path: pathlib.Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class _DescendantFiles:
    def __init__(self, directory: pathlib.Path) -> None:
        self._directory = directory
        self._stamp: tuple[int, int, int, int] | None = None
        self._next_scan = 0.0
        self._paths: tuple[pathlib.Path, ...] = ()
        self._observed: dict[pathlib.Path, tuple[tuple[int, int, int, int], _ChildFile | None, int]] = {}

    def directory_stamp(self) -> tuple[int, int, int, int] | None:
        return _file_stamp(self._directory) if self._next_scan else None

    def note_own_write(self, before: tuple[int, int, int, int] | None) -> None:
        if before is not None and before == self._stamp:
            self._stamp = self.directory_stamp()

    def live_hosts(self, own_path: pathlib.Path, *, refresh_paths: bool = False) -> set[str]:
        now = time.monotonic()
        stamp = _file_stamp(self._directory)
        listed = refresh_paths or stamp != self._stamp or now >= self._next_scan
        if listed:
            self._paths = tuple(sorted(self._directory.glob("*.json")))
            paths = set(self._paths)
            self._observed = {path: cached for path, cached in self._observed.items() if path in paths}
            self._stamp = stamp
            self._next_scan = now + _DESCENDANT_RESCAN_SECONDS
        cutoff = status_reader.heartbeat_cutoff()
        now_ns = time.time_ns()
        children: dict[str, list[tuple[str, str]]] = {}
        topology_changed = False
        for path in self._paths:
            if path == own_path:
                continue
            file_stamp = _file_stamp(path)
            if file_stamp is None:
                topology_changed |= self._observed.pop(path, None) is not None
                continue
            cached = self._observed.get(path)
            if cached is not None and cached[0] == file_stamp and (cached[2] == 0 or now_ns < cached[2]):
                entry = cached[1]
            else:
                payload = _load_status_file(path)
                if payload is None:
                    self._observed.pop(path, None)
                    continue
                entry = _status_entry(payload)
                before = cached[1][1:] if cached is not None and cached[1] is not None else None
                after = entry[1:] if entry is not None else None
                topology_changed |= before != after
                sec = 1_000_000_000
                unstable_until = max((ns + sec for ns in file_stamp[-2:] if ns % sec == 0 and ns + sec > now_ns), default=0)
                self._observed[path] = file_stamp, entry, unstable_until
            if entry is not None:
                heartbeat, host, sessions = entry
                if host is not None and (heartbeat is None or heartbeat >= cutoff):
                    children.setdefault(host, []).extend(sessions)
        if topology_changed and not listed:
            return self.live_hosts(own_path, refresh_paths=True)
        return _live_hosts(children)


def _live_hosts(children: dict[str, list[tuple[str, str]]]) -> set[str]:
    live: set[str] = set()
    changed = True
    while changed:
        changed = False
        for host, entries in children.items():
            if host not in live and any(status == "running" or child in live for child, status in entries):
                live.add(host)
                changed = True
    return live


def _load_status_file(path: pathlib.Path) -> dict[str, Any] | None:
    try:
        return status_reader.read_payload(path)
    except OSError, UnicodeError, ValueError:
        return None


def _read_live_status_file(path: pathlib.Path, cutoff: datetime.datetime) -> tuple[str | None, list[tuple[str, str]]] | None:
    entry = _status_entry(_load_status_file(path))
    if entry is None or (entry[0] is not None and entry[0] < cutoff):
        return None
    return entry[1], entry[2]


def _status_entry(payload: dict[str, Any] | None) -> _ChildFile | None:
    if payload is None or payload.get("version") != 1:
        return None
    host = payload.get("host_session_id")
    sessions = payload.get("sessions")
    if (host is not None and not isinstance(host, str)) or not isinstance(sessions, list):
        return None
    heartbeat = None
    text = payload.get("heartbeat_at")
    if text is not None:
        if not isinstance(text, str):
            return None
        try:
            heartbeat = datetime.datetime.fromisoformat(text)
        except ValueError:
            return None
        if heartbeat.tzinfo is None:
            return None
    return (
        heartbeat,
        host,
        [
            (item["session_id"], item["status"])
            for item in sessions
            if isinstance(item, dict) and isinstance(item.get("session_id"), str) and isinstance(item.get("status"), str)
        ],
    )


def _serialize_session(session: SessionState | SessionResumeState) -> dict[str, Any]:
    if isinstance(session, SessionResumeState):
        return {**_serialize_retained_session(session), "progress": "", "last_action": session.last_action}
    serialized = {
        **_serialize_retained_session(session),
        "progress": session.progress,
        "last_action": session.last_action,
        **session.codex_turn_start_fields(),
    }
    if serialized.get("turn_start") == "pending":
        serialized["status"] = "starting"
    if session.status == "running" and session.api_error is not None:
        serialized["api_error"] = session.api_error
        if session.engine == "claude" and session.usage_limit_resume_at is not None:
            serialized["claude_usage_limit_waiting"] = True
    if session.status == "running" and isinstance(session.hold, turn_state.BackgroundWait):
        # 利用上限と過負荷の保留は、追送すると解除待ちを打ち切るため示さない。  # pyfltr: allow-comment
        serialized["result_held"] = True
    return serialized


def _serialize_retained_session(session: SessionState | SessionResumeState) -> dict[str, Any]:
    """表示期限後もCLIの詳細表示へ必要な起動情報を結果と共に残す。"""
    return {
        "session_id": session.session_id,
        "turn_seq": session.turn_seq,
        "finalized_at": session.finalized_at,
        "cwd": session.cwd,
        "engine": session.engine,
        "model": session.model,
        "effort": session.effort,
        **({"launch_preference": session.launch_preference} if session.launch_preference is not None else {}),
        **fast_mode_fields(session.engine, session.fast_mode),
        "model_type": session.model_type,
        "launch_kind": session.launch_kind,
        "prompt": session.prompt,
        "status": session.status,
        "label": session.label,
        "created_at": session.created_at,
        "started_at": session.started_at,
        "updated_at": session.updated_at,
        "output_updated_at": session.output_updated_at,
        **context_usage.fields(session.context_tokens, session.context_window),
        **quota_failure.status_field(session.status, session.error, session.engine),
        **result_projection.terminal_error_field(session.status, session.error),
    }


def _updated_at(sessions: list[SessionState | SessionResumeState]) -> str:
    updated = [session.updated_at for session in sessions if session.updated_at is not None]
    if updated:
        return max(updated, key=display_time.iso_sort_key)
    return datetime.datetime.now().astimezone().isoformat()
