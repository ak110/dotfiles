"""Codexの利用上限での待機と、`codex_auto_reset`がONのアカウントの自動リセット。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import logging
import time
import typing
from typing import Any

from agent_toolkit._agents_server import codex_auto_reset, resume_waits, turn_state
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import SessionState, utc_now
from agent_toolkit._atk.usage_limit_policy import should_wait
from agent_toolkit._common import codex_reserve, codex_usage_limit

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.codex_manager_contract import CodexManager

_LOG = logging.getLogger("agent-toolkit.agents-server.codex")

AUTO_RESET_DEADLINE = 5 * codex_auto_reset.RPC_TIMEOUT
"""自動リセットの確認中に結果を保留する上限（秒）。4回のRPCの上限に余裕を加えた値。  pyfltr: allow-comment"""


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
        auto_reset = auto_reset and limit.limit_type != "five_hour"
        if session.interrupt_requested or not (wait or auto_reset):
            return False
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
            "last_at": utc_now(),
            "count": session.usage_limit_wait_count,
        }
        session.status = "running"
        if auto_reset:
            task = asyncio.create_task(self._auto_reset_after_limit(session, hold, limit, wait=wait))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        return True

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
        """直近の観測で週次枠が上限なら、新しいturnの前にリセット権を使う。  pyfltr: allow-comment

        回復しなければturnの拒否を通常どおり扱う。

        接続を管理しない新規起動の最初のturnと、既存の会話の次のturnの前に呼ぶ。
        """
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
        """回復したら直ちに継続のturnを送り、回復しなければ通常の利用上限の扱いへ戻す。  pyfltr: allow-comment"""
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

    @staticmethod
    async def _read_usage_limit_failure(session: SessionState, error: Any) -> codex_usage_limit.UsageLimitState | None:
        if not isinstance(error, dict) or error.get("codexErrorInfo") != "usageLimitExceeded":
            return None
        limit = await run_file_operation(codex_usage_limit.from_thread, session.session_id)
        return limit or codex_usage_limit.UsageLimitState(None)
