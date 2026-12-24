"""Codexの利用上限での待機と、`codex_auto_reset`がONのアカウントの自動リセット。  pyfltr: allow-comment"""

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
from agent_toolkit._common import codex_reserve, codex_usage_limit, usage_observation

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.codex_manager_contract import CodexManager

_LOG = logging.getLogger("agent-toolkit.agents-server.codex")

AUTO_RESET_DEADLINE = 5 * codex_auto_reset.RPC_TIMEOUT
"""自動リセットの確認中に結果を保留する上限（秒）。4回のRPCの上限に余裕を加えた値。  pyfltr: allow-comment"""

EARLY_RECOVERY_RECHECK_SECONDS = usage_observation.FRESH_SECONDS
"""解除予定より前の回復を確かめる照会の間隔（秒）。観測の鮮度の上限と同じにする。  pyfltr: allow-comment"""


def _recovered_without_reset(raw: dict[str, Any], weekly_id: str, observed_at: float) -> bool:
    """週と5時間の両方の窓が上限未満で、通常の利用を拒まれていないことを確かめる。  pyfltr: allow-comment

    解除予定より前の回復では窓の解除時刻が新しい値へ変わるため、以前の解除時刻とは比べない。
    """
    by_id = raw.get("rateLimitsByLimitId")
    bucket = by_id.get("codex") if isinstance(by_id, dict) else raw.get("rateLimits")
    return (
        isinstance(bucket, dict)
        and raw.get("ordinaryUsageAllowed") is not False
        and raw.get("spendControlReached") is not True
        and bucket.get("spendControlReached") is not True
        and codex_providers.recovered_subscription_windows(bucket, weekly_id, observed_at)
    )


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
            "last_at": local_now(),
            "count": session.usage_limit_wait_count,
        }
        session.status = "running"
        if auto_reset:
            task = asyncio.create_task(self._auto_reset_after_limit(session, hold, limit, wait=wait))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
        return True

    async def ended_by_connection(self: CodexManager, session: SessionState) -> bool:
        """子を待つ間保留した結果が、同じ接続先で続けても直らない接続の失敗かを返す。  pyfltr: allow-comment

        続きを送ると、保留した途中の応答が消え、同じ失敗だけが残る。
        """
        result = session.pending_result
        if result is None or result["status"] != "failed":
            return False
        error = result["error"]
        limit = await self._read_usage_limit_failure(session, error)
        if limit is not None:
            return not should_wait("codex", limit.limit_type) and not await self._auto_reset_configured(session)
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

    def recheck_usage_limit_wait(self: CodexManager, session: SessionState) -> None:
        """解除予定を待つturnについて、予定より前の回復を一定間隔の照会で確かめる。  pyfltr: allow-comment

        照会は利用枠の読取だけで、リセット権を使わない。回復を確かめたら待機を今の時刻へ繰り上げ、
        監視が既存の解除後の再開と同じ経路で同じ会話を続ける。
        """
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
        # 照会前の束縛がない接続でも、同じ接続の次のturnが通るかは取り直した窓で決まる。  pyfltr: allow-comment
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
            or (
                origin is not None
                and (binding.account, binding.contract, binding.weekly_id)
                != (origin["account"], origin["contract"], origin["weekly_id"])
            )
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
        if not _recovered_without_reset(limits.result, binding.weekly_id, binding.completed.observed_at):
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
