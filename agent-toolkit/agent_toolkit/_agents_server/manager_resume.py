from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from typing import Any, cast

from agent_toolkit._agents_server import (
    admission,
    antigravity,
    backends,
    child_registry_reads,
    claude,
    codex,
    codex_providers,
    configured_model,
    launch_prompts,
    launch_requests,
    manager_registry,
    manager_types,
    result_contract,
    resume_waits,
    shared_layout,
    turn_state,
    unread_sends,
    wait_journal,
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
    is_background_completion_wait,
    is_final_response_with_unobserved_children,
)
from agent_toolkit._agents_server.session_errors import AdmissionWaitCancelled
from agent_toolkit._agents_server.state import PreviousResult, ResumePrompt, SessionResumeState, SessionState
from agent_toolkit._agents_server.wait_output_tracking import consume_agents_wait_background_outputs_async
from agent_toolkit._atk import claude_connection, codex_connection, launch_admission_port
from agent_toolkit._common import (
    connection_limit,
    payg_spending,
    session_registry,
    startup_features,
)
from agent_toolkit._common.delegated_session import FINAL_RESPONSE_NOTICE
from agent_toolkit._common.delivery_class import RESENDABLE
from agent_toolkit._common.next_action import ActionableError

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


def admission_wait_fields(manager: object) -> dict[str, manager_types.Empty | manager_types.AdmissionWait]:
    return vars(manager).setdefault("_admission_wait_fields", {})


def note_admission_wait(session: SessionState, ticket: admission.Admission) -> None:
    fields = ticket.response_fields()
    if fields:
        session.last_action = (
            f"マシン全体の同時稼働数の上限で{fields['admission_wait_seconds']}秒待って再開した（{fields['admission_limit']}）"
        )


class ResumeDeferred(ActionableError):
    """別の操作との競合でbackendの再開には着手していない。"""

    delivery_class = RESENDABLE


class ResumeClaimBusy(ResumeDeferred):
    """backendの再開より前に、別の処理が再開を確保していた。  pyfltr: allow-comment"""


def _continuation(text: str, followups: tuple[str, ...]) -> str:
    """止まった会話を続ける本文に、まだ読まれていない追送を添える。  pyfltr: allow-comment"""
    return wrap_delivery_body(unread_sends.attach(text, followups))


