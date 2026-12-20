"""Codex通知の状態反映と子thread追跡。"""

from __future__ import annotations

import asyncio
import logging
import typing
from collections.abc import Mapping
from typing import Any

from agent_toolkit._agents_server import (
    codex_providers,
    codex_quota,
    compaction_metrics,
    configured_model,
    context_usage,
    result_contract,
    resume_waits,
    turn_state,
    wait_output_tracking,
)
from agent_toolkit._agents_server.codex_mcp_recovery import MCP_NOTIFICATIONS
from agent_toolkit._agents_server.codex_protocol import (
    AppServerError,
    JsonRpcResponseError,
    _public_turn_status,
    _thread_id_from,
    _turn_id_from,
    redact_diagnostic,
)
from agent_toolkit._agents_server.state import TERMINAL_STATUSES, SessionState, append_bounded
from agent_toolkit._agents_server.wait_output_tracking import consume_agents_server_tool_result
from agent_toolkit._common.shell_segments import extract_execution_segments
from agent_toolkit._common.shell_tokens import is_agents_wait_command
from agent_toolkit._common.status_reader import EndStatus

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.codex_manager_contract import CodexManager

STOP_REASON_KEY = "stopReason"
STOP_EVIDENCE_KEY = "stopEvidence"
STOP_PRECOMPACT_HOOK = "precompactHook"
STOP_COMPACTION = "compaction"
STOP_UNKNOWN = "unknown"

# `item/started`のうちモデル出力に数えないitem種別。
# `userMessage`はモデル呼び出しより前に届く入力の記録で、利用上限の失敗はその後に起こり得る。
# codex-cli 0.157.0の通常のturnでは`userMessage`の後に`reasoning`が届いた（2026年9月26日の実行で確認）。
_NON_MODEL_OUTPUT_ITEM_TYPES = frozenset({"userMessage", "hookPrompt", "contextCompaction"})


# Codex CLI 0.148.0のServerRequest schemaで確認した全server-initiated request:
# item/commandExecution/requestApproval・item/fileChange/requestApproval・
# item/tool/requestUserInput・mcpServer/elicitation/request・
# item/permissions/requestApproval・item/tool/call・
# account/chatgptAuthTokens/refresh・attestation/generate・
# applyPatchApproval・execCommandApproval。
# 承認用の公開MCP toolは設けず、readerで必ず応答して非対話で受けたリクエストをfailedへ記録する。


_LOG = logging.getLogger("agent-toolkit.agents-server.codex")
QUOTA_RETRY_INTERVAL = 30.0
QUOTA_RPC_TIMEOUT = 30.0

# (thread, turn)ごとに観測した圧縮の事実。`turn/completed`で失敗の理由の根拠に使い、取り出して消す。  pyfltr: allow-comment
# 圧縮前フックの停止と圧縮の完了だけを記録するため、件数は圧縮が起きたturnの数に限られる。  pyfltr: allow-comment
_TURN_COMPACTION_EVIDENCE: dict[tuple[str, str], dict[str, str]] = {}


def _compaction_evidence(session: SessionState) -> dict[str, str] | None:
    return _TURN_COMPACTION_EVIDENCE.setdefault((session.session_id, session.turn_id), {}) if session.turn_id else None


def _forget_compaction_evidence(session_id: str) -> None:
    for key in [key for key in _TURN_COMPACTION_EVIDENCE if key[0] == session_id]:
        del _TURN_COMPACTION_EVIDENCE[key]


def _precompact_stop_text(run: object) -> str | None:
    if not isinstance(run, dict) or run.get("eventName") != "preCompact" or run.get("status") != "stopped":
        return None
    entries = run.get("entries")
    texts = (
        [
            entry["text"]
            for entry in entries
            if isinstance(entry, dict) and entry.get("kind") == "stop" and isinstance(entry.get("text"), str)
        ]
        if isinstance(entries, list)
        else []
    )
    return " ".join(texts)


