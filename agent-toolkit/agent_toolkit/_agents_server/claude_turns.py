"""Claudeのturn結果と継続コマンドの処理。"""

from __future__ import annotations

import contextlib

# Codexだけを使う場合はClaude Agent SDKを読み込まない。
import logging
import pathlib
import re
import traceback
from collections.abc import Awaitable, Callable
from typing import Any, cast

from agent_toolkit._agents_server import (
    claude_mcp,
    configured_model,
    engine_types,
    launch_requests,
    result_contract,
    result_projection,
    resume_waits,
    service_turns,
    turn_state,
    wait_output_tracking,
)
from agent_toolkit._agents_server import plugin_root as plugin_roots
from agent_toolkit._agents_server.claude_channels import (
    ChildCompletionDelivery,
    _Command,
    _CommandChannel,
    child_delivery_error,
)
from agent_toolkit._agents_server.claude_diagnostics import _InitializationDiagnostic
from agent_toolkit._agents_server.claude_messages import is_model_less_task_notification
from agent_toolkit._agents_server.claude_plugins import ClaudePluginReloader
from agent_toolkit._agents_server.claude_runtime import ClaudeRuntime, query_child_completion
from agent_toolkit._agents_server.context_deliveries import ContextDeliveries
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.launch_prompts import resource_prefix
from agent_toolkit._agents_server.service_claude_io import SdkResource
from agent_toolkit._agents_server.state import SessionState, begin_reply
from agent_toolkit._agents_server.state_resume import NEW_INSTRUCTION
from agent_toolkit._common.next_action import ActionableError

_LOG = logging.getLogger("agent-toolkit.agents-server.claude")
_RESOURCE_BLOCK = re.compile(
    r'\A(?:<atk-auto source="agents-server" kind="delivery">\n)?'
    r'(?P<resources><atk-auto source="agent-toolkit" kind="plugin-resources">\n.*?\n</atk-auto>'
    r'(?:\n\n<atk-auto source="agent-toolkit" kind="caller-runtime">\n.*?\n</atk-auto>)?)',
    flags=re.DOTALL,
)

_AUTO_MODE_UNCHECKED_MARK = "[auto_mode_unchecked]"


def _only_unchecked_actions(message: Any) -> bool:
    """最終の返却があり、失敗の理由がauto modeの未確認だけの結果か返す。

    Claude Codeは、auto modeが確認できず実行しなかった操作があると、最終の返却を持つ結果でも`is_error`を真にし、
    印で終わる定型文を`errors`へ入れる。根拠は`docs/development/audit-records-delegation-waiting.md`の次の節にある。
    「agent-toolkit/agent_toolkit/_agents_server/claude_turns.py：未確認の操作がある結果：2026年12月21日」

    pyfltr: allow-comment
    """
    result = getattr(message, "result", None)
    errors = getattr(message, "errors", None)
    return (
        isinstance(result, str)
        and bool(result.strip())
        and isinstance(errors, list)
        and bool(errors)
        and all(isinstance(item, str) and item.rstrip().endswith(_AUTO_MODE_UNCHECKED_MARK) for item in errors)
        and getattr(message, "api_error_status", None) is None
        and getattr(message, "terminal_reason", None) in {None, "completed"}
    )


