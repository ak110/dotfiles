"""Codexの利用上限待機と自動reset。"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
import typing
from typing import Any

from agent_toolkit._agents_server import codex_auto_reset, codex_providers, codex_quota, resume_waits, turn_state
from agent_toolkit._agents_server.codex_protocol import AppServerError
from agent_toolkit._agents_server.codex_rpc import JsonRpcProcess
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import SessionState, utc_now
from agent_toolkit._atk import reset_reservations, usage_refresh
from agent_toolkit._atk.usage_limit_policy import should_wait
from agent_toolkit._common import codex_usage_limit, codex_weekly, state_paths, usage_observation, usage_settings

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.codex_manager_contract import CodexManager

_LOG = logging.getLogger("agent-toolkit.agents-server.codex")


AUTO_RESET_CHECK_INTERVAL = 30.0
AUTO_RESET_RPC_TIMEOUT = 30.0


@dataclasses.dataclass
class _Progress:
    method: str = ""
    stage: typing.Literal["", "設定確認", "送出確認待ち", "応答待ち"] = ""


def _confirm_usage_limit_wait(session: SessionState) -> None:
    pending = session.pending_result
    if pending is None or session.usage_limit_resume_at is None or session.usage_limit_wait_count:
        return
    error = pending.get("error")
    window = error.get("usageLimit") if isinstance(error, dict) else None
    resets = window.get("resetsAt") if isinstance(window, dict) else None
    limit = codex_usage_limit.UsageLimitState(int(usage_settings.deadline(resets)) if isinstance(resets, str) else None)
    session.hold_result(
        turn_state.UsageLimitWait(pending, asyncio.get_running_loop().time() + limit.delay_seconds(time.time()))
    )
    session.advance_usage_limit_retry()
    if session.api_error is not None:
        session.api_error.update(first_at=session.usage_limit_first_at, count=session.usage_limit_wait_count)
    session.touch()


async def reset_before_start(
    client: JsonRpcProcess, selection: codex_providers.ProviderSelection
) -> codex_providers.ProviderSelection:
    initial = client.quota_binding
    if initial is None or initial.weekly_id is None or initial.completed.generation != client.quota_generation:
        raise AppServerError("Codex起動前の利用枠に対応するアカウントを確認できません")
    account: codex_quota.Read | None = None
    fresh_limit: dict[str, Any] | None = None
    fresh_observed_at: float | None = None
    generation = initial.completed.generation
    root = await run_file_operation(state_paths.state_dir)

    async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal account, fresh_limit, fresh_observed_at
        if method == "account/rateLimitResetCredit/consume":
            if not await run_file_operation(codex_auto_reset.enabled):
                raise AppServerError("確認中にreset許可が変わった")
            fresh_limit = None
            fresh_observed_at = None
            return await client.request_reset(method, params, generation=generation)
        reading = await client.request_quota(method, params)
        if method == "account/read":
            account = reading
            return reading.result
        binding = codex_providers.binding_from_reads(account, reading)
        if (
            binding is None
            or (binding.account, binding.contract, binding.weekly_id, binding.completed.generation)
            != (initial.account, initial.contract, initial.weekly_id, generation)
            or client.quota_generation != generation
        ):
            raise AppServerError("Codex起動前に照会したアカウント・契約・週次枠が一致しません")
        fresh_limit = reading.result
        fresh_observed_at = binding.completed.observed_at
        return reading.result

    try:
        async with asyncio.timeout(AUTO_RESET_RPC_TIMEOUT):
            result = await codex_auto_reset.check_auto_reset(
                request,
                state_dir=root,
                rpc_timeout=AUTO_RESET_RPC_TIMEOUT,
                configured=await run_file_operation(codex_auto_reset.enabled),
                shared_notes=await run_file_operation(reset_reservations.shared_notes),
                required_resets_at=selection.reset_window,
            )
            diagnostic = result.diagnostic
    except (AppServerError, OSError, ValueError, TimeoutError) as error:
        diagnostic = f"リセット結果を確認できません: {type(error).__name__}"
    if client.quota_generation != generation:
        raise AppServerError("Codex起動前にアカウントが切り替わった")
    if diagnostic:
        _LOG.info("Codex起動前の自動reset: %s", diagnostic)
    if fresh_limit is None or fresh_observed_at is None or selection.reset_window is None:
        return dataclasses.replace(selection, auto_reset_permitted=False)
    by_id = fresh_limit.get("rateLimitsByLimitId")
    bucket = by_id.get("codex") if isinstance(by_id, dict) else fresh_limit.get("rateLimits")
    if not isinstance(bucket, dict):
        return dataclasses.replace(selection, auto_reset_permitted=False)
    weekly = codex_weekly.select_weekly(fresh_limit).window
    if weekly is None or not codex_providers.same_or_next_window(selection.reset_window, weekly.resetsAt, fresh_observed_at):
        return dataclasses.replace(selection, auto_reset_permitted=False)
    limit = codex_usage_limit.from_rate_limits(bucket)
    return dataclasses.replace(
        selection,
        ordinary_usage_allowed=(
            fresh_limit.get("ordinaryUsageAllowed") is not False
            and fresh_limit.get("spendControlReached") is not True
            and bucket.get("spendControlReached") is not True
            and codex_providers.recovered_subscription_windows(bucket, initial.weekly_id, fresh_observed_at)
        ),
        usage_limit_type=limit.limit_type if limit.resets_at is not None else selection.usage_limit_type,
        usage_limit_resets_at=limit.resets_at if limit.resets_at is not None else selection.usage_limit_resets_at,
        auto_reset_permitted=False,
    )


class CodexResetMixin:
    """Codexの利用上限待機と自動reset。

    AppServerManagerへ合成して使うため、各メソッドでは合成後の共有状態と他の責務を参照する。
    """

    def _hold_usage_limit_failure(
        self: CodexManager, session: SessionState, limit: codex_usage_limit.UsageLimitState | None, *, auto_reset: bool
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
        if session.interrupt_requested or not (auto_reset or wait):
            return False
        delay = limit.delay_seconds(time.time()) if wait else AUTO_RESET_RPC_TIMEOUT
        session.hold_result(
            turn_state.UsageLimitWait(
                {"status": session.status, "agent_message": session.agent_message, "error": error},
                asyncio.get_running_loop().time() + delay,
            )
        )
        # pyfltr: allow-comment -- アカウントと回数の確認中は、解除待機に数えない。
        if wait:
            session.advance_usage_limit_retry()
        else:
            session.reset_usage_limit_retry()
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
            self._start_auto_reset_check(session)
        return True

    async def _auto_reset_configured(self: CodexManager, session: SessionState) -> bool:
        if not self._auto_reset_eligible(session):
            return False
        try:
            return await run_file_operation(codex_auto_reset.enabled)
        except OSError, ValueError:
            _LOG.exception(
                "Codex自動reset設定を解決できません: session_id=%s。atk config get codex_auto_resetを確認してください",
                session.session_id,
            )
            return False

    def _auto_reset_eligible(self: CodexManager, session: SessionState) -> bool:
        return (
            self.sessions.get(session.session_id) is session
            and not session.interrupt_requested
            and not session.result_available
            and self._owned_client(session) is not None
            and (session.codex_model_provider or session.codex_state_provider)
            in {None, session.codex_subscription_provider or "openai"}
        )

    def _start_auto_reset_monitor(self: CodexManager, session: SessionState, client: JsonRpcProcess) -> None:
        task = self._auto_reset_monitors.get(session.session_id)
        if task is None or task.done():
            task = asyncio.create_task(self._monitor_auto_reset(session, client))
            self._auto_reset_monitors[session.session_id] = task
            task.add_done_callback(self._auto_reset_check_done)

    async def _monitor_auto_reset(self: CodexManager, session: SessionState, client: JsonRpcProcess) -> None:
        while self.sessions.get(session.session_id) is session and self._owned_client(session) is client:
            await asyncio.sleep(AUTO_RESET_CHECK_INTERVAL)
            if session.result_available or session.interrupt_requested:
                return
            try:
                configured = await run_file_operation(codex_auto_reset.enabled)
            except ValueError:
                _LOG.exception(
                    "Codex自動reset設定を解決できません: session_id=%s。atk config get codex_auto_resetを確認してください",
                    session.session_id,
                )
                continue
            if configured and not session.turn_control_lock.locked() and self._auto_reset_eligible(session):
                self._start_auto_reset_check(session)

    def _start_auto_reset_check(self: CodexManager, session: SessionState) -> None:
        task = self._auto_reset_checks.get(session.session_id)
        if task is not None and not task.done():
            return
        client = self._owned_client(session)
        if client is None:
            return

        session.codex_auto_reset_pending = True
        task = asyncio.create_task(self._check_auto_reset(session, client, session.turn_seq))
        self._auto_reset_checks[session.session_id] = task
        task.add_done_callback(self._auto_reset_check_done)

    async def _check_auto_reset(self: CodexManager, session: SessionState, client: JsonRpcProcess, turn_seq: int) -> None:
        result = None
        progress = _Progress()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + AUTO_RESET_RPC_TIMEOUT
        if session.usage_limit_resume_at is not None and session.usage_limit_wait_count == 0:
            deadline = min(deadline, session.usage_limit_resume_at)
        permission_check = asyncio.timeout_at(deadline)
        track = getattr(client, "request_quota", None)
        initial = getattr(client, "quota_binding", None) if track is not None else None
        initial_generation = client.quota_generation if track is not None else None
        account_read: codex_quota.Read | None = None
        limits_read: codex_quota.Read | None = None
        confirmed_generation: int | None = None
        prediction: tuple[float, float | None, float | None] | None = None

        def ensure_current_turn() -> None:
            if (
                session.turn_seq != turn_seq
                or self._owned_client(session) is not client
                or not self._auto_reset_eligible(session)
            ):
                raise asyncio.CancelledError

        def permission_confirmed() -> None:
            if loop.time() >= deadline:
                raise TimeoutError("reset許可を確かめる期限に達した")
            ensure_current_turn()
            permission_check.reschedule(None)
            _confirm_usage_limit_wait(session)

        def sent() -> None:
            progress.stage = "応答待ち"

        async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal account_read, limits_read, confirmed_generation
            progress.method, progress.stage = method, "設定確認"
            if method == "account/rateLimitResetCredit/consume" and not await run_file_operation(codex_auto_reset.enabled):
                raise AppServerError("確認中にreset許可が変わった")
            ensure_current_turn()
            progress.stage = "送出確認待ち"
            if track is not None and method in codex_quota.QUOTA_READS:
                reading = await track(method, params, on_sent=sent)
                if method == "account/read":
                    account_read = reading
                elif confirmed_generation is None:
                    limits_read = reading
                    completed = codex_quota.completed_pair(account_read, limits_read)
                    if (
                        completed is None
                        or completed.generation != initial_generation
                        or completed.generation != client.quota_generation
                        or account_read is None
                        or not codex_providers.usage_matches_account(account_read.result, reading.result)
                    ):
                        raise AppServerError("正式な照会中にCodexアカウントの同一世代を確認できない")
                    confirmed_generation = completed.generation
                return reading.result
            if track is not None and method == "account/rateLimitResetCredit/consume":
                if confirmed_generation is None or client.quota_generation != confirmed_generation:
                    raise AppServerError("送出前にCodexアカウントの同一世代を確認できない")
                return await client.request_reset(method, params, generation=confirmed_generation, on_sent=sent)
            return await client.request(method, params, on_sent=sent)

        def pace_for_read(selected: codex_weekly.Weekly) -> float | None:
            if prediction is None or initial is None or selected.window is None:
                return None
            official = codex_providers.binding_from_reads(account_read, limits_read)
            rate, ratio, resets_at = prediction
            if (
                official is None
                or (official.account, official.contract, official.weekly_id)
                != (initial.account, initial.contract, initial.weekly_id)
                or selected.window.resetsAt != resets_at
            ):
                return None
            return rate * ratio if ratio is not None else rate

        try:
            try:
                async with permission_check:
                    root = await run_file_operation(state_paths.state_dir)
                    configured = await run_file_operation(codex_auto_reset.enabled)
                    if configured:
                        if initial is not None and initial.weekly_id and initial.completed.generation == initial_generation:
                            prediction = await run_file_operation(
                                usage_observation.weekly_prediction,
                                account=initial.account,
                                contract=initial.contract,
                                window_id=initial.weekly_id,
                                setting=usage_refresh.session_signature(session),
                                since=initial.activity_since,
                            )
                        result = await codex_auto_reset.check_auto_reset(
                            request,
                            state_dir=root,
                            rpc_timeout=AUTO_RESET_RPC_TIMEOUT,
                            configured=configured,
                            active=not session.interrupt_requested,
                            pace_for_read=pace_for_read,
                            on_permission_confirmed=permission_confirmed,
                            shared_notes=await run_file_operation(reset_reservations.shared_notes),
                        )
                        if result.diagnostic:
                            _LOG.info("Codex自動reset: session_id=%s diagnostic=%s", session.session_id, result.diagnostic)
            except TimeoutError:
                overall = permission_check.expired() or (permission_check.when() is not None and loop.time() >= deadline)
                _LOG.exception(
                    "Codex自動resetの照会が時間内に終わりません: session_id=%s method=%s stage=%s connection=%s deadline=%s。"
                    "backlogが上限なら受信処理が停滞している。送出確認待ちでは送出の有無が分からず、"
                    "別世代では元の通知列を確認できない。"
                    "停止した会話は利用枠回復後にsend_messageで継続してください",
                    session.session_id,
                    progress.method,
                    progress.stage,
                    client.diagnostic(),
                    "許可確認全体" if overall else "RPC",
                )
            except AppServerError, OSError, ValueError:
                _LOG.exception(
                    "Codex自動resetを確認できません: session_id=%s。"
                    "この例外ログの接続・応答・保存状態を確認し、"
                    "停止した会話は利用枠回復後にsend_messageで継続してください",
                    session.session_id,
                )
            async with session.turn_control_lock:
                if (
                    session.turn_seq == turn_seq
                    and self._owned_client(session) is client
                    and self._auto_reset_eligible(session)
                ):
                    self._apply_auto_reset_result(session, result)
                    self.schedule_archive(session)
        finally:
            session.codex_auto_reset_pending = False
            await self._notify_waiters()

    async def _cancel_auto_reset_check(self: CodexManager, session_id: str) -> None:
        task = self._auto_reset_checks.get(session_id)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self._auto_reset_checks.get(session_id) is task:
                del self._auto_reset_checks[session_id]
        session = self.sessions.get(session_id)
        if session is not None:
            session.codex_auto_reset_pending = False

    async def _stop_auto_reset(self: CodexManager, session_id: str) -> None:
        monitor = self._auto_reset_monitors.pop(session_id, None)
        if monitor is not None:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        await self._cancel_auto_reset_check(session_id)

    @staticmethod
    async def _read_usage_limit_failure(session: SessionState, error: Any) -> codex_usage_limit.UsageLimitState | None:
        if not isinstance(error, dict) or error.get("codexErrorInfo") != "usageLimitExceeded":
            return None
        limit = await run_file_operation(codex_usage_limit.from_thread, session.session_id)
        return limit or codex_usage_limit.UsageLimitState(None)

    @staticmethod
    def _auto_reset_check_done(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOG.error(
                "Codex自動resetの監視・確認taskが失敗しました。"
                "この例外ログとatk config get codex_auto_resetを確認し、"
                "停止した会話は利用枠回復後にsend_messageで継続してください",
                exc_info=error,
            )

    @staticmethod
    def _apply_auto_reset_result(session: SessionState, result: codex_auto_reset.AutoResetResult | None) -> None:
        pending = session.pending_result
        if not session.awaiting_auto_resume or pending is None or session.usage_limit_resume_at is None:
            return
        raw = result.rate_limits if result is not None else None
        by_id = raw.get("rateLimitsByLimitId") if raw is not None else None
        bucket = by_id.get("codex") if isinstance(by_id, dict) else raw.get("rateLimits") if raw is not None else None
        windows = [bucket.get(name) for name in ("primary", "secondary")] if isinstance(bucket, dict) else []
        windows = [window for window in windows if isinstance(window, dict)]
        # 自動resetは消費判断に使う週次windowだけを検証するため、他のwindowの使用率は未検証の生値である。
        # 使用率を確認できないwindowが1つでもあれば、空きを確認できたとせず既存の上限待機へ進む。
        used = [codex_usage_limit.used_percent(window) for window in windows]
        reset_confirmed = result is not None and result.reset_confirmed
        if reset_confirmed:
            _confirm_usage_limit_wait(session)
        if reset_confirmed and used and all(value is not None and value < 100 for value in used):
            session.hold_result(turn_state.UsageLimitWait(pending, asyncio.get_running_loop().time()))
            session.touch()
            return
        if reset_confirmed and raw is None:
            session.touch()
            return
        limit = codex_usage_limit.from_rate_limits(bucket)
        error = pending.get("error")
        previous_limit = error.get("usageLimit") if isinstance(error, dict) else None
        kind = previous_limit.get("type") if isinstance(previous_limit, dict) else None
        observed_after_reset = reset_confirmed and limit.limit_type is not None
        if observed_after_reset:
            kind = limit.limit_type
        if should_wait("codex", kind):
            _confirm_usage_limit_wait(session)
            if observed_after_reset and isinstance(error, dict):
                resets_at = limit.resets_at_iso()
                session.error = {**error, "usageLimit": {"type": kind, "resetsAt": resets_at}}
                pending = {**pending, "error": session.error}
                if session.api_error is not None:
                    session.api_error.update(limit_type=kind, resets_at=resets_at)
            if observed_after_reset or (limit.limit_type == kind and limit.resets_at is not None):
                session.hold_result(
                    turn_state.UsageLimitWait(pending, asyncio.get_running_loop().time() + limit.delay_seconds(time.time()))
                )
            session.touch()
            return
        resume_waits.finalize_pending_result(session)