def _classify_stop(
    status: EndStatus, error: Any, evidence: Mapping[str, str], compaction_in_progress: bool
) -> tuple[EndStatus, Any]:
    """依頼していない停止と失敗へ、観測した事実に見合う停止理由を`error`へ残す。  pyfltr: allow-comment

    圧縮前フックの停止と、圧縮のitemが完了する前のturnの終了は、圧縮が停止の原因である事実として扱う。
    圧縮の完了後の失敗は時間の前後しか分からないため、理由を不明とし、その根拠を残す。
    """
    base = dict(error) if isinstance(error, dict) else {"message": error} if isinstance(error, str) and error else {}
    if (stop_text := evidence.get("precompact_stop")) is not None and status in {"failed", "interrupted"}:
        return "failed", {
            **base,
            "message": base.get("message") or "Codexの圧縮前フックがturnを止めた",
            STOP_REASON_KEY: STOP_PRECOMPACT_HOOK,
            STOP_EVIDENCE_KEY: "同じturnのhook/completedがeventName=preCompact・status=stoppedを通知した"
            + (f": {stop_text}" if stop_text else ""),
        }
    if status != "failed" or STOP_REASON_KEY in base:
        return status, error
    if compaction_in_progress:
        return status, {
            **base,
            "message": base.get("message") or "Codexの圧縮の途中でturnが失敗した",
            STOP_REASON_KEY: STOP_COMPACTION,
            STOP_EVIDENCE_KEY: ("contextCompactionのitem/startedに対応するitem/completedより先にturn/completedが届いた"),
        }
    if base:
        return status, error
    return status, {
        "message": "Codexがturnを失敗で終えたが、理由を通知しなかった",
        STOP_REASON_KEY: STOP_UNKNOWN,
        STOP_EVIDENCE_KEY: (
            "同じturnで圧縮が完了した後に失敗したが、因果関係を示す通知は無い（時間の前後だけ）"
            if "compacted" in evidence
            else "turn/completedにerrorが無く、同じturnに圧縮・フックの停止の通知も無い"
        ),
    }