class ClaudeTurns(ClaudeRuntime):
    @staticmethod
    async def _watch_plugin_changes(reloader: ClaudePluginReloader, channel: _CommandChannel) -> None:
        while True:
            await reloader.wait_for_change()
            reloader.request_reload()
            await channel.send("plugin_reload", "")

    @staticmethod
    async def _query_with_resources(
        client: Any,
        reloader: ClaudePluginReloader | SdkResource,
        cwd: str,
        deliveries: ContextDeliveries,
        body: str,
        child_delivery: ChildCompletionDelivery | None = None,
    ) -> None:
        # 管理サービスの配布物と子が再読込する役割資源は寿命が異なるため、最新の参照先を入力へ添える。  pyfltr: allow-comment
        # managerの前置は差し替え、前置のない入力へは再読込後の本文が未送達のときだけ追記する。  pyfltr: allow-comment
        prefix = None
        root = reloader.plugin_path
        if root is not None and (root != plugin_roots.SERVER_PLUGIN_ROOT or reloader.updated):
            match = _RESOURCE_BLOCK.search(body)
            prefix = await run_file_operation(
                resource_prefix, deliveries, "reload", root, "claude", cwd, required=match is not None
            )
            if match is not None:
                body = body[: match.start("resources")] + prefix.text + body[match.end("resources") :]
            elif prefix.text:
                body += "\n\n" + prefix.text
        if child_delivery is None:
            await client.query(body)
        else:
            await ClaudeTurns._query_child_completion(client, body, child_delivery)
        if prefix is not None:
            deliveries.record(prefix)

    @staticmethod
    async def _query_child_completion(client: Any, body: str, delivery: ChildCompletionDelivery) -> None:
        delivery.outcome = "unconfirmed"
        delivery.outcome, delivery.cause = (
            await client.query_child_completion(body)
            if isinstance(client, SdkResource)
            else await query_child_completion(client, body)
        )
        if delivery.outcome != "sent":
            raise RuntimeError("Claudeの子完了通知の書込みは確認されていません")

    @staticmethod
    async def _recover_mcp_connections(client: Any, initialization: dict[str, Any], session: SessionState) -> None:
        def report_pending(warnings: tuple[str, ...]) -> None:
            session.claude_mcp_diagnostics = warnings

        session.claude_mcp_diagnostics = await claude_mcp.recover_connections(
            client, initialization, session.session_id, report_pending=report_pending
        )

    async def _consume_result_message(self, session: SessionState, message: Any) -> None:
        if is_model_less_task_notification(message):
            if (
                resume_waits.is_background_completion_wait(session)
                and not session.terminal_child_session_ids
                and not resume_waits.has_pending_auto_resume_targets(session)
            ):
                await self._finalize_pending_result(session)
            return
        await wait_output_tracking.consume_agents_wait_background_outputs_async(session)
        result = self._result_values(session, message)
        if session.interrupt_requested:
            # killの所有者がCLIの終了を確認してから公開する。後着の失敗結果を回復の契機へ戻さない。
            session.hold_result(turn_state.InterruptedWait({**result, "status": "interrupted"}))
            return
        if result["status"] == "failed" and isinstance(result["error"], dict) and result["error"].get("apiErrorStatus") == 429:
            limit = session.usage_limit
            model_checked = limit is not None and limit.status == "rejected"
            changed = await configured_model.changed_model_error(session) if model_checked else None
            if session.claude_connection == "subscription" and "credits" in session.claude_connection_failures:
                _LOG.info(
                    "credits切替後のClaude 429終了通知: session_id=%s turn=%s model_checked=%s model_changed=%s",
                    session.session_id,
                    session.turn_seq,
                    model_checked,
                    changed is not None,
                )
            if changed is not None:
                self._finalize_turn(session, {**result, "error": changed})
                return
        if session.claude_api_resume_pending:
            if result["status"] == "completed":
                session.api_error = None
            return
        if session.usage_limit_resume_at is not None:
            if result["status"] != "completed":
                return
            resume_waits.clear_usage_limit_wait(session)
            session.api_error = None
            session.usage_limit = None

        if session.effort_resume_turn != session.turn_seq and result_contract.hold_invalid_result(
            session, cast(dict[str, Any], result)
        ):
            return
        if resume_waits.begin_usage_limit_wait(session, cast(dict[str, Any], result)):
            return
        if configured_model.is_handoff_error(result["error"]):
            # 残るバックグラウンドの処理が同じ作業を再開しないよう、CLIを止めて失敗で確定する。  # pyfltr: allow-comment
            session.agent_message = result["agent_message"]
            raise configured_model.ConfiguredModelChanged(result["error"])
        # 自動再開したturnもバックグラウンドタスクを残して待機を表明し得るため、`origin`によらず保留を判定する。
        # 完了通知は`ResultMessage`より前にも届く。Stop hookの実行中にバックグラウンドタスクが終わると、
        # その通知で追跡集合は空になるが、CLIは`ResultMessage`の後に通知の再開turnを開始する。
        # 次のturnの有無はCLIの`idle`の報告だけが確定できるため、報告が`idle`になるまで保留し、
        # `session_state_changed`の分岐で確定する。この判定はMCP層の再開済みsessionにも適用する。
        # 根拠としたSDKのバージョンと順序は`docs/development/audit-records.md`の次の節にある。
        # 「agent-toolkit/agent_toolkit/_agents_server/claude.py：結果の保留とturn状態の報告：2026年10月4日」
        if resume_waits.has_pending_auto_resume_targets(session):
            self._log_turn_state_fallback(session)
            resume_waits.begin_auto_resume_wait(session, cast(dict[str, Any], result))
            session.touch()
        else:
            self._log_turn_state_fallback(session)
            self._finalize_turn(session, result)

    async def _handle_command(
        self,
        client: Any,
        session: SessionState | None,
        command: _Command,
        iterator: Any,
        *,
        query: Callable[..., Awaitable[None]] | None = None,
        reloader: ClaudePluginReloader | SdkResource | None = None,
    ) -> Any:
        payg = command[4]
        if payg is None or command[2].cancelled():
            return await self._process_command(client, session, command, iterator, query=query, reloader=reloader)
        payg.owned = True
        try:
            return await self._process_command(client, session, command, iterator, query=query, reloader=reloader)
        finally:
            payg.release_unbound()

    async def _process_command(
        self,
        client: Any,
        session: SessionState | None,
        command: _Command,
        iterator: Any,
        *,
        query: Callable[..., Awaitable[None]] | None,
        reloader: ClaudePluginReloader | SdkResource | None,
    ) -> Any:
        command_kind, prompt, future, child_delivery, payg, new_instruction = command
        if command_kind == "plugin_reload":
            if not future.done():
                future.set_result(("plugins_pending", None))
            return iterator
        if session is None:
            if not future.done():
                future.set_exception(ValueError("Claude session initialization is incomplete"))
            return iterator
        if command_kind == "interrupt":
            if session.terminal:
                if not future.done():
                    future.set_result(("interrupt_accepted", None))
                return iterator
            try:
                await client.interrupt()
            except Exception as exc:  # noqa: BLE001  # 失敗を要求のfutureへ伝える
                session.interrupt_requested = False
                session.touch()
                if not future.done():
                    future.set_exception(exc)
            else:
                if session.awaiting_auto_resume:
                    # モデルのturnは終わっており、Claude Code CLIはturnの外で受けた中断要求へ`ResultMessage`を返さない。
                    # 以後の再開turnは読まず、killの所有者が資源を回収してから停止結果を確定する。
                    iterator = None
                if not future.done():
                    future.set_result(("interrupt_accepted", None))
            await self._notify_waiters()
            return iterator
        if future.cancelled():
            return iterator
        if command_kind == "effort":
            try:
                # Python SDK 0.2.179に公開setterがないため、CLIの既存制御プロトコルを所有キューから送る。
                # 起動時の--effortを重ねるだけでは、CLIが自発的に始める次turnへ反映できない。
                await client._query._send_control_request(
                    {"subtype": "apply_flag_settings", "settings": {"effortLevel": prompt}}
                )
            except Exception as error:  # noqa: BLE001  # 失敗を要求のfutureへ伝える
                if not future.done():
                    future.set_exception(error)
            else:
                session.claude_applied_effort = prompt
                session.touch()
                if not future.done():
                    future.set_result(("effort_applied", None))
            return iterator
        if child_delivery is not None and not child_delivery.accept(session):
            if not future.done():
                future.set_result(("reply_failed", None))
            return iterator
        if reloader is not None:
            await reloader.reload_if_idle(client, session)
        held = resume_waits.HeldTurn.capture(session)
        kind = "reply" if session.terminal or session.awaiting_auto_resume or held is not None else "steer"
        if kind == "reply":
            try:
                await launch_requests.reject_stale_role_reply(session)
            except ActionableError as error:
                if not future.done():
                    future.set_exception(error)
                return iterator
        previous_result = session.previous_result() if kind == "reply" and held is None else None
        try:
            gate = service_turns.current()
            channel = self._channels.get(session.session_id)
            ticket = channel.tickets.get(future) if channel else None
            admission = (
                gate.admit(new_turn=kind == "reply", session_id=session.session_id, ticket=ticket)
                if gate
                else contextlib.nullcontext()
            )
            async with admission:
                if child_delivery is not None and not child_delivery.available(session):
                    if not future.done():
                        future.set_result(("reply_failed", None))
                    return iterator
                if session.awaiting_auto_resume and not resume_waits.is_observation_preserving_reply(session):
                    await self._finalize_pending_result(session)
                    previous_result = session.previous_result()
                if kind == "reply":
                    with NEW_INSTRUCTION.set(new_instruction):
                        begin_reply(session, preserve_waits=held is not None)
                    if child_delivery is not None:
                        child_delivery.reply_key = (session.turn_seq, session.started_at)
                # 前のturnの確定の後、送る直前に結び付ける。送れなかった仮計上は取り消す。  pyfltr: allow-comment
                if payg is not None:
                    payg.bind(session)
                if child_delivery is None:
                    await (query or client.query)(prompt)
                elif query is None:
                    await self._query_child_completion(client, prompt, child_delivery)
                else:
                    await query(prompt, child_delivery=child_delivery)
                if child_delivery is None or child_delivery.consume(session):
                    session.record_turn_sent()
        except service_turns.MoveRequired as error:
            if not future.done():
                future.set_exception(error)
            return iterator
        except Exception as exc:  # noqa: BLE001  # 配送結果の分類へ変換して返す
            if payg is not None and child_delivery is not None and child_delivery.outcome == "not_sent":
                payg.unbind()
            if child_delivery is not None and child_delivery.outcome == "unconfirmed":
                child_delivery.cause = child_delivery.cause or child_delivery_error(exc)
                child_delivery.fail(session)
                if not future.done():
                    future.set_result(("reply_ambiguous", None))
            elif held is not None:
                if child_delivery is None or child_delivery.owns_reply(session):
                    # 待機へ戻す処理もturnの終了を記録する。送信は不明なので仮計上は閉じずに残す。  pyfltr: allow-comment
                    sent = payg if payg is not None and payg.session is not None else None
                    if sent is not None:
                        sent.unbind()
                    held.restore(session)
                    if sent is not None:
                        sent.bind(session)
                if child_delivery is not None and child_delivery.available(session):
                    child_delivery.retry_or_fail(session)
                if iterator is None and not session.terminal:
                    iterator = aiter(client.receive_messages())
                if not future.done():
                    future.set_result(("reply_failed", None))
            elif kind == "reply":
                self._record_failure(session, exc)
                if not future.done():
                    future.set_result(("reply_failed", previous_result))
            elif not future.done():
                future.set_exception(exc)
            await self._notify_waiters()
            return iterator
        if kind == "reply":
            if not future.done():
                future.set_result(("reply_started", previous_result))
        elif not future.done():
            future.set_result(("steered", None))
        session.retention_deadline = None
        session.touch()
        await self._notify_waiters()

        return aiter(client.receive_messages()) if kind == "reply" and iterator is None else iterator

    @staticmethod
    def _result_values(session: SessionState, message: Any) -> engine_types.TurnResult:
        terminal_reason = getattr(message, "terminal_reason", None)
        if terminal_reason in {"aborted_streaming", "aborted_tools"}:
            status = "interrupted"
        else:
            status = "failed" if bool(getattr(message, "is_error", False)) else "completed"
        result = getattr(message, "result", None)
        agent_message = result if isinstance(result, str) and result.strip() else session.agent_message
        error: dict[str, Any] | None = None
        errors = getattr(message, "errors", None)
        if status != "interrupted" and getattr(message, "stop_reason", None) == "refusal":
            status = "failed"
            error = {
                "type": result_projection.CLAUDE_REFUSAL_ERROR,
                "message": "Claudeが依頼を拒否した（stop_reason=refusal）",
                "stopReason": "refusal",
            }
        elif status == "failed" and _only_unchecked_actions(message):
            status = "completed"
            error = {
                "type": result_projection.CLAUDE_UNCHECKED_ERROR,
                "message": "; ".join(str(item) for item in cast(list[Any], errors)),
            }
        elif status == "completed" and not agent_message.strip():
            status = "failed"
            error = {"message": "Claude Agent SDK returned no assistant output"}
        if status == "failed":
            if error is not None:
                pass
            elif isinstance(errors, list) and errors:
                error = {"message": "; ".join(str(item) for item in errors)}
            elif isinstance(result, str) and result:
                error = {"message": result}
            else:
                error = {"message": "Claude Agent SDK returned an error"}
            # `api_error_status`は失敗したAPI呼び出しのHTTPステータスを示す。
            # MCP層がengineの可用性を判定するために保持する。
            api_error_status = getattr(message, "api_error_status", None)
            if isinstance(api_error_status, int):
                error["apiErrorStatus"] = api_error_status
        return {"status": status, "agent_message": agent_message, "error": error}

    @staticmethod
    def _finalize_turn(session: SessionState, result: engine_types.TurnResult) -> None:
        session.clear_hold()
        session.status = result["status"]
        session.agent_message = result["agent_message"]
        session.error = result["error"]
        session.record_turn_completed()
        session.touch()

    @staticmethod
    def _log_turn_state_fallback(session: SessionState) -> None:
        if session.cli_turn_state is not None or session.cli_turn_state_fallback_logged:
            return
        session.cli_turn_state_fallback_logged = True
        _LOG.warning(
            "claude_turn_state_unreported session_id=%s: CLIのturn状態の報告が無いため、結果の保留を追跡集合だけで判定する",
            session.session_id,
        )

    @classmethod
    async def _finalize_pending_result(cls, session: SessionState) -> None:
        """保留した終了時の結果を確定する。

        Claude backendはタスク完了通知と孫sessionの終了によって同一sessionを再開できるため終了時の結果を保留する。
        Codex backendは孫sessionの終了による再開だけを持ち、同じ保留をMCP層の監視が確定する。
        確定の時点で残るバックグラウンドタスクと孫sessionの`error`への記録は、確定の契機によらず共通処理が行う。
        """
        await wait_output_tracking.consume_agents_wait_background_outputs_async(session)
        resume_waits.finalize_pending_result(session)

    @classmethod
    def _record_failure(
        cls,
        session: SessionState,
        error: BaseException,
        *,
        diagnostic: _InitializationDiagnostic | None = None,
    ) -> None:
        """失敗を終了時の結果へ確定し、初期化の完了後に生じた失敗へは原因の特定に要する診断を添える。"""
        if isinstance(error, configured_model.ConfiguredModelChanged):
            cls._finalize_turn(session, {"status": "failed", "agent_message": session.agent_message, "error": error.error})
            return
        failure: dict[str, Any] = {"message": str(error) or error.__class__.__name__}
        if diagnostic is not None:
            stderr = diagnostic.stderr.strip()
            failure.update(
                engine=session.engine or "claude",
                model=session.model,
                stderr=stderr,
                childPid=diagnostic.child_pid,
                debugFile=diagnostic.debug_file,
            )
            if isinstance(error, KeyError):
                locations = [
                    f"{pathlib.Path(frame.f_code.co_filename).name}:{frame.f_code.co_name}:{line}"
                    for frame, line in traceback.walk_tb(error.__traceback__)
                ]
                _LOG.error("claude_key_error_trace frames=%s", " > ".join(locations))
            _LOG.error(
                "claude_session_failure session_id=%s engine=%s model=%s child_pid=%s debug_file=%s error=%s stderr=%s",
                session.session_id,
                session.engine or "claude",
                session.model,
                diagnostic.child_pid,
                diagnostic.debug_file,
                "KeyError" if isinstance(error, KeyError) else f"{type(error).__name__}: {error}",
                stderr,
            )
        cls._finalize_turn(
            session,
            {"status": "failed", "agent_message": session.agent_message, "error": failure},
        )

    async def _notify_waiters(self) -> None:
        async with self._condition:
            self._condition.notify_all()
