from __future__ import annotations

import asyncio
import dataclasses
import logging

from agent_toolkit._agents_server import (
    logging_config,
    manager_registry_display,
    manager_types,
    result_projection,
    shared_layout,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.responses import RUNNING_STOP_NEXT_ACTION, SESSION_ID_NEXT_ACTION
from agent_toolkit._agents_server.session_errors import ActionableRuntimeError
from agent_toolkit._agents_server.state import TERMINAL_STATUSES, RegistryResumeState, SessionResumeState, SessionState
from agent_toolkit._common import recorded_process, registry_forwarding, session_registry
from agent_toolkit._common.next_action import ActionableError, next_action_line
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")

_STOP_REFUSALS: dict[session_registry.ReleaseRefusal | None, str] = {
    "owner_moved": "停止対象の所有が別の管理サービスかプロセスへ移っている",
    "resume_pending": "停止対象が再開の受付中である",
    "server_changed": "停止の受付後に停止対象を記録した管理サービスの世代が変わった",
    "turn_changed": "停止の受付後に停止対象のturnが登録簿で進んだ",
    None: "拒否の後に照合し直すと一致した（拒否の時点で登録簿の更新と競合した）",
}


def _stop_refusal(
    session_id: str, expected_owner: tuple[str | None, int | None], *, orphaned: bool = False
) -> session_registry.ReleaseRefusal | None:
    """拒否された解放と同じ所有者の束縛で、登録簿の現在の内容から拒否の原因を求める。  pyfltr: allow-comment"""
    owner = registry_forwarding.PublicationIdentity(
        session_registry.owner_process(), session_registry.owner_server_instance(), session_registry.effort_receiver()
    )
    with registry_forwarding.bind(None, owner=owner):
        return session_registry.release_refusal(session_id, expected_owner=expected_owner, orphaned=orphaned)


class ManagerRegistry(manager_registry_display.ManagerRegistryDisplay):
    async def stop(self, session_id: str, *, retain_result: bool = False) -> manager_types.Empty:
        """終了済みsessionを破棄し、会話再開用の最小状態だけを保持する。

        `stopped_sessions`への在籍は、このプロセスが解放すべきbackend資源を
        持たないことを表す。解放後の同期失敗では再発行が同期だけを再試行する。
        """
        await self._drain_diagnostics()
        if not isinstance(session_id, str) or not session_id:
            raise ActionableError(
                Check.MISTAKE.explain("session_id must be a non-empty string"), next_action=SESSION_ID_NEXT_ACTION
            )
        if session_id in self._pending_resumes:
            raise ActionableError(
                Check.OWNER.explain(f"session is running: {session_id}"), next_action=RUNNING_STOP_NEXT_ACTION
            )
        current = self.sessions.get(session_id)
        if current is not None:
            await current.drain_registration()
        await self._drain_candidate_records()
        if self._status_writer is not None:
            await self._status_writer.drain()
        previous = self.stopped_sessions.get(session_id)
        stopped_state = await self._resolve_stopped_session(session_id)
        resolution = None
        if not retain_result and previous is not None:
            # 現在の稼働状態を確認しても、再試行する破棄の対象は元の所有者・turnのままとする。
            stopped_state = previous
        if stopped_state is None:
            resolution = None if current is not None else await run_file_operation(session_registry.resolve, session_id)
            if (
                resolution is not None
                and resolution.phase is session_registry.Phase.RUNNING
                and not resolution.live_executors
                and self.release_by_owner is not None
                and await self.release_by_owner(session_id, resolution)
            ):
                released_record = await run_file_operation(session_registry.resolve, session_id)
                if (
                    released_record.phase not in session_registry.RELEASED_PHASES
                    or released_record.server_instance != resolution.server_instance
                    or released_record.recorded_turn_seq != resolution.recorded_turn_seq
                ):
                    raise ActionableError(
                        Check.OWNER.explain(f"旧世代での解放後に登録が変わったため、結果を保持した: {session_id}"),
                        next_action="showで現在の所有者とturnを確かめ、未回収の結果をatk agents waitで受け取る",
                    )
                resolution = released_record
            stopped_state = await self._restore_registry_session(session_id, resolution=resolution)
        session = self.sessions.get(session_id)
        # 登録簿から停止状態を復元した後でも、移譲で受け取った本体の資源は未解放。  pyfltr: allow-comment
        already_stopped = session is None and session_id in self.stopped_sessions
        owner_released = False
        if session is None and isinstance(stopped_state, RegistryResumeState):
            live = await run_file_operation(_foreign_live_processes, session_id)
            owner_released = (
                bool(live)
                and stopped_state.status in TERMINAL_STATUSES
                and self.release_by_owner is not None
                and await self.release_by_owner(session_id, None)
            )
            if live and not owner_released:
                next_action = (
                    "他の書き手が生存中のため、この管理サービスでは資源を破棄できません。"
                    f"`atk agents show {session_id}`で状態と所有を確認する。終了結果が未回収なら、"
                    "起動元または正規に所有を引き継いだ会話で`atk agents wait`を実行する。"
                    "記録に残るプロセスが終了したことを確認してから`stop`を再実行する"
                    if stopped_state.status in TERMINAL_STATUSES
                    else (
                        "そのsessionを起動したroot sessionのagents_serverで`stop`する。"
                        "実行中なら`atk agents wait`で終了を待つか、`kill`で委譲先CLIを止めてから`stop`する"
                    )
                )
                raise ActionableError(
                    Check.OWNER.explain(
                        f"session {session_id} is recorded by processes still alive outside this agents_server: "
                        + ",".join(str(process.pid) for process in live)
                    ),
                    next_action=next_action,
                )
            if stopped_state.status in TERMINAL_STATUSES:
                _, stop_failures = await run_file_operation(stop_owned_terminal_executors, session_id)
                if stop_failures:
                    raise ActionableError(
                        "; ".join(stop_failures),
                        next_action="残った委譲先CLIの停止理由を解消してから`stop`を再実行する",
                    )
        if (
            session is not None
            and session.retention_deadline is not None
            and asyncio.get_running_loop().time() >= session.retention_deadline
        ):
            self._expire_session(session_id)
            session = None
        if session is not None:
            self.interrupt_abandoned_turn(session)
            if session.reply_start_pending or not session.terminal:
                raise ActionableError(
                    Check.OWNER.explain(f"session is running: {session_id}"), next_action=RUNNING_STOP_NEXT_ACTION
                )
            resume_state = SessionResumeState.from_session(session)
        else:
            resume_state = stopped_state or self.expired_sessions.get(session_id)
            if resume_state is None:
                raise await self._unresolved_session_error(session_id, label="session")
        result_state = (
            None
            if not retain_result or self._status_writer is None
            else await self._status_writer.result_state_async(session_id, session=resume_state)
        )
        registration = await run_file_operation(session_registry.resolve, session_id)
        # pyfltr: allow-comment 書き手だった別の世代が解放した登録は書き直さない（書き手を1つに保つ）。
        owner_released = owner_released or (
            registration.phase in session_registry.RELEASED_PHASES
            and registration.server_instance is not None
            and registration.server_instance != session_registry.owner_server_instance()
        )
        if (
            not retain_result
            and isinstance(resume_state, RegistryResumeState)
            and registration.owner_root_session_id is not None
            and resume_state.result_root_session_id != registration.owner_root_session_id
            and self._status_writer is not None
        ):
            source = await run_file_operation(
                self._status_writer.stopped_result_writer, session_id, registration.owner_root_session_id
            )
            resume_state = dataclasses.replace(
                resume_state, result_root_session_id=source.root_session_id, result_owner_status_file=source.file_name
            )
        expected = resolution or registration
        orphaned = (
            isinstance(resume_state, RegistryResumeState)
            and (
                expected.phase is session_registry.Phase.INFERRED_END
                or expected.phase is session_registry.Phase.ENDED
                and expected.owner_process is not None
                and not _owned_by_this_server(expected)
            )
            and not owner_released
        )
        expected_owner = (expected.server_instance, None if expected.recorded_turn_seq is None else resume_state.turn_seq)
        keep_result = (
            retain_result
            and not resume_state.result_delivered
            and resume_state.finalized_at is not None
            and result_state != "consumed"
        )
        resume_state = dataclasses.replace(resume_state, result_delivered=not keep_result)
        if not already_stopped:
            await self._wait_for_resource_release(session_id)
            if session is not None:
                async with session.turn_control_lock:
                    if session.reply_start_pending or not session.terminal or session.turn_seq != resume_state.turn_seq:
                        raise ActionableError(
                            Check.OWNER.explain(f"session is running: {session_id}"), next_action=RUNNING_STOP_NEXT_ACTION
                        )
                    await self._backend(resume_state.engine).release_session(session)
        if session is not None:
            session.result_delivered = not keep_result
        self._cancel_retention_timer(session_id)
        self.sessions.pop(session_id, None)
        self.expired_sessions.pop(session_id, None)
        self.stopped_sessions[session_id] = resume_state
        try:
            if session is not None:
                await session.drain_registration()
            released = owner_released or await run_file_operation(
                session_registry.release,
                session_id,
                reason="stopped",
                expected_owner=expected_owner,
                orphaned=orphaned,
            )
            if released and self._status_writer is not None:
                if retain_result and not keep_result:
                    (await run_file_operation(self._status_writer.delete_wait_target, session_id))
                if not retain_result:
                    await self._status_writer.discard_stopped_session_async(resume_state, expected_owner=expected_owner)
                elif keep_result and result_state == "unpublished":
                    await self._status_writer.retain_result_async(resume_state)
                elif not keep_result and resume_state.finalized_at is not None:
                    if isinstance(resume_state, RegistryResumeState) and resume_state.result_root_session_id is not None:
                        await self._claim_resume_result(resume_state, {}, collector="stop")
                    else:
                        await self._status_writer.delete_result_async(
                            session_id, collector="stop", expected_end=(resume_state.turn_seq, resume_state.finalized_at)
                        )
                self._status_writer.schedule()
        except Exception as exc:
            raise ActionableRuntimeError(
                f"backend resources released; state synchronization incomplete for session {session_id}: {exc}",
                next_action=(
                    "資源は解放済みのため、同じ`session_id`へ`stop`を再発行してよい（状態の同期だけを再試行する）。"
                    "結果は`list`で確認する"
                ),
            ) from exc
        if not released:
            self.stopped_sessions.pop(session_id, None)
            if self._status_writer is not None:
                self._status_writer.schedule()
            refusal = await run_file_operation(_stop_refusal, session_id, expected_owner, orphaned=orphaned)
            cause = f"原因={refusal or 'unknown'}: {_STOP_REFUSALS[refusal]}"
            raise ActionableError(
                Check.OWNER.explain(f"停止を拒否し、現在の記録と結果を保持した: {session_id}: {cause}"),
                next_action=(
                    "同じ`session_id`を`show(verbose=true)`で再確認する。実行中か結果が未回収なら`atk agents wait`で観測する。"
                    "終了している場合は、`atk agents wait`の案内の記録（`wait-journal/journal.jsonl`）で"
                    "同じ`session_id`の行の`row.turn_seq`を`turn_seq`と比べ、"
                    "一致すれば本文は`row.agent_message_path`にある。"
                    "同じturnの保存本文を確認できた場合も、番号や本文を確認できない場合も、記録を残して停止を再試行しない"
                ),
            )
        return {}

    async def _stop_after_terminal_response(
        self,
        session_id: str,
        response: manager_types.Kill,
        stop: bool,
    ) -> manager_types.Kill:
        if stop and response.get("status") in {*TERMINAL_STATUSES, "expired"} and session_id not in self.stopped_sessions:
            await self.stop(session_id, retain_result=True)
        return response

    async def _publish_closed_sessions(self) -> None:
        interrupted: list[SessionState] = []
        for session in tuple(self.sessions.values()):
            if not session.publish_registry or session.result_available or session.result_delivered:
                continue
            executor = session.executor_process
            if not session.terminal and executor is not None and await run_file_operation(executor.exists):
                # backendの停止で委譲先CLIの終了を確かめられないturnは進行中の可能性があるため、記録を実行中のまま残す。
                # 登録簿は委譲先CLIの実在から実行中と解決し、後続のMCPサーバーは所有サーバーを失った実行中として扱う。
                _LOG.warning(
                    "停止後も委譲先CLIが残るため中断を公開しません: session_id=%s pid=%d",
                    session.session_id,
                    executor.pid,
                )
                continue
            if not session.terminal:
                session.status = "interrupted"
                interruption = result_projection.interruption_error(
                    session_registry.OWNER_SERVER_STOPPED,
                    server_instance=session_registry.owner_server_instance(),
                    turn_seq=session.turn_seq,
                )
                if isinstance(session.error, dict) and "heldRepliesNotDelivered" in session.error:
                    interruption["heldRepliesNotDelivered"] = session.error["heldRepliesNotDelivered"]
                    interruption["heldRepliesMessage"] = session.error.get("message")
                session.error = interruption
                interrupted.append(session)
            session.record_turn_completed()
            session.clear_hold()
            session.interrupt_requested = False
            session.touch()
        if self._status_writer is not None:
            await self._status_writer.flush_async()
        for session in tuple(self.sessions.values()):
            await session.drain_registration()
        if interrupted:
            logging_config.record_instance_event(
                "sessions_interrupted",
                sessions=[{"session_id": session.session_id, "turn_seq": session.turn_seq} for session in interrupted],
            )
        for session in interrupted:
            try:
                await run_file_operation(
                    session_registry.record_interrupted_turn,
                    session.session_id,
                    turn_seq=session.turn_seq,
                    reason=session_registry.OWNER_SERVER_STOPPED,
                )
            except OSError:
                _LOG.exception(
                    "中断turnの履歴を登録簿へ保存できませんでした: session_id=%s。"
                    "この中断の過去履歴（interrupted_turns）が欠けるだけで、停止処理は続く。%s",
                    session.session_id,
                    next_action_line("登録簿ファイルの書込権限と状態ディレクトリの空き容量を確認してください。"),
                )


def _owned_by_this_server(resolution: session_registry.SessionResolution) -> bool:
    own = session_registry.owner_process()
    return resolution.server_instance == session_registry.owner_server_instance() and (
        resolution.owner_process is None or resolution.owner_process == own
    )


def _foreign_live_processes(session_id: str) -> list[session_registry.ProcessIdentity]:
    if not shared_layout.valid_session_id(session_id):
        return []
    resolution = session_registry.resolve(session_id)
    own = session_registry.owner_process()
    owned_terminal = resolution.phase in session_registry.END_PHASES and _owned_by_this_server(resolution)
    candidates = [resolution.owner_process] if owned_terminal else [resolution.owner_process, *resolution.executor_processes]
    return [process for process in candidates if process is not None and process != own and process.exists()]


def stop_owned_terminal_executors(session_id: str) -> tuple[bool, list[str]]:
    """自サーバー所有の終了済みsessionに残る委譲先CLIを停止し、(停止したか, 失敗理由一覧)を返す。  pyfltr: allow-comment"""
    if not shared_layout.valid_session_id(session_id):
        return False, []
    resolution = session_registry.resolve(session_id)
    if resolution.phase not in session_registry.END_PHASES or not _owned_by_this_server(resolution):
        return False, []
    stopped_any = False
    failures: list[str] = []
    for executor in resolution.executor_processes:
        if not executor.exists():
            continue
        failure = recorded_process.stop_recorded_executor(executor)
        if failure is not None:
            failures.append(failure)
        else:
            stopped_any = True
    return stopped_any, failures


def stopped_kill_response(
    session_id: str, stopped_response: manager_types.StoppedResult | manager_types.ResultState | None
) -> manager_types.Kill:
    """終了済み・期限切れsessionのkillで自サーバー所有の委譲先CLIを停止し、応答辞書を組み立てる。  pyfltr: allow-comment"""
    stopped_executors, stop_failures = stop_owned_terminal_executors(session_id)
    if stop_failures:
        raise ActionableError(
            "; ".join(stop_failures),
            next_action="残った委譲先CLIの停止理由を解消してから`kill`を再試行する",
        )
    response: manager_types.Kill = {**(stopped_response or {"status": "expired"}), "kill_requested": stopped_executors}
    if not stopped_executors:
        foreign_live = _foreign_live_processes(session_id)
        if foreign_live:
            response["stop_skipped_reason"] = "別のagents_serverが所有するプロセスが生存中のため停止しない: " + ",".join(
                str(process.pid) for process in foreign_live
            )
            response["next_action"] = (
                f"`atk agents show {session_id}`で所有サーバーとPIDを確認し、"
                "所有するagents_serverで`stop`または`kill`を実行する"
            )
    return response
