from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import sqlite3
from collections.abc import Callable, Coroutine
from typing import Any, cast

from agent_toolkit._agents_server import (
    backends,
    child_registry_reads,
    claude,
    codex,
    connection_plan,
    launch_prompts,
    launch_requests,
    manager_types,
    opening_guard,
    repeated_output,
    responses,
    result_contract,
    resume_waits,
    turn_state,
    unread_sends,
)
from agent_toolkit._agents_server.claude_channels import ChildCompletionDelivery, child_delivery_error
from agent_toolkit._agents_server.cli_turn import CliTurnManager
from agent_toolkit._agents_server.context_deliveries import ContextDeliveries
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._agents_server.launch_requests import (
    wrap_delivery_body,
)
from agent_toolkit._agents_server.manager_base import PendingResume
from agent_toolkit._agents_server.plugin_root import SERVER_PLUGIN_ROOT
from agent_toolkit._agents_server.resume_waits import (
    auto_resume_wait_deadline,
    clear_overload_resume,
    clear_usage_limit_wait,
    cli_turn_may_continue,
    finalize_pending_result,
    has_pending_auto_resume_targets,
    is_final_response_with_unobserved_children,
)
from agent_toolkit._agents_server.state import ResumePrompt, SessionResumeState, SessionState, cancelled_by_resume_stop
from agent_toolkit._agents_server.wait_output_tracking import consume_agents_wait_background_outputs_async
from agent_toolkit._atk import claude_connection, claude_connection_plan, codex_connection
from agent_toolkit._common import (
    connection_limit,
    delivery_class,
    payg_spending,
    session_registry,
    startup_features,
)
from agent_toolkit._common.delegated_session import FINAL_RESPONSE_NOTICE
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


class ResumeDeferred(ActionableError):
    delivery_class = delivery_class.RESENDABLE


def _hold_ownership(session: SessionState) -> Callable[[], bool]:
    turn_seq, pending = session.turn_seq, session.pending_result
    return lambda: session.turn_seq == turn_seq and session.pending_result is pending


def _continuation(text: str, followups: tuple[str, ...]) -> str:
    return wrap_delivery_body(unread_sends.attach(text, followups))


