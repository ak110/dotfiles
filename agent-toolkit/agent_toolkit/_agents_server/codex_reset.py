from __future__ import annotations

import asyncio
import logging
import time
import typing
from typing import Any

from agent_toolkit._agents_server import codex_auto_reset, codex_providers, codex_types, resume_waits, turn_state
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import SessionState, local_now
from agent_toolkit._atk import usage_refresh
from agent_toolkit._atk.usage_limit_policy import should_wait
from agent_toolkit._common import codex_reserve, codex_usage_limit, codex_weekly, quota_recovery, usage_observation

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.codex_manager_contract import CodexManager

_LOG = logging.getLogger("agent-toolkit.agents-server.codex")

AUTO_RESET_DEADLINE = 5 * codex_auto_reset.RPC_TIMEOUT

EARLY_RECOVERY_RECHECK_SECONDS = usage_observation.FRESH_SECONDS


def _reread_recovery(raw: dict[str, Any], observed_at: float) -> quota_recovery.Verdict:
    observation = codex_weekly.quota_observation(raw, observed_at)
    return quota_recovery.judge(quota_recovery.Refusal("codex"), observation, quota_recovery.Rules(), now=observed_at)


class CodexResetMixin:
    def _hold_usage_limit_failure(
        self: CodexManager,
        session: SessionState,
        limit: codex_usage_limit.UsageLimitState | None,
        *,
        auto_reset: bool = False,
    ) -> bool:
        if session.status != "failed" or limit is None:
            return False
        error = {
            **(session.error if isinstance(session.error, dict) else {}),
            "codexErrorInfo": "usageLimitExceeded",
            "usageLimit": {"type": limit.limit_type, "resetsAt": limit.resets_at_iso()},
        }
        session.error = error
        wait = should_wait("codex", limit.limit_type)
        auto_reset = auto_reset and codex_auto_reset.resettable(limit)
        if session.interrupt_requested or not (wait or auto_reset):
            return False
        if not wait and resume_waits.holds_turn_result(session):
            # リセットで枠が回復しなければ失敗を公開するため、子が終わるまで試さない。 pyfltr: allow-comment(判断の理由)
            if session.candidate_settled:
                resume_waits.hold_turn_for_children(session)
            return session.candidate_settled
        delay = AUTO_RESET_DEADLINE if auto_reset else limit.delay_seconds(time.time())
        hold = turn_state.UsageLimitWait(
            {"status": session.status, "agent_message": session.agent_message, "error": error},
            asyncio.get_running_loop().time() + delay,
        )
        session.hold_result(hold)
        if not auto_reset:
            session.advance_usage_limit_retry()
        session.api_error = {
            "type": "usage_limit",
            "limit_type": limit.limit_type,
            "resets_at": limit.resets_at_iso(),
            "first_at": session.usage_limit_first_at,
            "last_at": local_now(),
            "count": session.usage_limit_wait_count,
        }
        session.status = "running"
        if auto_reset:
            task = asyncio.create_task(self._auto_reset_after_limit(session, hold, limit, wait=wait))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        return True

    def _hold_refused_turn(
        self: CodexManager, session: SessionState, limit: codex_usage_limit.UsageLimitState | None, *, auto_reset: bool
    ) -> bool:
        """子を待つより先に見る。先に子の結果を渡すと、また断られるターンに結果を渡してしまう。
        pyfltr: allow-comment(判断の理由)
        """
        if self._hold_usage_limit_failure(session, limit, auto_reset=auto_reset):
            return True
        if (
            not resume_waits.is_overload_failure(session)
            or not session.candidate_settled
            or not resume_waits.begin_overload_resume_wait(
                session, {"status": session.status, "agent_message": session.agent_message, "error": session.error}
            )
        ):
            return False
        session.status = "running"
        return True

    async def retry_held_limit(self: CodexManager, session: SessionState) -> bool:
        """待つ子がいなくなった保留を公開する前に呼び、子を待つ間は試さなかったリセットを試す。
        真を返した時は、保留が続くか、ほかの処理が会話を進めている。 pyfltr: allow-comment(判断の理由)
        """
        pending = session.pending_result
        if pending is None or pending["status"] != "failed":
            return False
        limit = await self._read_usage_limit_failure(session, pending["error"])
        auto_reset = limit is not None and await self._auto_reset_configured(session)
        if session.pending_result is not pending:
            return True
        session.status, session.agent_message, session.error = "failed", pending["agent_message"], pending["error"]
        return self._hold_usage_limit_failure(session, limit, auto_reset=auto_reset)

    async def ended_by_connection(self: CodexManager, session: SessionState) -> bool:
        """続きを送ると、保留した途中の応答が消え、同じ失敗だけが残る。 pyfltr: allow-comment(判断の理由)"""
        result = session.pending_result
        if result is None or result["status"] != "failed":
            return False
        error = result["error"]
        limit = await self._read_usage_limit_failure(session, error)
        if limit is not None:
            resets = codex_auto_reset.resettable(limit) and await self._auto_reset_configured(session)
            return not should_wait("codex", limit.limit_type) and not resets
        subscription = session.codex_model_provider in {None, session.codex_subscription_provider}
        return not subscription and codex_providers.connection_rejected(error)

    async def _auto_reset_configured(self: CodexManager, session: SessionState) -> bool:
        if session.codex_model_provider not in {None, session.codex_subscription_provider or "openai"}:
            return False
        try:
            return await run_file_operation(codex_auto_reset.enabled)
        except OSError, ValueError:
            _LOG.exception(
                "codex_auto_resetの設定を解決できないため、自動リセットを使わない: session_id=%s", session.session_id
            )
            return False

    async def _reset_before_reply(self: CodexManager, session: SessionState, client: Any) -> None:
        if not await self._auto_reset_configured(session):
            return
        observed = await run_file_operation(codex_reserve.observed, margin_percent="0")
        if observed is None or observed.used_percent < 100:
            return
        result = await codex_auto_reset.reset_with_client(client)
        if result.diagnostic:
            _LOG.info("Codexの継続前の自動リセット: session_id=%s %s", session.session_id, result.diagnostic)

    async def _auto_reset_after_limit(
        self: CodexManager,
        session: SessionState,
        hold: turn_state.UsageLimitWait,
        limit: codex_usage_limit.UsageLimitState,
        *,
        wait: bool,
    ) -> None:
        client = self._owned_client(session)
        result = (
            await codex_auto_reset.reset_with_client(client)
            if client is not None
            else codex_auto_reset.Result(False, diagnostic="App Serverの接続が無い")
        )
        if result.diagnostic:
            _LOG.info("Codexの自動リセット: session_id=%s %s", session.session_id, result.diagnostic)
        async with session.turn_control_lock:
            if session.hold is not hold or session.interrupt_requested:
                return
            loop = asyncio.get_running_loop()
            if result.recovered:
                session.hold_result(turn_state.UsageLimitWait(hold.result, loop.time()))
            elif wait:
                session.hold_result(turn_state.UsageLimitWait(hold.result, loop.time() + limit.delay_seconds(time.time())))
                session.advance_usage_limit_retry()
                if session.api_error is not None:
                    session.api_error.update(count=session.usage_limit_wait_count)
            else:
                resume_waits.finalize_pending_result(session)
                self.schedule_archive(session)
            session.touch()
        await self._notify_waiters()

    def recheck_usage_limit_wait(self: CodexManager, session: SessionState) -> None:
        hold = session.hold
        if session.engine != "codex" or session.interrupt_requested or not isinstance(hold, turn_state.UsageLimitWait):
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        if hold.resume_at <= now:
            self._usage_rechecks.pop(session.session_id, None)
            return
        checked = self._usage_rechecks.get(session.session_id)
        if checked is not None and now - checked < EARLY_RECOVERY_RECHECK_SECONDS:
            return
        origin = self.session_quota_origin(session)
        self._usage_rechecks[session.session_id] = now
        task = asyncio.create_task(self._release_on_early_recovery(session, hold, origin))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _release_on_early_recovery(
        self: CodexManager,
        session: SessionState,
        hold: turn_state.UsageLimitWait,
        origin: codex_types.CurrentQuotaOrigin | None,
    ) -> None:
        client = self._owned_client(session)
        if client is None or not hasattr(client, "request_quota"):
            return
        generation = client.quota_generation
        try:
            async with asyncio.timeout(codex_auto_reset.RPC_TIMEOUT):
                account = await client.request_quota("account/read", {"refreshToken": False})
                limits = await client.request_quota("account/rateLimits/read", {})
        except (OSError, RuntimeError, ValueError, TimeoutError) as error:
            _LOG.info("Codexの上限待ちの回復を確認できない: session_id=%s %s", session.session_id, type(error).__name__)
            return
        binding = codex_providers.binding_from_reads(account, limits)
        if (
            binding is None
            or generation != client.quota_generation
            or binding.completed.generation != generation
            or binding.weekly_id is None
            or (origin is not None and (binding.account, binding.contract) != (origin["account"], origin["contract"]))
        ):
            return
        try:
            await run_file_operation(
                usage_refresh.record_codex,
                limits.result,
                account=binding.account,
                contract=binding.contract,
                permission_account=usage_refresh.codex_permission_account(account.result),
                observed_at=binding.completed.observed_at,
            )
        except (OSError, ValueError) as error:
            _LOG.warning("Codexの上限待ちで取り直した利用枠を記録できない: %s", error)
        await codex_providers.publish_quota_binding(client, binding)
        if not _reread_recovery(limits.result, binding.completed.observed_at).recovered:
            return
        async with session.turn_control_lock:
            if session.hold is not hold or session.interrupt_requested:
                return
            session.hold_result(turn_state.UsageLimitWait(hold.result, asyncio.get_running_loop().time()))
            session.touch()
        _LOG.info("Codexの利用上限が解除予定より前に回復した: session_id=%s", session.session_id)
        await self._notify_waiters()

    @staticmethod
    async def _read_usage_limit_failure(session: SessionState, error: Any) -> codex_usage_limit.UsageLimitState | None:
        if not isinstance(error, dict) or error.get("codexErrorInfo") != "usageLimitExceeded":
            return None
        limit = await run_file_operation(codex_usage_limit.from_thread, session.session_id)
        return limit or codex_usage_limit.UsageLimitState(None)
