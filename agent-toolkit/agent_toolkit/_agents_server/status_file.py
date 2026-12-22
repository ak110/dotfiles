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
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import (
    load_breakdown,
    result_types,
    retained_results,
)
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._agents_server.retained_results import read_retained_result
from agent_toolkit._agents_server.shared_layout import (
    hosts_directory,
    notices_directory,
    result_session_id,
    results_directory,
    status_directory,
    valid_session_id,
    wait_targets_directory,
)
from agent_toolkit._agents_server.shared_roots import PROCESS_ROOT_PREFIX, StatusFileIdentity
from agent_toolkit._agents_server.shared_sweep import sweep_stale_shared_state
from agent_toolkit._agents_server.state import (
    RESULT_RETENTION_SECONDS,
    SessionResumeState,
    SessionState,
    has_uncollected_result,
    local_now,
)
from agent_toolkit._agents_server.status_descendants import (
    _DescendantFiles,
    _file_stamp,
    _held_by_other_live_writer,
    _writer_process_payload,
)
from agent_toolkit._agents_server.status_results import StatusResults
from agent_toolkit._agents_server.status_rows import _serialize_session, _updated_at
from agent_toolkit._common import display_time, interval_gate, session_registry, status_reader
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.atomic_file import atomic_write

_LOG = logging.getLogger("agent-toolkit.agents-server.status-file")

HEARTBEAT_INTERVAL_SECONDS = 30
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


class ProjectionWriteError(OSError):
    pass


class StatusFileWriter(StatusResults):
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
        self._rows: dict[str, tuple[SessionState | SessionResumeState, result_types.SessionRow]] | None = (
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
            ends = {
                session.session_id: (session.turn_seq, session.finalized_at)
                for session in self._sessions.values()
                if session.finalized_at is not None and (session.result_delivered or session.result_available)
            }
            observed, live_hosts = await run_file_operation(self._observe_files, ends, ancestors=self._has_ancestors())
            result_states: dict[str, result_types.ResultState] = {}
            for session in tuple(self._sessions.values()):
                turn = session.turn_seq, session.finalized_at
                known = observed.get(session.session_id) if ends.get(session.session_id) == turn else None
                if session.result_delivered:
                    if known != "consumed":
                        await self._discard_delivered_async(session)
                elif session.result_available:
                    if known == "published":
                        result_states[session.session_id] = known
                        continue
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
            for session in tuple(self._sessions.values()):
                if session.result_available and not session.result_delivered and session.session_id not in result_states:
                    result_states[session.session_id] = await self.result_state_async(session.session_id)
            host_session_id = await self._host_session_id_async()
            visible, now, payload = self._projection(live_hosts, result_states, host_session_id)
            await run_file_operation(self._write_projection, payload)
            self._schedule_retention(visible, now)

    def _observe_files(
        self, ends: Mapping[str, retained_results.ResultEnd], *, ancestors: bool
    ) -> tuple[dict[str, result_types.ResultState], set[str]]:
        """保存1回に要るファイルの観測を、担当の数によらずworkerへの1回の受け渡しで済ませる。

        2026-12-22、終了した担当の数だけ受け渡しを繰り返し、300秒に約2.9万回のスレッドの切り替えでCPUを使っていた。
        pyfltr: allow-comment
        """
        self._expose_legacy_slots()
        observed = {
            identifier: retained_results.result_state(self._result_path(identifier), end) for identifier, end in ends.items()
        }
        return observed, self._descendants.live_hosts(self._projection_path) if ancestors else set()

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
            gemini_connection=previous.gemini_connection,
            claude_connection=previous.claude_connection,
            confirmed_connection=previous.confirmed_connection,
            model_type=previous.model_type,
            model_override_record=previous.model_override_record,
            launch_kind=previous.launch_kind,
            startup_profile=previous.startup_profile,
            turn_seq=previous.turn_seq,
            announced=True,
            status=previous.status,
            started_at=previous.started_at or previous.updated_at or local_now(),
            last_action="中断結果を回収中。回収後は自動で再開しないため、続ける時は同じ会話へsend_messageで依頼する",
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
        result_states: dict[str, result_types.ResultState] | None = None,
        host_session_id: str | None = None,
    ) -> tuple[list[SessionState | SessionResumeState], float, result_types.Projection]:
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
        payload: result_types.Projection = {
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
    def _projection_rows(self, visible: list[SessionState | SessionResumeState]) -> list[result_types.SessionRow]:
        if self._rows is None:
            return [_serialize_session(session) for session in visible]
        rows = {}
        for session in visible:
            cached = self._rows.get(session.session_id)
            rows[session.session_id] = cached if cached and cached[0] is session else (session, _serialize_session(session))
        self._rows = rows
        return [row for _, row in rows.values()]

    @load_breakdown.measure("write_projection")
    def _write_projection(self, payload: Mapping[str, object]) -> None:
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

    async def deactivate_async(self) -> None:
        self._active = False
        for handle in (self._flush_handle, self._retention_handle):
            if handle is not None:
                handle.cancel()
        self._flush_handle = None
        self._retention_handle = None
        await run_file_operation(self._remove_owned_and_expired_files)
        self._published_results.clear()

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