class ManagerResume(responses.ManagerResponses):
    async def _get_session(self, session_id: str) -> SessionState:
        if self.expired_sessions.get(session_id) is not None:
            raise delivery_class.mark(
                ActionableError(f"session expired: {session_id}", next_action=responses.EXPIRED_SESSION_NEXT_ACTION),
                delivery_class.RESENDABLE,
            )
        if (session := self.sessions.get(session_id)) is None:
            raise delivery_class.mark(
                ActionableError(
                    Check.MISTAKE.explain(f"unknown session: {session_id}"), next_action=responses.UNKNOWN_SESSION_NEXT_ACTION
                ),
                delivery_class.REJECTED,
            )
        return session

    async def _unread_followups(self, session: SessionState) -> tuple[str, ...]:
        return resume_waits.retry_followups(session)

    async def _effort_catalog(self, engine: str) -> list[dict[str, Any]]:
        return await cast(backends.ModelCatalog, self._backend(engine)).list_models()

    async def _apply_effort(self, session: SessionState, value: str) -> None:
        if session.engine == "claude":
            await cast(Any, self._backend("claude")).set_effort(session, value)

    async def _send_with_resources(
        self,
        session: SessionState,
        prompt: str,
        *,
        result_recovery: bool = False,
        child_delivery: ChildCompletionDelivery | None = None,
    ) -> manager_types.BackendReply:
        await run_file_operation(connection_limit.require_session_scope, session.session_id)
        if limit := connection_limit.current():
            kind = (
                session.claude_connection
                if session.engine == "claude"
                else session.gemini_connection or "subscription"
                if session.engine == "agy"
                else codex_connection.recorded_explicit_kind(session.codex_model_provider, session.codex_subscription_provider)
            )
            limit.require_match(session.engine, kind)
        backend = self._backend(session.engine)
        if result_recovery and isinstance(backend, CliTurnManager):
            send = backend.recover_result_contract
        else:
            send = backend.send_message
        if session.status != "running":
            opening_guard.check()
        prefix = await run_file_operation(
            launch_prompts.resource_prefix,
            session.context_deliveries,
            "server",
            SERVER_PLUGIN_ROOT,
            session.engine,
            session.cwd,
        )
        body = prefix.apply(prompt)
        if child_delivery is None and resume_waits.reopens_engine(session) and isinstance(backend, claude.ClaudeServerManager):
            unread = functools.partial(self._unread_followups, session)
            result = await backend.send_message(session, body, unread=unread)
        elif child_delivery is None:
            result = await send(session, body)
        else:
            assert isinstance(backend, claude.ClaudeServerManager)
            result = await backend.send_message(session, body, child_delivery=child_delivery)
        session.context_deliveries.record(prefix)
        return result

    async def _auto_resume[T](self, session: SessionState, send: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """自動再開は、理由によらずここだけで始める。別に始めると、途中の中断が終了済みと答え、担当が後から動く。
        pyfltr: allow-comment(判断の理由)
        """
        resume = session.auto_resume = turn_state.AutoResume(session.turn_seq, session.pending_result)
        with turn_state.AUTO_RESUME.set(resume):
            resume.task = asyncio.create_task(send())
        try:
            return await resume.task
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if resume.cancelled and task is not None and not task.cancelling():
                raise resume_waits.HeldResultTakenError(session.session_id) from None
            raise
        finally:
            session.auto_resume = None
            if session.result_available and (resume.result is not None or resume.cancelled):
                session.touch()
            if resume.cancelled:
                self._schedule_archive(session)
            await self._notify_waiters()

    async def _send_auto(self, session: SessionState, prompt: str, **options: Any) -> manager_types.BackendReply:
        delivery = await self._auto_resume(session, functools.partial(self._send_with_resources, session, prompt, **options))
        if delivery.get("delivery") == "reply_failed":
            if options.get("result_recovery"):
                raise RuntimeError("返却形式の回復入力を配送できませんでした")
            failure = delivery.get("error")
            reason = failure.get("beforeSendReason") if isinstance(failure, dict) else None
            raise RuntimeError("再開の入力を配送できなかった" + (f": {reason}" if reason else ""))
        return delivery

    async def _advance_child_session_wait(self, session: SessionState) -> None:
        if not session.awaiting_auto_resume or session.pending_result is None:
            return
        if session.interrupt_requested:
            return
        session_id = session.session_id
        if session_id in self._auto_resume_in_flight:
            return
        self._auto_resume_in_flight.add(session_id)
        try:
            await self._advance_pending_result(session)
        finally:
            self._auto_resume_in_flight.remove(session_id)

    async def _advance_claude_child_completion(
        self,
        session: SessionState,
        prompt: str,
        attempt: ChildCompletionDelivery,
    ) -> None:
        async def deliver() -> None:
            try:
                await self._send_with_resources(session, prompt, child_delivery=attempt)
            except Exception as error:  # noqa: BLE001  # 失敗を配送記録へ保持する
                attempt.cause = attempt.cause or child_delivery_error(error)
                if attempt.outcome == "sent" and not attempt.settled:
                    attempt.outcome = "unconfirmed"
            if attempt.settled:
                return
            if attempt.outcome == "unconfirmed":
                attempt.fail(session)
            elif attempt.available(session):
                attempt.retry_or_fail(session)

        task = asyncio.create_task(deliver())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not attempt.accepted:
                attempt.revoked = True
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await finish_task(task)
            raise

    async def _advance_pending_result(self, session: SessionState) -> None:
        if session.result_contract_recovery_pending:
            if session.result_contract_recovery_consumed:
                return
            pending = session.pending_result
            assert pending is not None
            owns_recovery = _hold_ownership(session)
            reason = session.result_contract_recovery_reason or "返却形式を検査できません"
            session.result_contract_recovery_consumed = True
            try:
                await self._send_auto(
                    session,
                    wrap_delivery_body(
                        (
                            "直前の不足申告の前提を一度再確認する。形式違反と判定したものではない。"
                            if result_contract.invalid_result_reason(session, pending) is None
                            else "直前の返却は返却形式の契約に適合しない。"
                            "委譲元が完了した成果と未完了の単位を読み分けられるように、足りない所を補う必要がある。"
                        )
                        + f"診断: {reason}\n"
                        + "成果と残作業を確認し、担当内で補える作業を完遂した上で所定の返却形式を返せ。"
                        + "取得可能な未読・保存出力・残工程を補い、補えない不足だけを試した手段と再開条件付きで返せ。"
                        "権限拒否・認可不足の回避は求めない。実行済みの非冪等操作と保存成果を保持し、残工程だけを進めよ。"
                        + "終えたことは状態: completedか役割の固定行で、前提不足が残る単位は"
                        "続行できない区分: <区分>と続行できない理由: <不足と再開条件>の2行で示せ。"
                        + f"\n{FINAL_RESPONSE_NOTICE}"
                    ),
                    result_recovery=True,
                )
            except resume_waits.HeldResultTakenError:
                if owns_recovery():
                    session.result_contract_recovery_consumed = False
            except asyncio.CancelledError:
                if owns_recovery():
                    session.result_contract_recovery_consumed = False
                raise
            except Exception as exc:  # noqa: BLE001  # 回復入力の失敗をセッションの`error`へ記録する
                if not owns_recovery():
                    return
                session.clear_hold()
                session.status = pending["status"]
                session.agent_message = pending["agent_message"]
                recovery_error: dict[str, Any] = {
                    "message": f"{type(exc).__name__}: {exc}",
                    "resultContract": reason,
                    "nextAction": result_contract.RECOVERY_NEXT_ACTION,
                }
                session.error = recovery_error
                session.record_turn_completed()
                session.touch()
            return
        if session.claude_api_resume_pending:
            await self._resume_claude_wait(session, resume_waits.CONNECTION_FAILURE_NOTICE)
            return
        if isinstance(session.hold, turn_state.RepeatedOutputWait):
            await self._resume_after_repeated_output(session)
            return
        if session.overload_resume_at is not None:
            if asyncio.get_running_loop().time() >= session.overload_resume_at:
                await self._resume_after_overload(session)
            return
        if session.usage_limit_resume_at is not None:
            if asyncio.get_running_loop().time() >= session.usage_limit_resume_at:
                await self._resume_after_usage_limit(session)
            elif session.engine == "claude":
                await self._check_claude_wait(session)
            elif session.engine == "codex":
                recheck = getattr(self._backend("codex"), "recheck_usage_limit_wait", None)
                if recheck is not None:
                    recheck(session)
            return

        await consume_agents_wait_background_outputs_async(session)
        if session.engine == "claude" and await self._leave_connection_while_waiting(session):
            return

        own_pending = session.pending_result
        unobserved = await self._observe_children(session)
        if session.pending_result is not own_pending:
            return

        # 担当のランナーは、結果を公開した後にCLIを止めるので、残した裏の処理が終わっても担当は再開しない。
        # pyfltr: allow-comment(判断の理由)
        if resume_waits.leaves_only_background_shells(session) or (
            not cli_turn_may_continue(session) and resume_waits.ends_without_child_results(session)
        ):
            self._publish_pending_result(session)
            return

        early = self._children_to_deliver(session)
        if (
            early
            or not has_pending_auto_resume_targets(session)
            and (
                session.children.ended
                or session.codex_terminal_subagent_thread_ids
                or session.codex_self_message_observed
                and not session.codex_self_message_repair_consumed
            )
        ):
            if session.claude_connection == "credits" and await self._waits_for_credits(session):
                return
            if session.pending_result is not own_pending:
                return
            identifiers = sorted(session.children.ended | session.codex_terminal_subagent_thread_ids)
            if isinstance(backend := self._backends.get(session.engine), codex.AppServerManager):
                failed_by_connection = await backend.ended_by_connection(session)
                if session.pending_result is not own_pending:
                    return
                if failed_by_connection:
                    session.discard_child_completions(identifiers)
                    session.codex_terminal_subagent_thread_ids.difference_update(identifiers)
                    self._publish_pending_result(session, unobserved_sessions=set(identifiers))
                    return
            await self._resume_children(session, identifiers, unobserved, early)
            return

        # 保留対象がバックグラウンドタスクの終了だけで消えた場合は確定しない。
        # バックエンドはその終了に続く再開ターンの結果で保留中の結果を差し替えるため、ここで確定すると再開ターンの結果より先に待
        # 機表明の結果を公開してしまう。 pyfltr: allow-comment(判断の理由)
        deadline = auto_resume_wait_deadline(session)
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            self._publish_pending_result(session, unobserved_sessions=unobserved)

    async def _observe_children(self, session: SessionState) -> set[str]:
        live_children = {child: session.claude_child_completion_tokens.get(child) for child in session.live_child_session_ids}

        def still_tracking(child: str) -> bool:
            return child in session.live_child_session_ids and (
                session.engine != "claude" or session.claude_child_completion_tokens.get(child) == live_children[child]
            )

        resolutions = {
            session_id: (
                await run_file_operation(session_registry.resolve, session_id, load_payload=child_registry_reads.load_payload)
            )
            for session_id in live_children
        }
        terminal = {
            child
            for child, resolution in resolutions.items()
            if resolution.phase in session_registry.END_PHASES and still_tracking(child)
        }
        unobserved = {
            child
            for child, resolution in resolutions.items()
            if resolution.phase
            in {session_registry.Phase.MISSING, session_registry.Phase.UNREADABLE, *session_registry.RELEASED_PHASES}
            and still_tracking(child)
        }
        for session_id in terminal:
            session.live_child_session_ids.discard(session_id)
            session.record_child_completion(session_id)
        return unobserved

    def _children_to_deliver(self, session: SessionState) -> set[str]:
        """最終の結果を返した担当には、残りの子を待たずに渡す。 pyfltr: allow-comment(判断の理由)"""
        return set(session.children.ended) if is_final_response_with_unobserved_children(session) else set()

    async def _resume_children(
        self, session: SessionState, identifiers: list[str], unobserved: set[str], early: set[str]
    ) -> None:
        await self._deliver_child_results(session, identifiers, unobserved, "")

    async def _deliver_child_results(
        self, session: SessionState, identifiers: list[str], unobserved: set[str], summary: str
    ) -> bool | None:
        repair_message = session.codex_self_message_observed and not session.codex_self_message_repair_consumed
        if summary and is_final_response_with_unobserved_children(session):
            instruction = "最終の結果を返す前に終わっていた子の結果を届ける。内容を確認し、要る対応をしてから、最終の結果を返し直してください。"
        elif summary:
            instruction = (
                "届いた結果と通知で進められる作業を続けてください。残りの子と裏の処理は動き続けている。"
                "進められる作業がなければ、残りを待ってください。"
                if session.children.working or session.live_tasks
                else "結果を確認し、残る工程を続けてください。"
            )
        elif identifiers:
            instruction = (
                "あなたが起動した子は終了した。\n"
                f"終了したセッション・スレッド: {', '.join(identifiers)}\n"
                "各子の結果を受け取り、残る工程を続けて所定の返却形式を返してください。"
            )
        else:
            instruction = "直前のターンの返却本文を確認してください。"
        prompt = wrap_delivery_body(
            instruction
            + (
                "\n`atk agents send-message`で自分宛てに送った本文は委譲元へ届いていない。"
                "送ろうとした内容の全文を最終応答へ書いて返してください。"
                if repair_message
                else ""
            )
            + (f"\n{summary}" if summary else "")
            + f"\n{FINAL_RESPONSE_NOTICE}",
        )
        if repair_message:
            session.codex_self_message_repair_consumed = True
        pending_result = session.pending_result
        assert pending_result is not None
        if (
            (session.children.ended or summary)
            and isinstance(self._backends.get(session.engine), claude.ClaudeServerManager)
            and (held := resume_waits.HeldTurn.capture(session)) is not None
        ):
            attempt = ChildCompletionDelivery(
                held,
                {child: session.claude_child_completion_tokens.get(child) for child in session.children.ended},
            )
            with contextlib.suppress(resume_waits.HeldResultTakenError):
                await self._auto_resume(
                    session, functools.partial(self._advance_claude_child_completion, session, prompt, attempt)
                )
            return attempt.delivered
        owns_hold = _hold_ownership(session)
        delivered = False
        try:
            delivery = await self._send_auto(session, prompt)
            delivered = True
        except resume_waits.HeldResultTakenError:
            return False
        except Exception as exc:  # noqa: BLE001  # 失敗をセッションの`error`へ記録する
            if not owns_hold():
                _LOG.warning("auto_resume_superseded session_id=%s error=%s", session.session_id, exc)
                return False
            if is_final_response_with_unobserved_children(session):
                _LOG.warning("child_result_not_delivered session_id=%s error=%s", session.session_id, exc)
                self._publish_pending_result(session)
                return False
            session.clear_hold()
            session.live_child_session_ids.clear()
            session.status = "failed"
            session.agent_message = pending_result["agent_message"]
            session.error = {
                "message": f"{type(exc).__name__}: {exc}",
                "unobservedSessions": sorted(set(identifiers) | unobserved),
            }
            session.record_turn_completed()
            session.touch()
            return False
        finally:
            if repair_message and not delivered:
                session.codex_self_message_repair_consumed = False

        session.discard_child_completions(identifiers)
        session.codex_terminal_subagent_thread_ids.difference_update(identifiers)
        if session.engine == "codex" and delivery.get("delivery") == "reply_ambiguous":
            return None
        return delivery.get("delivery") in {"reply_started", "steered"}

    def _publish_pending_result(self, session: SessionState, *, unobserved_sessions: set[str] | None = None) -> None:
        finalize_pending_result(session, unobserved_sessions=unobserved_sessions or ())
        self._schedule_archive(session)

    def _schedule_archive(self, session: SessionState) -> None:
        if session.engine == "codex":
            backend = self._backend("codex")
            if isinstance(backend, codex.AppServerManager):
                backend.schedule_archive(session)

    async def _waits_for_credits(self, session: SessionState) -> bool:
        """始めても必ず失敗する間は、子の完了を渡さずに持ち、残高か別の接続が戻ってから渡す。
        pyfltr: allow-comment(判断の理由)
        """
        now = asyncio.get_running_loop().time()
        if now < self._connection_waits.get(session.session_id, 0.0):
            return True
        decision = await self._plan_during_wait(session)
        if not isinstance(decision, claude_connection_plan.Wait) or decision.kind != "credits":
            return False
        self._connection_waits[session.session_id] = now + resume_waits.WAITING_CHECK_SECONDS
        resume_waits.record_connection_wait(session, decision)
        return True

    async def _leave_connection_while_waiting(self, session: SessionState) -> bool:
        now = asyncio.get_running_loop().time()
        if (
            not session.live_tasks
            or session.claude_connection not in claude_connection.API_KINDS
            or now < self._waiting_checks.get(session.session_id, 0.0)
            or not resume_waits.waits_only_for_children(session)
        ):
            return False
        self._waiting_checks[session.session_id] = now + resume_waits.WAITING_CHECK_SECONDS
        backend = cast(claude.ClaudeServerManager, self._backend(session.engine))
        if (reason := await backend.connection_change(session)) is None or not resume_waits.waits_only_for_children(session):
            return False
        try:
            return await self._auto_resume(session, functools.partial(self._change_claude_connection, session, backend, reason))
        except resume_waits.HeldResultTakenError:
            return True

    async def _change_claude_connection(self, session: SessionState, backend: claude.ClaudeServerManager, reason: str) -> bool:
        async with session.turn_control_lock:
            if session.interrupt_requested or not resume_waits.waits_only_for_children(session):
                return False
            resume_waits.claim_hold(session)
            text = resume_waits.stopped_wait_notice(session, reason)
            prompt = _continuation(text, await self._unread_followups(session))
            held = resume_waits.HeldTurn.of(session)
            try:
                await backend.restart(session, prompt, finish_on_init_error=False)
            except Exception as error:  # noqa: BLE001  # 移れない時は元の接続で待機を続ける
                _LOG.warning(
                    "claude_waiting_connection_change_failed session_id=%s error=%s", session.session_id, type(error).__name__
                )
                held.restore(session)
                if session.claude_connection != "credits":
                    connection_plan.postpone(session, "subscription")
                if backend.is_running(session):
                    return False
            else:
                return True
        await self._reopen_claude(session, text)
        return True

    async def _resume_claude_wait(self, session: SessionState, text: str) -> None:
        with contextlib.suppress(resume_waits.HeldResultTakenError):
            await self._auto_resume(session, functools.partial(self._reopen_claude, session, text))

    async def _reopen_claude(self, session: SessionState, text: str) -> None:
        async with session.turn_control_lock:
            if session.interrupt_requested or not session.awaiting_auto_resume or session.pending_result is None:
                return
            resume_waits.claim_hold(session)
            pending = session.pending_result
            held = resume_waits.HeldTurn.of(session)
            prompt = None
            try:
                # 止まったCLIが残りの追送を読み始めた後に照合しないよう、先に止める。 pyfltr: allow-comment(判断の理由)
                await self._backend(session.engine).release_session(session)
                prompt = ResumePrompt(_continuation(text, await self._unread_followups(session)))
                prompt.deliveries = session.context_deliveries
                prompt.context = await run_file_operation(
                    launch_prompts.resource_prefix, prompt.deliveries, "server", SERVER_PLUGIN_ROOT, session.engine, session.cwd
                )
                await cast(claude.ClaudeServerManager, self._backend(session.engine)).resume(
                    session.session_id,
                    prompt,
                    session.cwd,
                    session.model,
                    session.effort,
                    model_type=session.model_type,
                    launch_kind=session.launch_kind,
                    excluded_candidates=session.excluded_candidates,
                    turn_seq=session.turn_seq,
                    api_env_file=session.claude_api_env_file,
                    existing_session=session,
                    finish_on_init_error=False,
                )
            except BaseException as exc:  # noqa: BLE001  # 失敗・取り消しをセッションの`error`へ記録する
                if cancelled_by_resume_stop(exc):
                    raise
                if isinstance(exc, payg_spending.Refused) and resume_waits.hold_after_payg_refusal(session, held, exc):
                    await self._notify_waiters()
                    return
                session.clear_hold()
                session.status = "failed"
                session.agent_message = ""
                session.error = {
                    "message": f"接続`{session.claude_connection}`で会話を続けられなかった: {type(exc).__name__}: {exc}",
                    **({"next_action": exc.next_action} if isinstance(exc, ActionableError) else {}),
                    "cause": pending["error"],
                }
                session.record_turn_completed()
                session.touch()
                await self._notify_waiters()
                if not isinstance(exc, Exception):
                    raise
            finally:
                if prompt is not None:
                    prompt.close()

    async def _check_claude_wait(self, session: SessionState) -> None:
        """観測の取り直しは秒単位でかかるため、中断と追送の受け付けを止めないよう、答えは周回とは別に求める。
        会話を変えるのは周回だけとし、求める間に待ちが変わっていれば答えを使わない。
        pyfltr: allow-comment(判断の理由)
        """
        hold = session.hold
        assert isinstance(hold, turn_state.UsageLimitWait)
        held, check = self._recovery_checks.get(session.session_id, (None, None))
        if check is not None:
            if not check.done():
                return
            del self._recovery_checks[session.session_id]
            if held is hold and not session.interrupt_requested and (decision := check.result()) is not None:
                await self._apply_check(session, hold, decision)
        elif hold.check_at is not None and asyncio.get_running_loop().time() >= hold.check_at:
            resume_waits.schedule_check(session)
            assert isinstance(session.hold, turn_state.UsageLimitWait)
            self._recovery_checks[session.session_id] = (session.hold, asyncio.create_task(self._plan_during_wait(session)))

    async def _plan_during_wait(self, session: SessionState) -> claude_connection_plan.Decision | None:
        try:
            return await run_file_operation(connection_plan.plan, session)
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            _LOG.warning("claude_connection_check_failed session_id=%s error=%s", session.session_id, type(error).__name__)
            return None

    async def _apply_check(
        self, session: SessionState, hold: turn_state.UsageLimitWait, decision: claude_connection_plan.Decision
    ) -> None:
        match decision:
            case claude_connection_plan.Stay():
                await self._resume_after_usage_limit(session)
            case claude_connection_plan.HandOff(block=block):
                await self._hand_off_claude_wait(session, block)
            case claude_connection_plan.Move(connection=selected):
                previous = session.claude_connection
                _LOG.info(
                    "claude_wait_moved session_id=%s previous=%s selected=%s", session.session_id, previous, selected.kind
                )
                resume_waits.begin_connection_switch(session, selected, hold.result)
                if previous == "credits":
                    # 作業を始める前なら、同じ依頼を新しい会話で始め直す側へ渡す。 pyfltr: allow-comment(判断の理由)
                    session.usage_limit = None
                    return
                await self._resume_claude_wait(
                    session,
                    "直前のターンはClaudeの利用上限で中断したが、別の接続を使えるようになったため、"
                    "解除を待たずに同じ会話を再開した。\n"
                    "中断前の作業を続け、所定の返却形式を返せ。",
                )

    async def _hand_off_claude_wait(self, session: SessionState, block: claude_connection_plan.Block) -> None:
        """公開を先にすると、後任が始めた後に、解除を待つCLIが同じ作業を再開しうる。
        pyfltr: allow-comment(判断の理由)
        """
        async with session.turn_control_lock:
            hold = session.hold
            if session.interrupt_requested or not isinstance(hold, turn_state.UsageLimitWait):
                return
            try:
                await self._backend(session.engine).release_session(session)
            except Exception as failure:  # noqa: BLE001  # 停止を確かめられない間は公開せず、待ちを続ける
                _LOG.warning("claude_limit_handoff_deferred session_id=%s error=%s", session.session_id, failure)
                return
            if session.interrupt_requested or session.terminal:
                return
            error = resume_waits.candidate_handoff(session, block, hold.result["error"])
            session.hold_result(turn_state.UsageLimitWait({**hold.result, "error": dict(error)}, hold.resume_at))
            self._publish_pending_result(session)
        await self._notify_waiters()

    async def _send_auto_resume(
        self,
        session: SessionState,
        prompt: str,
        pending_result: dict[str, Any],
        clear_wait: Callable[[SessionState], None],
    ) -> bool:
        if session.pending_result is not pending_result:
            return False
        turn_seq = session.turn_seq
        try:
            await self._send_auto(session, prompt)
        except resume_waits.HeldResultTakenError:
            return False
        except Exception as exc:  # noqa: BLE001  # 失敗をセッションの`error`へ記録する
            # ターンが進んでいれば、バックエンドが公開した失敗か、先に届いた追送のターンなので、上書きしない。
            # pyfltr: allow-comment(判断の理由)
            if session.turn_seq != turn_seq:
                _LOG.warning("auto_resume_superseded session_id=%s error=%s", session.session_id, exc)
                return False
            if session.pending_result is pending_result:
                finalize_pending_result(session, touch=False, keep_resume_chain=True)
            clear_wait(session)
            session.status = pending_result["status"]
            session.agent_message = pending_result["agent_message"]
            error = pending_result["error"]
            session.error = {**error, "autoResumeError": f"{type(exc).__name__}: {exc}"} if isinstance(error, dict) else error
            session.record_turn_completed()
            session.touch()
            return False
        return True

    async def _resume_after_overload(self, session: SessionState) -> None:
        pending_result = session.pending_result
        assert pending_result is not None
        error = pending_result["error"]
        message = error.get("message") if isinstance(error, dict) else None
        prompt = _continuation(
            "直前のターンはモデルの過負荷（serverOverloaded）で中断した。\n"
            f"失敗の内容: {message or 'serverOverloaded'}\n"
            "中断前の作業を続け、所定の返却形式を返せ。",
            await self._unread_followups(session),
        )
        if await self._send_auto_resume(session, prompt, pending_result, clear_overload_resume):
            session.api_error = None

    async def _resume_after_repeated_output(self, session: SessionState) -> None:
        if session.engine == "claude":
            await self._resume_claude_wait(session, repeated_output.RESUME_NOTICE)
            return
        pending_result = session.pending_result
        assert pending_result is not None
        prompt = _continuation(repeated_output.RESUME_NOTICE, await self._unread_followups(session))
        await self._send_auto_resume(session, prompt, pending_result, SessionState.clear_hold)

    async def _resume_after_usage_limit(self, session: SessionState) -> None:
        """再び拒否された場合はバックエンドが同じ待機へ戻すため、回数と総時間では打ち切らない。
        pyfltr: allow-comment(判断の理由)
        """
        pending_result = session.pending_result
        assert pending_result is not None
        error = pending_result["error"]
        usage_limit = error.get("usageLimit") if isinstance(error, dict) else None
        limit_type = usage_limit.get("type") if isinstance(usage_limit, dict) else None
        text = (
            f"直前のターンは{session.engine}の利用上限（{limit_type or '不明'}）で中断し、解除を待った。\n"
            "中断前の作業を続け、所定の返却形式を返せ。"
        )
        if session.engine == "claude":
            hold = session.hold
            assert isinstance(hold, turn_state.UsageLimitWait)
            connection_plan.release(session, connection_plan.current_kind(session))
            decision = await self._plan_during_wait(session)
            if session.hold is not hold or session.interrupt_requested:
                return
            if isinstance(decision, claude_connection_plan.Wait):
                resume_waits.apply_decision(session, hold.result, decision)
            elif isinstance(decision, claude_connection_plan.Move | claude_connection_plan.HandOff):
                await self._apply_check(session, hold, decision)
            else:
                await self._resume_claude_wait(session, text)
            return
        prompt = _continuation(text, await self._unread_followups(session))
        await self._send_auto_resume(session, prompt, pending_result, clear_usage_limit_wait)

    async def _run_resume(
        self,
        resume_state: SessionResumeState,
        prompt: ResumePrompt,
    ) -> SessionState:
        session_id = resume_state.session_id
        try:
            await run_file_operation(connection_limit.require_session_scope, session_id)
            backend = self._backend(resume_state.engine)
            prompt.deliveries = ContextDeliveries(resume_state.context_deliveries)
            prompt.context = await run_file_operation(
                launch_prompts.resource_prefix,
                prompt.deliveries,
                "server",
                SERVER_PLUGIN_ROOT,
                resume_state.engine,
                resume_state.cwd,
            )
            await launch_requests.check_plugin_commands(resume_state.cwd)
            provider_args: dict[str, Any] = {}
            if resume_state.engine == "claude" and resume_state.claude_api_env_file is not None:
                provider_args["api_env_file"] = resume_state.claude_api_env_file
            if resume_state.engine == "claude" and resume_state.claude_connection is not None:
                provider_args["connection_kind"] = resume_state.claude_connection
            if blocks := connection_plan.saved_blocks(resume_state):
                provider_args["connection_blocks"] = blocks
            if resume_state.codex_model_provider is not None:
                provider_args = {
                    "model_provider": resume_state.codex_model_provider,
                    "subscription_provider": resume_state.codex_subscription_provider,
                }
            if resume_state.engine == "codex" and resume_state.codex_state_provider is not None:
                provider_args["state_provider"] = resume_state.codex_state_provider
            if resume_state.engine in {"claude", "codex"}:
                provider_args["handoff_prompt"] = resume_state.prompt
            opening_guard.check()
            with startup_features.selection(resume_state.startup_profile):
                session = await backend.resume(
                    session_id,
                    prompt,
                    resume_state.cwd,
                    resume_state.model,
                    resume_state.effort,
                    model_type=resume_state.model_type,
                    launch_kind=resume_state.launch_kind,
                    excluded_candidates=resume_state.excluded_candidates,
                    turn_seq=resume_state.turn_seq,
                    fast_mode=resume_state.fast_mode,
                    request_prompt=resume_state.prompt,
                    **provider_args,
                )
            model_output_observed = session.model_output_observed or resume_state.model_output_observed
            session_registry.LaunchInfo.of(resume_state).apply_to(session)
            session.model_output_observed = model_output_observed
            session.startup_profile = resume_state.startup_profile
            session.model_override_record = resume_state.model_override_record
            session.result_contract_recovery_consumed = False
            session.context_deliveries = prompt.deliveries
            if session.status == "starting":
                session.status = "running"
            session.announced = True
            session.touch()
            _LOG.info(
                "session_transition event=resume session_id=%s writer=mcp-manager status=%s turn_seq=%d",
                session.session_id,
                session.status,
                session.turn_seq,
            )
            return session
        except BaseException:
            if session_id not in self.sessions:
                self.expired_sessions[session_id] = resume_state
            raise
        finally:
            prompt.close()
            pending = self._pending_resumes.get(session_id)
            if pending is not None and pending.task is asyncio.current_task():
                self._pending_resumes.pop(session_id, None)

    @staticmethod
    def _consume_resume_exception(task: asyncio.Task[SessionState]) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            task.exception()

    def _start_resume(
        self,
        resume_state: SessionResumeState,
        prompt: str,
        previous_result: manager_types.StoppedResult | None,
    ) -> tuple[PendingResume, int]:
        session_id = resume_state.session_id
        if session_id in self._force_stopping:
            raise ResumeDeferred("強制停止中のため再開は未配送です", next_action="強制停止の結果を確認してから追送する")
        if self._close_task is not None:
            raise ResumeDeferred(
                "サーバーの終了中のため再開は未配送です", next_action="同じ内容で`atk agents send-message`を再送する"
            )
        self.expired_sessions.pop(session_id, None)
        resume_prompt = ResumePrompt(prompt)
        task = asyncio.create_task(self._run_resume(resume_state, resume_prompt))
        if task.done() and not task.cancelled() and task.exception() is not None:
            task.result()
        pending = PendingResume(
            state=resume_state,
            task=task,
            prompt=resume_prompt,
            previous_result=previous_result,
        )
        if not task.done():
            self._pending_resumes[session_id] = pending
        task.add_done_callback(self._consume_resume_exception)
        return pending, resume_prompt.initial_ticket

    async def _cancel_pending_resume(
        self,
        pending: PendingResume,
        timeout: float,
    ) -> tuple[SessionState, bool]:
        pending.prompt.close()
        cancellation_requested = not pending.task.done()
        if cancellation_requested:
            pending.task.cancel()
        outcomes = await asyncio.wait_for(
            asyncio.gather(pending.task, return_exceptions=True),
            timeout=timeout,
        )
        outcome = outcomes[0]
        if not isinstance(outcome, asyncio.CancelledError):
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome, outcome.interrupt_requested

        resume_state = pending.state
        session = self.sessions.get(resume_state.session_id)
        if session is None or session.turn_seq <= resume_state.turn_seq:
            identifier = resume_state.session_id
            # 待っていた追送が先に次の再開を始めていれば、古い状態へ戻さない。 pyfltr: allow-comment(判断の理由)
            if self._pending_resumes.get(identifier) is pending:
                self._pending_resumes.pop(identifier, None)
                if session is None:
                    self.expired_sessions[identifier] = resume_state
            await self._notify_waiters()
            raise ActionableError(
                "再開待ちを取り消した。新しいターンが成立しておらず、中断要求は未配送です",
                next_action="showで元のターンを確認し、未回収の結果はwaitで回収する",
            )
        pending.discard_previous_result()
        self.expired_sessions.pop(session.session_id, None)
        if self._pending_resumes.get(session.session_id) is pending:
            self._pending_resumes.pop(session.session_id, None)
        return session, session.interrupt_requested
