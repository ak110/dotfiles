"""Codex会話への追送と中断。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import typing
import uuid
from collections.abc import AsyncGenerator
from typing import Any

from agent_toolkit._agents_server import (
    codex_reply_evidence,
    codex_resume_state,
    codex_types,
    launch_requests,
    result_projection,
    resume_waits,
    service_io,
    service_turns,
    turn_state,
)
from agent_toolkit._agents_server import (
    state as shared_state,
)
from agent_toolkit._agents_server.codex_protocol import (
    DEFAULT_WAIT_TIMEOUT,
    AppServerError,
    JsonRpcResponseError,
    RequestNotSentError,
    _response_turn_id,
)
from agent_toolkit._agents_server.delivery_records import before_send_error
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.input_validation import validate_prompt
from agent_toolkit._agents_server.session_errors import KILL_NOT_DELIVERED_NEXT_ACTION
from agent_toolkit._agents_server.state import SessionState, begin_reply, initialize_turn
from agent_toolkit._atk.usage_limit_policy import should_wait
from agent_toolkit._common import codex_usage_limit, delivery_class
from agent_toolkit._common.next_action import ActionableError

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.codex_manager_contract import CodexManager

_LOG = logging.getLogger("agent-toolkit.agents-server.codex")
REPLY_START_RESPONSE_TIMEOUT = 30.0
REPLY_EVIDENCE_TIMEOUT = 5.0
REPLY_COMPLETION_READ_INTERVAL = 3.0


def _reply_status(session: SessionState) -> codex_types.ReplyStatus:
    return typing.cast(codex_types.ReplyStatus, session.public_status())


def _pre_send_status(session: SessionState, error: BaseException) -> codex_types.ReplyStatus:
    status = _reply_status(session)
    if isinstance(error, RequestNotSentError):
        return {**status, "error": {"requestNotSent": True}}
    return status


class CodexRepliesMixin:
    """Codex会話への追送と中断。

    AppServerManagerへ合成して使うため、各メソッドでは合成後の共有状態と他の責務を参照する。
    """

    async def send_message(
        self: CodexManager, session: SessionState, prompt: str, *, provider_retry: bool = False
    ) -> codex_types.SendResult:
        """実行中turnへ追加指示を送り、終了競合時は同じthreadのreplyを開始する。"""
        validate_prompt(prompt)
        async with self._input_turn_control(session):
            if session.turn_start_ambiguous and not session.turn_id:
                return {"delivery": "reply_ambiguous", "previous_result": {}, **_reply_status(session)}
            if (
                session.awaiting_auto_resume
                and not resume_waits.is_observation_preserving_reply(session)
                and not session.codex_provider_resume_pending
                and session.pending_result is not None
            ):
                resume_waits.finalize_pending_result(session, touch=False)
            if session.awaiting_auto_resume and session.pending_result is not None:
                delivery, status, _ = await self._start_reply_locked(session, prompt, provider_retry=provider_retry)
                return {"delivery": delivery, "previous_result": {}, **status}
            if session.terminal:
                previous_result = self._capture_result(session)
                previous_turn = session.turn_seq
                delivery, status, error = await self._start_reply_locked(session, prompt, provider_retry=provider_retry)
                if error is not None and delivery not in {"reply_failed", "reply_ambiguous"}:
                    raise error from None
                result: codex_types.ReplyResult = {
                    "delivery": delivery,
                    "previous_result": previous_result if session.turn_seq != previous_turn else {},
                    **status,
                }
                return result
            if session.interrupt_requested:
                raise result_projection.resend_after_wait("the active Codex turn is being interrupted")
            if not session.turn_id:
                raise result_projection.resend_after_wait("the active Codex turn has no turn_id")
            client = self._owned_client(session)
            if client is None:
                raise delivery_class.mark(
                    AppServerError("Codex App Server client is unavailable for steering"), delivery_class.RESENDABLE
                )
            expected_turn_id = session.turn_id
            try:
                response = await client.request(
                    "turn/steer",
                    {
                        "threadId": session.session_id,
                        "expectedTurnId": expected_turn_id,
                        "input": [{"type": "text", "text": prompt}],
                    },
                )
            except JsonRpcResponseError as exc:
                outcome = await self._wait_after_steer_rejection(session, expected_turn_id, client)
                if outcome == "completed":
                    previous_result = self._capture_result(session)
                    previous_turn = session.turn_seq
                    delivery, status, error = await self._start_reply_locked(session, prompt, provider_retry=provider_retry)
                    if error is not None and delivery not in {"reply_failed", "reply_ambiguous"}:
                        raise error from None
                    return {
                        "delivery": delivery,
                        "previous_result": previous_result if session.turn_seq != previous_turn else {},
                        **status,
                    }
                raise exc from None
            response_turn_id = _response_turn_id(response)
            if response_turn_id != expected_turn_id:
                raise AppServerError(
                    f"turn/steer returned an unexpected turn.id: expected {expected_turn_id}, got {response_turn_id or 'none'}"
                )
            session.touch()
            return {
                "delivery": "steered",
                **_reply_status(session),
            }

    @contextlib.asynccontextmanager
    async def _input_turn_control(self: CodexManager, session: SessionState) -> AsyncGenerator[None]:
        async with session.turn_control_lock:
            yield

    async def release_session(self: CodexManager, session: SessionState) -> None:
        """sessionが所有するApp Serverと子孫（threadごとのMCPサーバーと子孫threadの資源）を終了させる。

        購読解除はApp Serverがthreadの資源を猶予の後に解放する非同期の要求であり、解放の完了を表さない。
        このため所有するApp Serverそのものを終了させ、App Serverとすべての子孫の終了を確認してから戻る。
        終了を確認できない対象が残る場合は`ResourceReleaseError`を送出し、接続の所有を保って再試行に備える。
        他のsessionの接続は変更しない。解放後の`send_message`は新しいApp Serverで`thread/resume`して会話を復元する。
        """
        await self._release_owned_client(session.session_id)
        session.codex_subagent_thread_ids.clear()

    async def interrupt(self: CodexManager, session: SessionState) -> None:
        if session.awaiting_auto_resume and session.pending_result is not None:
            resume_waits.finalize_pending_result(session)
            self.schedule_archive(session)
            await self._notify_waiters()
            return
        if session.terminal:
            return
        if not session.turn_id:
            raise ActionableError(
                "the active Codex turn has no turn_id",
                next_action=KILL_NOT_DELIVERED_NEXT_ACTION,
            )
        client = self._owned_client(session)
        if client is None:
            failed = self._clients.get(session.session_id)
            if session.codex_reply_reconciled or failed is None or getattr(failed, "reader_failure", None) is None:
                raise ActionableError(
                    "Codex App Server client is unavailable for interrupt",
                    next_action=KILL_NOT_DELIVERED_NEXT_ACTION,
                )
            await self._wait_failure_published(session)
            return
        turn_id = session.turn_id
        stage = "送出確認待ち"

        def sent() -> None:
            nonlocal stage
            stage = "応答待ち"

        try:
            await client.request("turn/interrupt", {"threadId": session.session_id, "turnId": turn_id}, on_sent=sent)
        except JsonRpcResponseError:
            if session.terminal:
                return
            raise
        except AppServerError as exc:
            if getattr(client, "reader_failure", None) is None:
                # 管理サービス経由では接続障害の通知より先に要求の失敗が届くことがあり、配送を確定できない。
                raise ActionableError(str(exc), next_action=KILL_NOT_DELIVERED_NEXT_ACTION) from exc
            await self._wait_failure_published(session)
            return
        except asyncio.CancelledError:
            # killの配送期限による取消。止まった段階と接続の状態がないと、配送未確定の原因を切り分けられない。
            _LOG.warning(
                "Codexのturn/interruptを完了前に取り消しました: session_id=%s turn_id=%s stage=%s connection=%s。"
                "backlogが上限なら受信処理が停滞している。送出確認待ちだけでは配送の有無は分からない",
                session.session_id,
                turn_id,
                stage,
                client.diagnostic(),
            )
            raise

    async def _wait_failure_published(self: CodexManager, session: SessionState) -> None:
        """受信を失った接続の失敗が、sessionの終了として公開されるのを待つ。

        受信を失った接続はApp Serverを止めてから失敗を報告するため、中断要求は届かない。その公開を終了として待つ。
        """
        async with self._condition:
            await self._condition.wait_for(lambda: session.terminal)

    async def _start_reply_locked(
        self: CodexManager,
        session: SessionState,
        prompt: str,
        *,
        provider_retry: bool = False,
    ) -> codex_types.ReplyStart:
        # 起動の判定はbackendsを読み、先頭でimportすると循環する。  pyfltr: allow-comment
        from agent_toolkit._agents_server import launch_admission  # noqa: PLC0415

        await launch_requests.reject_stale_role_reply(session)
        await launch_admission.check_reply(
            subscription=session.codex_model_provider is None
            or session.codex_model_provider == session.codex_subscription_provider
        )
        if archive := self._archive_tasks.get(session.session_id):
            await asyncio.shield(archive)
        gate = service_turns.current()
        session.reply_start_pending = True
        prior_retention = session.retention_deadline
        prior_turn = session.turn_seq
        session.retention_deadline = None
        try:
            async with gate.admit(new_turn=True, session_id=session.session_id) if gate else contextlib.nullcontext():
                return await self._start_reply_accepted(session, prompt, provider_retry=provider_retry)
        finally:
            session.reply_start_pending = False
            if session.turn_seq == prior_turn and session.terminal:
                session.retention_deadline = prior_retention
            await self._notify_waiters()

    async def _start_reply_accepted(
        self: CodexManager,
        session: SessionState,
        prompt: str,
        *,
        provider_retry: bool = False,
    ) -> codex_types.ReplyStart:
        """lock取得済みのsessionへreplyを開始し、公開状態と失敗分類を返す。"""
        held = resume_waits.HeldTurn.capture(session)

        switch_needed = self._provider_failure(session) and session.usage_limit_wait_count == 0
        previous_error = session.pending_result["error"] if session.pending_result is not None else session.error
        if (
            switch_needed
            and isinstance(previous_error, dict)
            and previous_error.get("codexErrorInfo") == "usageLimitExceeded"
            and not isinstance(previous_error.get("usageLimit"), dict)
        ):
            limit = await run_file_operation(codex_usage_limit.from_thread, session.session_id)
            switch_needed = not should_wait("codex", limit.limit_type if limit else None)
        if session.codex_provider_resume_pending:
            resume_waits.finalize_pending_result(session, touch=False)
        previous_status = session.status
        switched = False
        stage = "acquire_client"
        try:
            if switch_needed:
                # cold resumeも追送の排他区間に含まれるため、kill/stopへ終了時の結果として渡さない。
                session.status = "starting"
                session.touch()
            client = await self._acquire_owned_client(session.session_id, session.launch_kind)
            if switch_needed:
                stage = "switch_provider"
                reason = await self._switch_provider(session, client)
                switched = reason is None
                if not switched or session.interrupt_requested:
                    if held is not None and not session.interrupt_requested:
                        resume_waits.finalize_pending_result(session)
                    elif not session.interrupt_requested:
                        session.status = previous_status
                    session.touch()
                    failure = before_send_error(stage, reason or "切替中に中断を要求された")
                    return "reply_failed", {**_reply_status(session), "error": failure}, None
            writer_session_id = self._writer_session_ids.get(session.session_id)
            if not switched:
                stage = "thread/resume"
                client, writer_session_id = await self._resume_thread_reconnecting(session, client)
            if writer_session_id is not None:
                self._writer_session_ids[session.session_id] = writer_session_id
        except asyncio.CancelledError:
            if held is not None:
                held.restore(session)
            elif switch_needed:
                session.status = previous_status
                session.touch()
            raise
        except codex_resume_state.IncompatibleResumeError as exc:
            if held is not None:
                held.restore(session)
            await self._mark_incompatible_resume(session, exc, new_reply=True)
            return "reply_failed", _reply_status(session), None
        except codex_resume_state.ThreadWriterConflictError as exc:
            if session.pending_result is not None:
                resume_waits.finalize_pending_result(session, touch=False)
            begin_reply(session, preserve_waits=held is not None)
            await self._mark_failed(session, exc, followup=True)
            return "reply_failed", {**_reply_status(session), "error": session.error}, exc
        except Exception as exc:  # noqa: BLE001  # 送信失敗を結果へ変換する
            if held is not None:
                held.restore(session)
            elif session.status != previous_status:
                session.status = previous_status
                session.touch()
            # まだ新しいturnを所有していない。失敗はこの送信だけに返し、旧結果はwaitへ残す。
            await self._notify_waiters()
            return "reply_failed", {**_reply_status(session), "error": before_send_error(stage, exc)}, exc
        session.codex_start_requested = False
        reply = turn_state.CodexReplyStart(str(uuid.uuid4()))
        session.codex_reply_start = reply
        try:
            await self._reset_before_reply(session, client)
            async with asyncio.timeout(REPLY_START_RESPONSE_TIMEOUT):
                turn_id = await self._start_turn(session, prompt, client)
        except asyncio.CancelledError as exc:
            if session.codex_start_requested:
                begin_reply(session, preserve_waits=held is not None)
                await self._mark_turn_start_ambiguous(session, exc, client, notified_sent=reply.notified_sent)
            elif held is not None:
                held.restore(session)
            elif switched:
                session.status = previous_status
                session.touch()
            raise
        except Exception as exc:  # noqa: BLE001  # 送信失敗を結果へ変換する
            if provider_retry and isinstance(exc, JsonRpcResponseError) and exc.method == "turn/start":
                begin_reply(session, preserve_waits=held is not None)
                await self._mark_failed(session, exc, followup=True)
                return "reply_failed", _reply_status(session), exc
            if not self._turn_start_response_is_ambiguous(session, exc):
                if held is not None:
                    held.restore(session)
                elif switched:
                    session.status = previous_status
                    session.touch()
                await self._notify_waiters()
                return "reply_failed", _pre_send_status(session, exc), exc
            begin_reply(session, preserve_waits=held is not None)
            await self._mark_turn_start_ambiguous(session, exc, client, notified_sent=reply.notified_sent)
            turn = await self._read_started_reply(session, client, reply.correlation, prompt)
            if turn is None:
                return "reply_ambiguous", _reply_status(session), None
            await self._record_started_reply(session, client, reply, turn["id"], turn)
        else:
            begin_reply(session, preserve_waits=held is not None)
            await self._record_started_reply(session, client, reply, turn_id)
        finally:
            session.codex_reply_start = None
        return "reply_started", _reply_status(session), None

    async def _read_started_reply(
        self: CodexManager, session: SessionState, client: Any, correlation: str, prompt: str
    ) -> codex_types.ObservedTurn | None:
        arguments = {"threadId": session.session_id, "includeTurns": True}
        try:
            if getattr(client, "closed", False) or getattr(client, "reader_failure", None) is not None:
                async with asyncio.timeout(shared_state.SESSION_INITIALIZATION_TIMEOUT):
                    reader = await self._ensure_client()
                try:
                    async with asyncio.timeout(REPLY_EVIDENCE_TIMEOUT):
                        response = await reader.request("thread/read", arguments)
                finally:
                    await self._discard_client(reader)
            else:
                async with asyncio.timeout(REPLY_EVIDENCE_TIMEOUT):
                    response = await client.request("thread/read", arguments)
        except Exception as error:  # noqa: BLE001  # 照会の失敗では配送の保留を解かない
            _LOG.info("Codex 追送照合を保留しました: exception_type=%s", type(error).__name__)
            return None
        return codex_reply_evidence.matching_turn(response, session.session_id, correlation, prompt)

    async def _record_started_reply(
        self: CodexManager,
        session: SessionState,
        client: Any,
        reply: turn_state.CodexReplyStart,
        turn_id: str,
        observed: codex_types.ObservedTurn | None = None,
    ) -> None:
        session.error = None
        session.record_turn_started(turn_id)
        session.codex_reply_reconciled = observed is not None
        runtime = service_io.current()
        if runtime is not None and runtime.started is not None:
            runtime.started(session)
        while reply.notifications:
            message = reply.notifications.popleft()
            if self._notification_turn_id(message["params"]) != turn_id:
                continue
            await self._handle_notification(message, replaying_reply=reply)
        if observed is not None and not session.turn_completed and codex_reply_evidence.is_terminal(observed):
            await self._handle_notification(
                {"method": "turn/completed", "params": {"threadId": session.session_id, "turn": observed}},
                replaying_reply=reply,
            )
        session.codex_reply_start = None
        if observed is not None and (getattr(client, "closed", False) or getattr(client, "reader_failure", None) is not None):
            self._schedule_reply_completion(session, client)
        elif getattr(client, "reader_failure", None) is not None and not session.turn_completed:
            await self._handle_client_failure(client.reader_failure, client)
        if runtime is not None and runtime.boundary is not None and session.turn_completed:
            runtime.boundary(session, client)
        session.touch()
        await self._notify_waiters()

    def _schedule_reply_completion(self: CodexManager, session: SessionState, client: Any) -> None:
        if session.codex_reply_completion_scheduled or session.turn_completed or not session.turn_id:
            return
        session.codex_reply_completion_scheduled = True
        self._schedule(self._recover_reply_completion(session, client, session.turn_id))

    async def _recover_reply_completion(self: CodexManager, session: SessionState, client: Any, turn_id: str) -> None:
        def current() -> bool:
            return (
                self.sessions.get(session.session_id) is session
                and self._clients.get(session.session_id) is client
                and session.turn_id == turn_id
                and not session.turn_completed
            )

        try:
            while current():
                async with asyncio.timeout(shared_state.SESSION_INITIALIZATION_TIMEOUT):
                    reader = await self._ensure_client()
                try:
                    while current():
                        try:
                            async with asyncio.timeout(REPLY_EVIDENCE_TIMEOUT):
                                evidence = await reader.request(
                                    "thread/read", {"threadId": session.session_id, "includeTurns": True}
                                )
                        except AppServerError, OSError, RuntimeError, EOFError:
                            break
                        turn = codex_reply_evidence.completed_turn(evidence, session.session_id, turn_id)
                        if turn is not None and current():
                            affected = await self._handle_notification(
                                {"method": "turn/completed", "params": {"threadId": session.session_id, "turn": turn}}
                            )
                            runtime = service_io.current()
                            if session.session_id in affected and session.turn_completed and runtime and runtime.boundary:
                                runtime.boundary(session, client)
                            return
                        await asyncio.sleep(REPLY_COMPLETION_READ_INTERVAL)
                finally:
                    await self._discard_client(reader)
                if current():
                    await asyncio.sleep(REPLY_COMPLETION_READ_INTERVAL)
        except Exception as error:  # noqa: BLE001  # 回収を確認できなければ次の接続を作らない
            _LOG.warning("Codex 追送の終了照会を保留する: exception_type=%s", type(error).__name__)

    async def _wait_after_steer_rejection(
        self: CodexManager,
        session: SessionState,
        expected_turn_id: str,
        client: Any,
    ) -> codex_types.SteerOutcome:
        """steer拒否後に終了競合だけを待ち、優先順位付きの判定結果を返す。"""
        timed_out = False

        def _changed() -> bool:
            return bool(
                getattr(client, "closed", False)
                or getattr(client, "reader_failure", None) is not None
                or session.turn_id != expected_turn_id
                or session.result_available
            )

        try:
            async with self._condition:
                await asyncio.wait_for(self._condition.wait_for(_changed), timeout=DEFAULT_WAIT_TIMEOUT)
        except TimeoutError:
            timed_out = True
        if getattr(client, "closed", False) or getattr(client, "reader_failure", None) is not None:
            return "client_failure"
        if session.turn_id != expected_turn_id:
            return "turn_changed"
        if timed_out:
            return "timeout"
        if session.result_available:
            return "completed"
        return "timeout"

    @staticmethod
    def _capture_result(session: SessionState) -> codex_types.CapturedResult:
        return typing.cast(codex_types.CapturedResult, session.previous_result())

    @staticmethod
    def _initialize_turn(session: SessionState) -> None:
        initialize_turn(session)

    @staticmethod
    def _begin_reply(session: SessionState) -> None:
        begin_reply(session)