class CodexNotificationsMixin:
    """Codex通知の状態反映と子thread追跡。

    AppServerManagerへ合成して使うため、各メソッドでは合成後の共有状態と他の責務を参照する。
    """

    async def _handle_notification(
        self: CodexManager,
        message: dict[str, Any],
        *,
        client: Any = None,
        replaying_reply: turn_state.CodexReplyStart | None = None,
    ) -> set[str]:
        """App Server通知をsession状態へ反映する。

        Codex CLI 0.153.4では``contextCompaction``の``item/started``と
        ``item/completed``がそれぞれミリ秒単位の必須時刻を持つ。
        監査記録は``docs/development/audit-records.md``の
        「agent-toolkit/agent_toolkit/_agents_server/codex.py：コンパクション計測通知：2026年9月10日」に置く。
        """
        affected: set[str] = set()
        method = message.get("method")
        params = message.get("params")
        if not isinstance(method, str) or not isinstance(params, dict):
            return affected
        if method in codex_quota.ACCOUNT_CHANGED or method == codex_quota.QUOTA_NOTIFICATION:
            await self._handle_quota_notification(method, params, client)
            return affected
        if client is not None and method in MCP_NOTIFICATIONS:
            recovery = getattr(client, "mcp_recovery", None)
            if recovery is not None and (target := recovery.observe(message)) is not None:
                # 通知はRPC readerの中で処理する。状態照会の応答を読むreaderを止めない。 pyfltr: allow-comment
                async def reconnect() -> None:
                    try:
                        await recovery.queue_reload(client.request, *target)
                    except (AppServerError, TimeoutError, OSError) as error:
                        _LOG.warning("CodexのMCP再接続を予約できない: %s", type(error).__name__)

                task = asyncio.create_task(reconnect())
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)
        thread_id = _thread_id_from(params)
        if method == "thread/tokenUsage/updated":
            thread_id = params.get("threadId")
            session = self.sessions.get(thread_id) if isinstance(thread_id, str) else None
            if session is None or session.engine != "codex" or not session.turn_id or params.get("turnId") != session.turn_id:
                return affected
            usage = params.get("tokenUsage")
            if not isinstance(usage, dict):
                return affected
            last = usage.get("last")
            if isinstance(last, dict):
                affected.add(session.session_id)
                context_usage.record_context_usage(session, last.get("totalTokens"), usage.get("modelContextWindow"))
            return affected
        if method == "thread/closed":
            close_event = self._resume_close_events.get(_thread_id_from(params) or "")
            if close_event is not None:
                close_event.set()
                await self._notify_waiters()
            return affected
        if method == "thread/started":
            thread = params.get("thread")
            if isinstance(thread, dict):
                owner = self._find_thread_owner(thread.get("parentThreadId"))
                if owner is not None and isinstance(thread.get("id"), str):
                    affected.add(owner.session_id)
                    owner.codex_subagent_thread_ids.add(thread["id"])
        session = self._find_session(params)
        if session is None:
            owner = self._find_thread_owner(_thread_id_from(params))
            if owner is not None:
                affected.add(owner.session_id)
                child_thread_id = _thread_id_from(params)
                if method == "turn/completed" and isinstance(child_thread_id, str):
                    owner.codex_live_subagent_thread_ids.discard(child_thread_id)
                    owner.codex_terminal_subagent_thread_ids.add(child_thread_id)
                self._track_subagent_thread(
                    owner,
                    params.get("item"),
                    source_thread_id=child_thread_id,
                    source_turn_id=self._notification_turn_id(params),
                )
                turn = params.get("turn")
                if isinstance(turn, dict) and isinstance(turn.get("items"), list):
                    for item in turn["items"]:
                        self._track_subagent_thread(
                            owner,
                            item,
                            source_thread_id=child_thread_id,
                            source_turn_id=self._notification_turn_id(params),
                        )
            return affected
        notification_turn_id = self._notification_turn_id(params)
        if (reply := session.codex_reply_start) is not None and reply is not replaying_reply:
            if notification_turn_id is not None:
                reply.notifications.append(message)
            return affected
        if session.turn_completed and (
            replaying_reply is not None
            or (
                notification_turn_id
                and notification_turn_id == session.turn_id
                and method in {"turn/started", "turn/completed"}
            )
        ):
            return affected
        if session.turn_start_ambiguous and not session.turn_id and not session.codex_start_requested:
            return affected
        if notification_turn_id is not None and session.turn_id and notification_turn_id != session.turn_id:
            return affected
        affected.add(session.session_id)
        if method == "error":
            if params.get("willRetry") is True:
                error = params.get("error")
                info = error.get("codexErrorInfo") if isinstance(error, dict) else None
                error_type = next(iter(info), "api_error") if isinstance(info, dict) else str(info or "api_error")
                detail = info.get(error_type) if isinstance(info, dict) else None
                status = detail.get("httpStatusCode") if isinstance(detail, dict) else None
                session.record_api_error(
                    error_type, status if isinstance(status, int) and not isinstance(status, bool) else None
                )
                await self._notify_waiters()
            return affected
        item = params.get("item")
        if (
            method
            in {
                "turn/completed",
                "item/agentMessage/delta",
                "item/reasoning/textDelta",
                "item/reasoning/summaryTextDelta",
            }
            or (
                method == "item/started"
                and isinstance(item, dict)
                and item.get("type") not in _NON_MODEL_OUTPUT_ITEM_TYPES
                and item.get("type") != "subAgentActivity"
            )
            or (method == "item/completed" and isinstance(item, dict) and item.get("type") in {"agentMessage", "reasoning"})
        ):
            session.api_error = None
        turn = params.get("turn")
        if method == "turn/started":
            _forget_compaction_evidence(session.session_id)
            session.record_turn_sent()
            if isinstance(turn, dict):
                turn_id = turn.get("id")
                if isinstance(turn_id, str):
                    session.record_turn_started(turn_id)
            if not session.failure_pending_completion:
                session.status = "running"
        elif method == "turn/completed":
            if isinstance(turn, dict):
                await self._consume_items(session, turn.get("items"))
            await wait_output_tracking.consume_agents_wait_background_outputs_async(session)
            failure_pending_completion = session.failure_pending_completion
            status = session.status
            error = session.error
            if isinstance(turn, dict):
                turn_id = turn.get("id")
                if isinstance(turn_id, str):
                    session.turn_id = turn_id
                if not failure_pending_completion:
                    status = _public_turn_status(turn.get("status"))
                turn_error = turn.get("error")
                if turn_error is not None or not failure_pending_completion:
                    error = turn_error
            else:
                status = "failed"
                error = "turn/completed did not contain turn"
            if status not in TERMINAL_STATUSES:
                status = "failed"
            evidence = _TURN_COMPACTION_EVIDENCE.pop((session.session_id, session.turn_id), {})
            if not failure_pending_completion and not session.interrupt_requested:
                status, error = _classify_stop(
                    typing.cast(EndStatus, status), error, evidence, bool(session.compaction_started_at_ms)
                )
            changed = (
                await configured_model.changed_model_error(session, error)
                if status == "failed"
                and not session.interrupt_requested
                and isinstance(error, dict)
                and error.get("codexErrorInfo") == "usageLimitExceeded"
                else None
            )
            if changed is not None:
                error = changed
            limit = await self._read_usage_limit_failure(session, error) if status == "failed" else None
            auto_reset = limit is not None and await self._auto_reset_configured(session)
            session.status = status
            session.error = error
            session.record_turn_completed()
            if session.status == "completed":
                session.codex_attempted_provider_ids = {session.codex_model_provider} if session.codex_model_provider else set()
            result = {"status": session.status, "agent_message": session.agent_message, "error": session.error}
            held_by_result_contract = (
                changed is None
                and session.effort_resume_turn != session.turn_seq
                and result_contract.hold_invalid_result(session, result, allow_hold=not session.interrupt_requested)
            )
            if not held_by_result_contract:
                session.status = result["status"]
                session.error = result["error"]
            if session.interrupt_requested:
                session.clear_hold()
                unobserved = (
                    session.live_child_session_ids | session.terminal_child_session_ids | session.codex_live_subagent_thread_ids
                )
                resume_waits.record_unobserved_sessions(session, unobserved, touch=False)
            elif changed is not None:
                session.clear_hold()
            elif held_by_result_contract:
                pass
            elif resume_waits.has_pending_auto_resume_targets(session) or (
                session.codex_self_message_observed and not session.codex_self_message_repair_consumed
            ):
                # 未観測の孫sessionが残るturnは、待機表明を完了報告として公開せずに結果を保留する。
                # 監査記録は`docs/development/audit-records.md`の
                # 「agent-toolkit/agent_toolkit/_agents_server/codex.py：孫sessionの待機表明と自動再開：2026年10月1日」にある。
                # MCP層の常駐監視（`_monitor_auto_resume`）が孫の終了を観測し、同じsessionを一度だけ再開する。
                # 期限到来・追跡先の喪失・再開失敗の確定と未観測識別子の記録も、同じ監視が既存の診断で行う。
                resume_waits.begin_auto_resume_wait(
                    session, {"status": session.status, "agent_message": session.agent_message, "error": session.error}
                )
                session.status = "running"
            elif self._hold_usage_limit_failure(session, limit, auto_reset=auto_reset) or self._hold_provider_failure(session):
                pass
            elif not resume_waits.is_overload_failure(session):
                resume_waits.clear_overload_resume(session)
            elif (session.availability_checked or session.turn_seq > 1) and resume_waits.begin_overload_resume_wait(
                session, {"status": session.status, "agent_message": session.agent_message, "error": session.error}
            ):
                # 起動の可用性確認を過ぎた後の過負荷は時間の経過で解け得るため、結果を保留して待機後に同じsessionで続ける。
                # 継続の送信はMCP層の常駐監視（`_monitor_auto_resume`）が行う。確認を終える前の過負荷は起動時の候補切替が扱う。
                session.status = "running"
            session.compaction_started_at_ms.clear()
        elif method == "hook/completed":
            if (stop_text := _precompact_stop_text(params.get("run"))) is not None and (
                evidence := _compaction_evidence(session)
            ) is not None:
                evidence["precompact_stop"] = stop_text
        elif method == "turn/plan/updated":
            plan = params.get("plan")
            if isinstance(plan, list):
                session.plan = [item for item in plan if isinstance(item, dict)]
        elif method == "turn/diff/updated":
            diff = params.get("diff")
            if isinstance(diff, str) and diff:
                session.diff_changed = True
        elif method == "item/started":
            item = params.get("item")
            self._track_subagent_thread(session, item)
            session.record_current_item_start(item if isinstance(item, dict) else None)
            if isinstance(item, dict):
                if item.get("type") not in _NON_MODEL_OUTPUT_ITEM_TYPES:
                    session.observe_model_output()
                if item.get("type") == "fileChange":
                    session.diff_changed = True
                await compaction_metrics.observe_compaction_item(session, method, params)
        elif method == "item/completed":
            item = params.get("item")
            if isinstance(item, dict):
                session.record_current_item_start(None)
                if not (session.interrupt_requested and session.result_available and item.get("type") == "agentMessage"):
                    await self._consume_item(session, item)
                if item.get("type") == "contextCompaction":
                    session.context_deliveries.forget()
                    if (evidence := _compaction_evidence(session)) is not None:
                        evidence["compacted"] = ""
                await compaction_metrics.observe_compaction_item(session, method, params)
        elif method == "item/agentMessage/delta":
            delta = params.get("delta")
            if isinstance(delta, str):
                item_id = params.get("itemId")
                if not isinstance(item_id, str) or not item_id:
                    current = session.current_item
                    item_id = current.get("id") if isinstance(current, dict) else None
                item_id = item_id if isinstance(item_id, str) and item_id else "__current__"
                session.progress_items[item_id] = append_bounded(session.progress_items.get(item_id, ""), delta)
                session.commentary = session.progress_items[item_id]
                session.set_progress(session.commentary)
        elif method in {"item/fileChange/outputDelta", "item/fileChange/patchUpdated"}:
            session.diff_changed = True
        session.touch()
        if method == "turn/completed":
            self.schedule_archive(session)
        await self._notify_waiters()
        return affected

    async def _handle_quota_notification(self: CodexManager, method: str, params: dict[str, Any], client: Any) -> None:
        if client is None or not hasattr(client, "request_quota"):
            if method == codex_quota.QUOTA_NOTIFICATION:
                _LOG.warning("Codexの利用枠の観測を省略する: 通知の接続を確認できない")
            return
        position = client.quota_notification_position
        binding = client.quota_binding
        if binding is not None and (position is None or binding.completed.generation < position.generation):
            client.quota_binding = binding = None
        if binding is not None:
            if (
                method == codex_quota.QUOTA_NOTIFICATION
                and position is not None
                and binding.accepts(position)
                and position.generation == client.quota_generation
            ):
                await codex_providers.accept_quota_notification(client, binding, codex_quota.Notification(position, params))
            return
        if method == codex_quota.QUOTA_NOTIFICATION and position is not None:
            client.quota_pending.append(codex_quota.Notification(position, params))
        if client.quota_retry_task is not None and not client.quota_retry_task.done():
            return

        def still_subscription() -> bool:
            return (
                any(
                    session.codex_model_provider in (None, session.codex_subscription_provider or "openai")
                    for session in self._client_sessions(client)
                )
                and not client.closed
            )

        if not still_subscription():
            return

        async def recover() -> None:
            while client.quota_binding is None and still_subscription():
                await asyncio.sleep(QUOTA_RETRY_INTERVAL)
                if client.quota_binding is not None or not still_subscription():
                    return
                try:
                    await codex_providers.recover_quota(client, timeout=QUOTA_RPC_TIMEOUT)
                except (RuntimeError, OSError, ValueError, TimeoutError) as error:
                    _LOG.debug("Codexの利用枠の確認を次の照会へ回す: %s", error)

        task = client.quota_retry_task = asyncio.create_task(recover())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _handle_server_request(self: CodexManager, message: dict[str, Any], client: Any) -> None:
        """リクエストを受信した接続（`client`）へ応答し、その接続が所有するsessionだけへ失敗を反映する。"""
        method = message.get("method")
        params = message.get("params")
        request_id = message.get("id")
        if not isinstance(method, str):
            return
        if not isinstance(request_id, (int, str)) or isinstance(request_id, bool):
            await self._fail_for_request(params, method, client)
            return
        if method == "mcpServer/elicitation/request":
            response: dict[str, Any] = {"action": "cancel", "content": None, "_meta": None}
            await client.send({"id": request_id, "result": response})
            session = self._find_session(params)
            if session is not None:
                session.protocol_warnings.append("mcpServer/elicitation/request was cancelled")
                session.touch()
                await self._notify_waiters()
            return
        await self._fail_for_request(params, method, client)
        await client.send(
            {
                "id": request_id,
                "error": {
                    "code": -32601,
                    "message": f"Unsupported non-interactive server request: {method}",
                },
            }
        )

    async def _fail_for_request(self: CodexManager, params: Any, method: str, client: Any) -> None:
        session = self._find_session(params)
        if session is not None:
            sessions = [session] if not session.terminal else []
        else:
            sessions = [item for item in self._client_sessions(client) if not item.terminal]
        interrupt_targets: list[tuple[str, str]] = []
        for active in sessions:
            has_active_turn = bool(active.turn_id)
            active.status = "failed"
            active.error = {"message": f"Codex requested interactive server input: {method}"}
            active.protocol_warnings.append(f"unsupported server request: {method}")
            if has_active_turn:
                active.record_turn_started()
                active.record_failure_pending_completion()
            else:
                active.record_turn_completed()
            if has_active_turn and not active.interrupt_requested:
                interrupt_targets.append((active.session_id, active.turn_id))
            active.interrupt_requested = has_active_turn
            active.touch()
        await self._notify_waiters()

        for session_id, turn_id in interrupt_targets:
            self._schedule(self._interrupt(session_id, turn_id, client))

    async def _interrupt(self: CodexManager, session_id: str, turn_id: str, client: Any) -> None:
        if getattr(client, "closed", False):
            return
        try:
            await client.request("turn/interrupt", {"threadId": session_id, "turnId": turn_id})
        except JsonRpcResponseError as exc:
            await self._handle_interrupt_response_error(session_id, turn_id, exc)
        except Exception as exc:  # noqa: BLE001  # クライアント失敗の処理へ渡す
            await self._handle_client_failure(exc, client)

    async def _handle_interrupt_response_error(
        self: CodexManager, session_id: str, turn_id: str, error: JsonRpcResponseError
    ) -> None:
        session = self._find_session({"threadId": session_id})
        if session is None or session.turn_completed or session.turn_id != turn_id:
            return
        session.error = {"message": str(error) or error.__class__.__name__}
        session.protocol_warnings.append(f"turn/interrupt failed: {error}")
        session.touch()
        await self._notify_waiters()

    async def _handle_client_failure(self: CodexManager, error: BaseException, client: Any) -> None:
        """reader異常時に、その接続が所有するsessionのactive turnをfailedへ遷移させて待機者を起こす。"""
        detail = str(error) or error.__class__.__name__
        changed = False
        for session in self._client_sessions(client):
            if session.codex_reply_reconciled:
                self._schedule_reply_completion(session, client)
                continue
            if session.codex_reply_start is not None or (
                not session.turn_id and (session.codex_start_requested or session.turn_start_ambiguous)
            ):
                continue
            if not session.terminal or session.failure_pending_completion:
                if session.awaiting_auto_resume and session.pending_result is not None:
                    resume_waits.finalize_pending_result(session, touch=False)
                session.status = "failed"
                if not session.failure_pending_completion:
                    session.error = {
                        **(session.error if isinstance(session.error, dict) else {}),
                        "message": f"Codex App Server stopped: {detail}",
                    }
                session.api_error = None
                session.interrupt_requested = False
                session.record_turn_completed()
                session.touch()
                changed = True
        if changed or self._resume_close_events:
            await self._notify_waiters()

    def _codex_sessions(self: CodexManager) -> list[SessionState]:
        return [session for session in self.sessions.values() if session.engine == "codex"]

    def _client_sessions(self: CodexManager, client: Any) -> list[SessionState]:
        """共有一覧のCodex sessionのうち、`client`の接続を所有するsessionだけを返す。"""
        return [session for session in self._codex_sessions() if self._clients.get(session.session_id) is client]

    def _find_thread_owner(self: CodexManager, thread_id: Any) -> SessionState | None:
        """直接開始したthreadか、その子孫を所有するCodex sessionを返す。"""
        if not isinstance(thread_id, str):
            return None
        return next(
            (
                session
                for session in self._codex_sessions()
                if thread_id == session.session_id or thread_id in session.codex_subagent_thread_ids
            ),
            None,
        )

    def _find_session(self: CodexManager, params: Any) -> SessionState | None:
        thread_id = _thread_id_from(params)
        sessions = self._codex_sessions()
        if thread_id is not None:
            session = next((item for item in sessions if item.session_id == thread_id), None)
            if session is not None:
                return session
        turn_id = _turn_id_from(params)
        if turn_id is not None:
            return next((item for item in sessions if item.turn_id == turn_id), None)
        return None

    @staticmethod
    def _track_subagent_thread(
        session: SessionState,
        item: Any,
        *,
        source_thread_id: str | None = None,
        source_turn_id: str | None = None,
    ) -> None:
        if not isinstance(item, dict) or item.get("type") != "subAgentActivity":
            return
        thread_id = item.get("agentThreadId")
        if not isinstance(thread_id, str) or not thread_id:
            return
        activity_id = item.get("id")
        kind = item.get("kind")
        if isinstance(activity_id, str):
            activity_key = (
                source_thread_id or session.session_id,
                source_turn_id or session.turn_id,
                activity_id,
                str(kind),
            )
            if activity_key in session.codex_subagent_activity_ids:
                return
            session.codex_subagent_activity_ids.add(activity_key)
        if thread_id == session.session_id:
            if kind == "interacted" and source_thread_id in {None, session.session_id}:
                session.codex_self_message_observed = True
            return
        session.codex_subagent_thread_ids.add(thread_id)
        if kind == "started":
            session.codex_live_subagent_thread_ids.add(thread_id)
            session.codex_terminal_subagent_thread_ids.discard(thread_id)
        elif kind in {"completed", "interrupted"}:
            session.codex_live_subagent_thread_ids.discard(thread_id)
            session.codex_terminal_subagent_thread_ids.add(thread_id)

    @staticmethod
    def _notification_turn_id(params: dict[str, Any]) -> str | None:
        turn_id = _turn_id_from(params)
        if turn_id is not None:
            return turn_id
        turn = params.get("turn")
        if isinstance(turn, dict):
            turn_id = turn.get("id")
            if isinstance(turn_id, str) and turn_id:
                return turn_id
        return None

    @staticmethod
    async def _consume_items(session: SessionState, items: Any) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if isinstance(item, dict):
                (await CodexNotificationsMixin._consume_item(session, item))

    @staticmethod
    async def _consume_item(session: SessionState, item: dict[str, Any]) -> None:
        CodexNotificationsMixin._track_subagent_thread(session, item)
        item_type = item.get("type")
        if item_type == "agentMessage":
            text = item.get("text")
            if isinstance(text, str):
                session.agent_message = text
                item_id = item.get("id")
                if not isinstance(item_id, str) or not item_id:
                    item_id = "__current__"
                session.progress_items[item_id] = text
                session.set_progress(text)
        elif item_type == "plan":
            text = item.get("text")
            if isinstance(text, str):
                session.plan = [{"text": text, "status": "completed"}]
        elif item_type == "fileChange":
            session.diff_changed = True
        elif item_type == "commandExecution":
            command = item.get("command")
            output = item.get("aggregatedOutput")
            # `timeout`などの実行前置語と`bash -c`の展開は、Claudeの待機回収と同じ区間解析で扱う。
            if (
                item.get("exitCode") == 0
                and isinstance(command, str)
                and isinstance(output, str)
                and any(
                    segment.resolved and is_agents_wait_command(segment.tokens)
                    for segment in extract_execution_segments(command)
                )
            ):
                await wait_output_tracking.consume_agents_wait_output_async(session, output)
        elif item_type == "mcpToolCall" and item.get("server") == "agents_server":
            arguments = item.get("arguments")
            result = item.get("result")
            if isinstance(arguments, dict) and isinstance(result, dict):
                consume_agents_server_tool_result(session, str(item.get("tool", "")), arguments, result)

    def schedule_archive(self: CodexManager, session: SessionState) -> None:
        identifier = session.session_id
        if (
            not session.result_available
            or session.live_child_session_ids
            or session.terminal_child_session_ids
            or session.codex_live_subagent_thread_ids
            or (isinstance(session.error, dict) and session.error.get(resume_waits.UNOBSERVED_SESSIONS_KEY))
            or identifier in self._archive_tasks
            or (client := self._owned_client(session)) is None
        ):
            return

        async def archive() -> None:
            # pyfltr: allow-comment 通知処理内で応答を待つとreaderも止まるため、追送側でこのリクエストの終了を待つ。
            try:
                await client.request("thread/archive", {"threadId": identifier})
            except (AppServerError, OSError, TimeoutError) as error:
                detail = redact_diagnostic(str(error)) or type(error).__name__
                _LOG.warning("Codexのthreadをアーカイブできません: session_id=%s %s", identifier, detail)

        task = asyncio.create_task(archive())
        self._archive_tasks[identifier] = task
        self._background_tasks.add(task)

        def forget(completed: asyncio.Task[None]) -> None:
            self._background_tasks.discard(completed)
            self._archive_tasks.pop(identifier, None)

        task.add_done_callback(forget)