class ManagerResume(manager_registry.ManagerRegistry):
    """孫sessionの終了と待機の解除を観測して自動で継続し、保存済みsessionを再開する。"""

    async def _unread_followups(self, session: SessionState) -> tuple[str, ...]:
        """止まったturnへ届いていて、担当がまだ読んでいない追送を返す。  pyfltr: allow-comment"""
        return resume_waits.retry_followups(session)

    async def _effort_catalog(self, engine: str) -> list[dict[str, Any]]:
        """所有backendが公開するモデル一覧で、Codexの実受理段を確認する。

        呼び出し元セッション・直接の親の明示したeffort要求の監視が段の取得を使う。
        """
        return await cast(backends.ModelCatalog, self._backend(engine)).list_models()

    async def _apply_effort(self, session: SessionState, value: str) -> None:
        """Claudeの所有キューへ設定を渡し、他engineは次turn引数の更新だけを使う。"""
        if session.engine == "claude":
            await cast(Any, self._backend("claude")).set_effort(session, value)

    async def _send_with_resources(
        self,
        session: SessionState,
        prompt: str,
        *,
        result_recovery: bool = False,
        codex_provider_retry: bool = False,
        child_delivery: ChildCompletionDelivery | None = None,
        delivery_id: str | None = None,
    ) -> manager_types.BackendReply:
        await run_file_operation(connection_limit.require_session_scope, session.session_id, self._state_root())
        if limit := connection_limit.current():
            kind = (
                session.claude_connection
                if session.engine == "claude"
                else codex_connection.recorded_explicit_kind(session.codex_model_provider, session.codex_subscription_provider)
            )
            limit.require_match(session.engine, kind)
        backend = self._backend(session.engine)
        if result_recovery and isinstance(backend, CliTurnManager):
            cli_recovery = True
            send = backend.recover_result_contract
        else:
            cli_recovery = False
            send = (
                functools.partial(backend.send_message, provider_retry=True)
                if codex_provider_retry and isinstance(backend, codex.AppServerManager)
                else backend.send_message
            )
        ticket = None
        if session.status != "running":
            launcher_id = await run_file_operation(self.launcher_session_id)
            try:
                ticket = await admission.acquire(launcher_id, state_root=self._state_root(), model_type=session.model_type)
            except asyncio.CancelledError as exc:
                raise AdmissionWaitCancelled(*exc.args) from exc
        try:
            # 同じ入力の順序の中で判定し、送信が例外なく終わってから記録する。  pyfltr: allow-comment
            prefix = await run_file_operation(
                launch_prompts.resource_prefix,
                session.context_deliveries,
                "server",
                SERVER_PLUGIN_ROOT,
                session.engine,
                session.cwd,
            )
            body = prefix.apply(prompt)
            if child_delivery is None:
                if not cli_recovery and isinstance(backend, antigravity.AntigravityManager):
                    result = await backend.send_message(session, body, delivery_id=delivery_id)
                else:
                    result = await send(session, body)
            else:
                assert isinstance(backend, claude.ClaudeServerManager)
                result = await backend.send_message(session, body, child_delivery=child_delivery)
            session.context_deliveries.record(prefix)
        finally:
            if ticket is not None:
                ticket.release()

        if ticket is not None:
            note_admission_wait(session, ticket)
        return result

    async def _child_result_is_terminal(self, session_id: str) -> bool:
        if self._status_writer is None or not shared_layout.valid_session_id(session_id):
            return False
        return (await run_file_operation(self._status_writer.read_result, session_id)) is not None

    async def _advance_child_session_wait(self, session: SessionState) -> None:
        """保留中の結果を、孫sessionの終了・過負荷と利用上限の待機の経過または保持期限に応じて進める。"""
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
                delivery = await self._send_with_resources(session, prompt, child_delivery=attempt)
            except Exception as error:  # noqa: BLE001  # 失敗を配送記録へ保持する
                attempt.cause = attempt.cause or child_delivery_error(error)
                if attempt.outcome == "sent" and not attempt.settled:
                    attempt.outcome = "unconfirmed"
            else:
                if attempt.settled:
                    await self._discard_automatic_reply(session, delivery)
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
            turn_seq = session.turn_seq

            def owns_recovery() -> bool:
                return session.turn_seq == turn_seq and session.pending_result is pending

            reason = session.result_contract_recovery_reason or "返却形式を検査できません"
            session.result_contract_recovery_consumed = True
            try:
                delivery = await self._send_with_resources(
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
                if delivery.get("delivery") == "reply_failed":
                    raise RuntimeError("返却形式の回復入力を配送できませんでした")
            except asyncio.CancelledError:
                if owns_recovery():
                    session.result_contract_recovery_consumed = False
                raise
            except Exception as exc:  # noqa: BLE001  # 回復入力の失敗をsessionのerrorへ記録する
                if not owns_recovery():
                    return
                session.clear_hold()
                # 担当は返却を終えている。続きを頼めなかったことは注記にとどめ、結果を失敗にしない。  # pyfltr: allow-comment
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
            await self._resume_claude_wait(
                session,
                "直前のturnはClaudeの接続の失敗で止まったため、接続先を切り替えて同じ会話を再開した。"
                "この会話に残っている操作と成果物が実際の進み具合である。それを確かめて残る作業を続け、所定の返却形式を返してください。"
                "この会話に操作と成果物が残っていなければ、依頼を最初から実行してください。"
                "接続の切替と最初からの実行は想定外事象として報告しないでください。",
            )
            return
        if session.codex_provider_resume_pending:
            pending = session.pending_result
            assert pending is not None
            try:
                await self._send_with_resources(
                    session,
                    _continuation(codex_providers.CONTINUE_PROMPT, await self._unread_followups(session)),
                    codex_provider_retry=True,
                )
            except Exception:  # noqa: BLE001  # 送信失敗時は保留していた結果へ戻す
                session.clear_hold()
                session.status = pending["status"]
                session.agent_message = pending["agent_message"]
                session.error = pending["error"]
                session.record_turn_completed()
                session.touch()
            return
        if session.overload_resume_at is not None:
            if asyncio.get_running_loop().time() >= session.overload_resume_at:
                await self._resume_after_overload(session)
            return
        if session.usage_limit_resume_at is not None:
            if asyncio.get_running_loop().time() >= session.usage_limit_resume_at:
                await self._resume_after_usage_limit(session)
            elif self._checking_recovery(session):
                pass
            elif resume_waits.payg_check_due(session):
                await self._recheck_claude_wait(session)
            elif session.engine == "codex":
                recheck = getattr(self._backend("codex"), "recheck_usage_limit_wait", None)
                if recheck is not None:
                    recheck(session)
            return

        await consume_agents_wait_background_outputs_async(session)
        if session.engine == "claude" and await self._leave_connection_while_waiting(session):
            return

        own_pending = session.pending_result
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
        writer = self._status_writer
        tracked_turns = {
            child_id: entry.recorded_turn_seq
            for child_id, entry in resolutions.items()
            if entry.recorded_turn_seq is not None
            and entry.phase in session_registry.END_PHASES | session_registry.RELEASED_PHASES
        }
        delivered: set[str] = set()
        if writer is not None and tracked_turns and shared_layout.valid_session_id(session.session_id):
            # 案内の記録は子の結果の待ち行列のroot（移譲後も起動元のroot）にある。  # pyfltr: allow-comment
            by_root: dict[str, dict[str, int]] = {}
            for child_id, turn in tracked_turns.items():
                queue_root = resolutions[child_id].owner_root_session_id or writer.root_session_id
                by_root.setdefault(queue_root, {})[child_id] = turn
            for queue_root, turns in by_root.items():
                journal = wait_journal.journal_path(queue_root, self._state_root())
                delivered |= await run_file_operation(wait_journal.delivered_turns, journal, turns, session.session_id)
            for child_id in sorted(delivered):
                current = await run_file_operation(session_registry.resolve, child_id)
                if session.pending_result is not own_pending:
                    return
                if current.phase is session_registry.Phase.RESUMING or current.recorded_turn_seq != tracked_turns[child_id]:
                    delivered.remove(child_id)
                    continue
                if session.engine == "claude" and not still_tracking(child_id):
                    delivered.remove(child_id)
                    continue
                session.live_child_session_ids.discard(child_id)
                session.discard_child_completions((child_id,))
        if session.pending_result is not own_pending:
            return

        if not cli_turn_may_continue(session) and is_final_response_with_unobserved_children(session):
            self._publish_pending_result(session)
            return
        if (
            delivered
            and own_pending is not None
            and is_background_completion_wait(session)
            and not has_pending_auto_resume_targets(session)
            and not session.terminal_child_session_ids
            and not session.codex_terminal_subagent_thread_ids
            and not session.codex_self_message_observed
            and not result_contract.is_session_wait_statement(session, own_pending.get("agent_message"))
        ):
            self._publish_pending_result(session)
            return
        terminal = {
            session_id
            for session_id, resolution in resolutions.items()
            if resolution.phase in session_registry.END_PHASES and session_id not in delivered
        }
        unobserved: set[str] = set()
        for session_id, resolution in resolutions.items():
            if session_id in delivered or resolution.phase not in {
                session_registry.Phase.MISSING,
                session_registry.Phase.UNREADABLE,
                *session_registry.RELEASED_PHASES,
            }:
                continue

            if await self._child_result_is_terminal(session_id):
                terminal.add(session_id)
                continue
            unobserved.add(session_id)
        if session.engine == "claude" and session.pending_result is not own_pending:
            return
        terminal = {child for child in terminal if still_tracking(child)}
        unobserved = {child for child in unobserved if still_tracking(child)}
        for session_id in terminal:
            session.live_child_session_ids.discard(session_id)
            session.record_child_completion(session_id)

        if not has_pending_auto_resume_targets(session) and (
            session.terminal_child_session_ids
            or session.codex_terminal_subagent_thread_ids
            or session.codex_self_message_observed
            and not session.codex_self_message_repair_consumed
        ):
            identifiers = sorted(session.terminal_child_session_ids | session.codex_terminal_subagent_thread_ids)
            repair_message = session.codex_self_message_observed and not session.codex_self_message_repair_consumed
            prompt = wrap_delivery_body(
                (
                    "あなたが起動した子は終了した。\n"
                    f"終了したsession/thread: {', '.join(identifiers)}\n"
                    "各子の結果を受け取り、残る工程を続けて所定の返却形式を返してください。"
                    if identifiers
                    else "直前のturnの返却本文を確認してください。"
                )
                + (
                    "\n`send_message`で自分宛てに送った本文は委譲元へ届いていない。"
                    "送ろうとした内容の全文を最終応答へ書いて返してください。"
                    if repair_message
                    else ""
                )
                + f"\n{FINAL_RESPONSE_NOTICE}",
            )
            if repair_message:
                session.codex_self_message_repair_consumed = True
            pending_result = session.pending_result
            assert pending_result is not None
            if (
                session.terminal_child_session_ids
                and isinstance(self._backends.get(session.engine), claude.ClaudeServerManager)
                and (held := resume_waits.HeldTurn.capture(session)) is not None
            ):
                attempt = ChildCompletionDelivery(
                    held,
                    {child: session.claude_child_completion_tokens.get(child) for child in session.terminal_child_session_ids},
                )
                await self._advance_claude_child_completion(session, prompt, attempt)
                return
            try:
                delivery = await self._send_with_resources(session, prompt)
                if delivery.get("delivery") == "reply_failed":
                    if repair_message:
                        session.codex_self_message_repair_consumed = False
                    return
            except Exception as exc:  # noqa: BLE001  # 失敗をsessionのerrorへ記録する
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
                return

            session.discard_child_completions(identifiers)
            session.codex_terminal_subagent_thread_ids.difference_update(identifiers)
            await self._discard_automatic_reply(session, delivery)
            return

        # 保留対象が背景taskの終了だけで消えた場合は確定しない。backendはその終了に続く再開turnの結果で
        # 保留中の結果を差し替えるため、ここで確定すると再開turnの結果より先に待機表明の結果を公開してしまう。
        # この場合の確定は再開turnの結果か保留期限の経過に委ねる。
        deadline = auto_resume_wait_deadline(session)
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            self._publish_pending_result(session, unobserved_sessions=unobserved)

    def _publish_pending_result(self, session: SessionState, *, unobserved_sessions: set[str] | None = None) -> None:
        finalize_pending_result(session, unobserved_sessions=unobserved_sessions or ())
        if session.engine == "codex":
            backend = self._backend("codex")
            if isinstance(backend, codex.AppServerManager):
                backend.schedule_archive(session)

    async def _leave_connection_while_waiting(self, session: SessionState) -> bool:
        """`atk agents wait`だけを残して待つ会話を、枠の回復か残高不足の後に次の接続で再開し、真を返す。  pyfltr: allow-comment

        従量課金の会話は、次のturnまで待つと、子が動く何時間もの間そのまま残る。
        残高のない`credits`の会話は、待機のコマンドが終わるとCLIが次のturnを始めて失敗する。
        止めるのは待機のコマンドだけで、子は別のプロセスで動き続ける。待機をやり直せば結果を受け取れる。
        """
        retry_at = session.claude_subscription_retry_at
        now = asyncio.get_running_loop().time()
        if (
            not session.live_tasks
            or now < session.claude_waiting_check_at
            or session.claude_connection != "credits"
            and (retry_at is None or time.time() < retry_at)
            or not resume_waits.waits_only_for_children(session)
        ):
            return False
        session.claude_waiting_check_at = now + resume_waits.WAITING_CHECK_SECONDS
        backend = cast(claude.ClaudeServerManager, self._backend(session.engine))
        if (change := await backend.connection_change(session)) is None:
            return False
        move, reason = change
        async with session.turn_control_lock:
            if session.interrupt_requested or not resume_waits.waits_only_for_children(session):
                return False
            text = resume_waits.stopped_wait_notice(session, reason)
            prompt = _continuation(text, await self._unread_followups(session))
            held = resume_waits.HeldTurn.of(session)
            try:
                await move(session, prompt, finish_on_init_error=False)
            except Exception as error:  # noqa: BLE001  # 移れない時は元の接続で待機を続ける
                _LOG.warning(
                    "claude_waiting_connection_change_failed session_id=%s error=%s", session.session_id, type(error).__name__
                )
                held.restore(session)
                if session.claude_subscription_retry_at is not None:
                    # 戻せない間は、次のturnごとに試し直さない。  # pyfltr: allow-comment
                    session.claude_subscription_retry_at = time.time() + resume_waits.PAYG_CHECK_SECONDS
            else:
                return True
        await self._resume_claude_wait(session, text)
        return True

    async def _resume_claude_wait(self, session: SessionState, text: str) -> None:
        """CLI内の再試行を所有単位ごと回収し、killと同じ境界で同じ会話を再開する。"""
        async with session.turn_control_lock:
            if session.interrupt_requested or not session.awaiting_auto_resume or session.pending_result is None:
                return
            pending = session.pending_result
            held = resume_waits.HeldTurn.of(session)
            prompt = None
            try:
                # 止まったCLIが残りの追送を読み始めた後に照合しないよう、先に止める。  # pyfltr: allow-comment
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
            except BaseException as exc:  # noqa: BLE001  # 失敗・取り消しをsessionのerrorへ記録する
                if isinstance(exc, payg_spending.Refused) and resume_waits.hold_after_payg_refusal(session, held, exc):
                    await self._notify_waiters()
                    return
                session.clear_hold()
                # 前の接続の失敗の文は、担当の回答として残さず、経緯（`cause`）にだけ示す。  # pyfltr: allow-comment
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

    def _checking_recovery(self, session: SessionState) -> bool:
        """解除を待つClaudeの会話で、枠の早い回復を間隔ごとに確かめ始め、確かめている間は真を返す。  pyfltr: allow-comment

        観測の取り直しは秒単位でかかるため、中断と追送の受け付けを止めないよう、周回とは別に進める。
        確かめ終わるまでは従量課金と別の候補へ移さない。枠が戻ったのに課金しないためである。
        """
        limit_type = resume_waits.waited_limit_type(session)
        hold = session.hold
        if limit_type is None or not isinstance(hold, turn_state.UsageLimitWait):
            return False
        checked_at, check = self._recovery_checks.get(session.session_id, (0.0, None))
        if check is not None and not check.done():
            return True
        now = time.time()
        if now - max(checked_at, hold.since) < resume_waits.RECOVERY_CHECK_SECONDS:
            return False
        check = asyncio.create_task(self._release_on_recovery(session, hold, limit_type))
        self._recovery_checks[session.session_id] = (now, check)
        return True

    async def _release_on_recovery(self, session: SessionState, hold: turn_state.UsageLimitWait, limit_type: str) -> None:
        """回復を観測したら待機を今へ繰り上げる。次の周回が、解除予定を迎えた時と同じ処理で続ける。  pyfltr: allow-comment"""
        try:
            recovered = await run_file_operation(
                launch_admission_port.admissions().claude_usage_recovered,
                limit_type,
                hold.since,
                session.model_type or "delegate",
            )
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            _LOG.warning("claude_recovery_check_failed session_id=%s error=%s", session.session_id, type(error).__name__)
            return
        if not recovered or session.hold is not hold or session.interrupt_requested:
            return
        session.hold_result(dataclasses.replace(hold, resume_at=asyncio.get_running_loop().time()))
        _LOG.info(
            "claude_usage_recovered session_id=%s turn=%s limit_type=%s", session.session_id, session.turn_seq, limit_type
        )

    async def _recheck_claude_wait(self, session: SessionState) -> None:
        """利用上限の解除を待つClaudeの会話を、従量課金か別の候補で続けられれば解除予定の前に続ける。  pyfltr: allow-comment

        次の予定を先に進め、確かめている間に待機が変わったら（解除・中断・追送）何もしない。
        """
        resume_waits.schedule_payg_check(session)
        hold = session.hold
        try:
            selected = await run_file_operation(resume_waits.next_route, session)
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            _LOG.warning("claude_payg_check_failed session_id=%s error=%s", session.session_id, type(error).__name__)
            return
        if selected is None or session.hold is not hold or session.interrupt_requested:
            return
        if not isinstance(selected, claude_connection.Connection):
            await self._hand_off_claude_wait(session, selected)
            return
        after_credits = session.claude_connection == "credits"
        resume_waits.begin_payg_retry(session, selected)
        if after_credits:
            # 作業の前なら始め直し、途中なら同じ会話を続ける、接続の失敗の処理に任せる。  # pyfltr: allow-comment
            return
        await self._resume_claude_wait(
            session,
            "直前のturnはClaudeの利用上限で中断したが、従量課金の余地が戻ったため、解除を待たずに同じ会話を再開した。\n"
            "中断前の作業を続け、所定の返却形式を返せ。",
        )

    async def _hand_off_claude_wait(self, session: SessionState, error: configured_model.ChangedModelError) -> None:
        """解除待ちのCLIを止めてから、後任へ引き継ぐ失敗として公開する。  pyfltr: allow-comment

        公開を先にすると、後任が始めた後に、解除を待つCLIが同じ作業を再開しうる。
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
            session.hold_result(turn_state.UsageLimitWait({**hold.result, "error": dict(error)}, hold.resume_at))
            self._publish_pending_result(session)
        await self._notify_waiters()

    async def _resume_after_overload(self, session: SessionState) -> None:
        """過負荷の待機を終えたsessionへ、同じ作業を続ける指示を新しいturnとして送る。"""
        pending_result = session.pending_result
        assert pending_result is not None
        error = pending_result["error"]
        message = error.get("message") if isinstance(error, dict) else None
        prompt = _continuation(
            "直前のturnはモデルの過負荷（serverOverloaded）で中断した。\n"
            f"失敗の内容: {message or 'serverOverloaded'}\n"
            "中断前の作業を続け、所定の返却形式を返せ。",
            await self._unread_followups(session),
        )
        finalize_pending_result(session, touch=False, keep_resume_chain=True)
        try:
            delivery = await self._send_with_resources(session, prompt)
        except Exception as exc:  # noqa: BLE001  # 失敗をsessionのerrorへ記録する
            clear_overload_resume(session)
            session.status = pending_result["status"]
            session.agent_message = pending_result["agent_message"]
            session.error = {**error, "autoResumeError": f"{type(exc).__name__}: {exc}"} if isinstance(error, dict) else error
            session.record_turn_completed()
            session.touch()
            return
        session.api_error = None
        await self._discard_automatic_reply(session, delivery)

    async def _resume_after_usage_limit(self, session: SessionState) -> None:
        """利用上限の解除予定時刻を迎えたsessionへ、同じ作業を続ける指示を新しいturnとして送る。

        再び拒否された場合はbackendが同じ待機へ戻すため、回数と総時間では打ち切らない。
        """
        pending_result = session.pending_result
        assert pending_result is not None
        error = pending_result["error"]
        usage_limit = error.get("usageLimit") if isinstance(error, dict) else None
        limit_type = usage_limit.get("type") if isinstance(usage_limit, dict) else None
        text = (
            f"直前のturnは{session.engine}の利用上限（{limit_type or '不明'}）で中断し、解除を待った。\n"
            "中断前の作業を続け、所定の返却形式を返せ。"
        )
        if session.engine == "claude":
            await self._resume_claude_wait(session, text)
            return
        prompt = _continuation(text, await self._unread_followups(session))
        finalize_pending_result(session, touch=False, keep_resume_chain=True)
        try:
            delivery = await self._send_with_resources(session, prompt)
        except Exception as exc:  # noqa: BLE001  # 失敗をsessionのerrorへ記録する
            clear_usage_limit_wait(session)
            session.status = pending_result["status"]
            session.agent_message = pending_result["agent_message"]
            session.error = {**error, "autoResumeError": f"{type(exc).__name__}: {exc}"} if isinstance(error, dict) else error
            session.record_turn_completed()
            session.touch()
            return
        await self._discard_automatic_reply(session, delivery)

    async def _discard_automatic_reply(self, session: SessionState, delivery: manager_types.BackendReply) -> None:
        previous = delivery.get("previous_result")
        if self._status_writer is not None and isinstance(previous, PreviousResult) and (end := previous.end) is not None:
            await self._status_writer.delete_result_async(session.session_id, collector="auto-resume", expected_end=end)

    async def _claim_resume(self, resume_state: SessionResumeState) -> bool:
        return await run_file_operation(
            session_registry.claim_resume, resume_state.session_id, resume_state.turn_seq, state_root=self._state_root()
        )

    async def _run_resume(
        self,
        resume_state: SessionResumeState,
        prompt: ResumePrompt,
        on_failure: Callable[[str, Exception], Awaitable[None]] | None = None,
    ) -> SessionState:
        """backendの再開を完了し、失敗時だけ再試行用状態を復元する。"""
        session_id = resume_state.session_id
        await run_file_operation(connection_limit.require_session_scope, session_id, self._state_root())
        claimed = False
        try:
            claimed = await self._claim_resume(resume_state)
            if not claimed:
                raise ResumeClaimBusy(
                    f"同じsessionの再開が別の処理で進行しています: {session_id}",
                    next_action="同じ`session_id`を`show`で確認し、`atk agents wait`で終了を観測する",
                )
            backend = self._backend(resume_state.engine)
            # 同じプロセスで止めた会話は送達記録を引き継ぎ、保存状態から復元した会話は最初の入力で送る。  pyfltr: allow-comment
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
            if resume_state.claude_subscription_retry_at is not None:
                provider_args["subscription_retry_at"] = resume_state.claude_subscription_retry_at
            if resume_state.codex_model_provider is not None:
                provider_args = {
                    "model_provider": resume_state.codex_model_provider,
                    "subscription_provider": resume_state.codex_subscription_provider,
                }
            if resume_state.engine == "codex" and resume_state.codex_state_provider is not None:
                provider_args["state_provider"] = resume_state.codex_state_provider
            if resume_state.engine in {"claude", "codex"}:
                provider_args["handoff_prompt"] = resume_state.prompt
            # 止まっているsessionを再び動かす追送も、マシン全体の同時稼働数の上限に空きが出るまで待つ。
            ticket = await admission.acquire(
                await run_file_operation(self.launcher_session_id),
                state_root=self._state_root(),
                model_type=resume_state.model_type,
            )
            try:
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
            finally:
                ticket.release()

            admission_wait_fields(self)[session_id] = ticket.response_fields()
            note_admission_wait(session, ticket)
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
            await session.drain_registration()
            _LOG.info(
                "session_transition event=resume session_id=%s writer=mcp-manager status=%s turn_seq=%d",
                session.session_id,
                session.status,
                session.turn_seq,
            )
            return session
        except BaseException as error:
            if session_id not in self.sessions:
                self.expired_sessions[session_id] = resume_state
            if on_failure is not None and isinstance(error, Exception):
                # 待機側が旧turnを回収済みとして対象から外す前に、失敗通知を確定する。
                await on_failure(session_id, error)
            raise
        finally:
            try:
                if claimed:
                    await run_file_operation(
                        session_registry.release_resume_claim, session_id, resume_state.turn_seq, state_root=self._state_root()
                    )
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
        *,
        on_failure: Callable[[str, Exception], Awaitable[None]] | None = None,
    ) -> tuple[PendingResume, int]:
        """期限切れ状態を一意な進行中再開操作へ原子的に移す。"""
        session_id = resume_state.session_id
        if session_id in self._force_stopping:
            raise ResumeDeferred("強制停止中のため再開は未配送です", next_action="強制停止の結果を確認してから追送する")
        self.expired_sessions.pop(session_id, None)
        self.stopped_sessions.pop(session_id, None)
        resume_prompt = ResumePrompt(prompt)
        task = asyncio.create_task(self._run_resume(resume_state, resume_prompt, on_failure))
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
            if session is None:
                self.expired_sessions.pop(identifier, None)
                self.stopped_sessions[identifier] = resume_state
            if self._pending_resumes.get(identifier) is pending:
                self._pending_resumes.pop(identifier, None)
            await self._notify_waiters()
            raise ActionableError(
                "再開待ちを取り消した。新しいturnが成立しておらず、中断要求は未配送です",
                next_action="showで元のturnを確認し、未回収の結果はwaitで回収する",
            )
        pending.discard_previous_result()
        self.expired_sessions.pop(session.session_id, None)
        if self._pending_resumes.get(session.session_id) is pending:
            self._pending_resumes.pop(session.session_id, None)
        session.status = "interrupted"
        session.record_turn_completed()
        session.interrupt_requested = False
        session.touch()
        await self._notify_waiters()
        return session, False

    async def _resume_and_reply(
        self,
        resume_state: SessionResumeState,
        prompt: str,
        previous_result: manager_types.StoppedResult | None = None,
    ) -> manager_types.Delivered:
        """保存済みの最小状態から同じ会話を再開し、公開契約の応答を返す。

        再開は結果保持期限の経過と所有主体の終了の双方を契機とする。
        結果本文を保持したまま所有主体だけが終了した場合は、直前結果を応答へ含める。
        """
        await self._wait_for_resource_release(resume_state.session_id)
        await launch_requests.reject_stale_role_reply(resume_state)
        if previous_result and self._status_writer is not None and not self._is_registry_resume_state(resume_state):
            await self._status_writer.retain_result_async(resume_state)
        pending, ticket = self._start_resume(
            resume_state,
            prompt,
            previous_result,
        )
        return cast(manager_types.Delivered, await self._resume_response(pending, ticket))
