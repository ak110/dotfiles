"""Codexターンの開始。"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import functools
import logging
import typing
from typing import Any

from agent_toolkit._agents_server import codex_providers, codex_resume_state, codex_rpc, codex_types, configured_model
from agent_toolkit._agents_server.codex_instructions import _current_service_tier, _send_with_service_tier
from agent_toolkit._agents_server.codex_protocol import (
    JsonRpcResponseError,
    RequestNotSentError,
    StartCandidateUnavailable,
    TurnStartNotSentError,
    TurnStartResponseError,
    _client_pid,
    redact_diagnostic,
)
from agent_toolkit._agents_server.codex_rpc import JsonRpcProcess
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.session_state import PaygBinding
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._atk import codex_connection, config_resolution
from agent_toolkit._common import connection_limit
from agent_toolkit._common.rejection import Check

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.codex_manager_contract import CodexManager

_LOG = logging.getLogger("agent-toolkit.agents-server.codex")


CONNECTION_REJECTED_MESSAGE = "Codex connection rejected the request"
SILENT_START_LIMIT = codex_rpc.RESPONSE_TIMEOUT


class CodexTurnsMixin:
    """Codexターンの開始。

    AppServerManagerへ合成して使うため、各メソッドでは合成後の共有状態と他の責務を参照する。
    """

    async def _mark_failed(
        self: CodexManager,
        session: SessionState,
        error: BaseException,
        *,
        followup: bool = False,
    ) -> None:
        """ターン開始の失敗を終了状態へ反映し、待機者を起こす。"""
        public_error: dict[str, Any] = {"message": str(error) or error.__class__.__name__}
        if followup:
            public_error["exceptionType"] = type(error).__name__
            if isinstance(error, RequestNotSentError):
                public_error["requestNotSent"] = True
        writer_conflict = isinstance(error, codex_resume_state.ThreadWriterConflictError)
        if writer_conflict:
            public_error["codexErrorInfo"] = codex_resume_state.WRITER_CONFLICT
        failure = public_error.copy()
        if isinstance(error, JsonRpcResponseError) and isinstance(error.data, dict):
            failure.update(error.data)
        changed = (
            await configured_model.changed_model_error(session, failure)
            if failure.get("codexErrorInfo") == "usageLimitExceeded"
            else None
        )

        session.interrupt_requested = False
        limit = (
            None
            if changed is not None or isinstance(error, StartCandidateUnavailable) or writer_conflict
            else await self._read_usage_limit_failure(session, failure)
        )
        auto_reset = limit is not None and await self._auto_reset_configured(session)
        session.turn_id = ""
        session.status = "failed"
        session.plan = []
        session.record_current_item_start(None)
        session.commentary = ""
        session.diff_changed = False
        session.error = changed or public_error
        if (
            session.codex_model_provider
            and session.codex_model_provider != session.codex_subscription_provider
            and not isinstance(error, StartCandidateUnavailable)
            and not writer_conflict
            and changed is None
        ):
            logged = (
                error.diagnostic()[1]
                if isinstance(error, JsonRpcResponseError)
                else redact_diagnostic(f"{type(error).__name__}: {error}")
            )
            _LOG.info(
                "Codex turn開始の拒否を汎用文言へ置き換えました: session_id=%s provider=%s %s",
                session.session_id,
                session.codex_model_provider,
                logged,
            )
            session.error = {
                **{key: public_error[key] for key in ("exceptionType", "requestNotSent") if key in public_error},
                "message": (
                    f"{CONNECTION_REJECTED_MESSAGE}。接続先と元のエラーはagents-server.logのsession_id={session.session_id}の行にある"
                ),
            }
        session.agent_message = ""
        session.protocol_warnings = []
        session.record_turn_rejected()
        session.record_turn_completed()
        if (
            not isinstance(error, StartCandidateUnavailable)
            and not writer_conflict
            and changed is None
            and not self._hold_usage_limit_failure(session, limit, auto_reset=auto_reset)
        ):
            self._record_credit_shortage(session, failure)
        session.touch()
        await self._notify_waiters()

    async def _mark_turn_start_ambiguous(
        self: CodexManager, session: SessionState, error: BaseException, client: Any, *, notified_sent: bool | None = None
    ) -> None:
        sent = session.turn_start_sent if notified_sent is None else notified_sent
        _LOG.warning(
            "Codex turn/startの開始不確定: session_id=%s exception_type=%s connection=%s sent_notice=%s reason=%s",
            session.session_id,
            redact_diagnostic(type(error).__name__),
            redact_diagnostic(str(_client_pid(client))),
            sent,
            "send_observed" if sent else "no_pre_write_proof",
        )
        if session.terminal:
            return
        session.status = "running"
        session.error = {"message": "Codexのturn/startの開始を確認できません。agents-server.logを確認してください"}
        session.record_turn_ambiguous()
        session.interrupt_requested = False
        session.record_turn_running()
        session.touch()
        await self._notify_waiters()
        if session.codex_reply_start is None:
            await self._fail_stopped_start(session, client)

    async def _fail_stopped_start(
        self: CodexManager, session: SessionState, client: Any, late_reply: codex_types.LateReply | None = None
    ) -> None:
        """応答を失ったturnを、動かしていたApp Serverが終わっているか答えないままなら失敗で終える。  pyfltr: allow-comment

        どちらも終了の通知が届かないため、実行中のまま残すと担当も待つ側も止まり続ける。
        """
        session.codex_reply_start = None
        if not session.turn_start_ambiguous:
            return
        failure = getattr(client, "reader_failure", None)
        if failure is not None:
            await self._handle_client_failure(failure, client)
        else:
            self._schedule(self._stop_silent_start(session, client, session.turn_seq, late_reply))

    async def _stop_silent_start(
        self: CodexManager,
        session: SessionState,
        client: Any,
        turn_seq: int,
        late_reply: codex_types.LateReply | None,
    ) -> None:
        """追送は開始を確かめるまで通知を結び付けられないため、止める前にもう一度App Serverへ尋ねる。  pyfltr: allow-comment"""

        def silent() -> bool:
            return (
                self._clients.get(session.session_id) is client
                and session.turn_seq == turn_seq
                and session.turn_start_ambiguous
                and not session.terminal
            )

        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(SILENT_START_LIMIT), self._condition:
                await self._condition.wait_for(lambda: not silent())
        if late_reply is not None and silent():
            reply, lookup = late_reply
            session.codex_reply_start = reply
            try:
                turn = await lookup()
                if turn is not None and silent():
                    await self._record_started_reply(session, client, reply, turn["id"], turn)
            finally:
                session.codex_reply_start = None
            if silent() and (failure := client.reader_failure) is not None:
                await self._handle_client_failure(failure, client)
        if silent():
            client.stop_unresponsive(f"turn/startの後の{SILENT_START_LIMIT:.0f}秒、turnの開始を確かめられない")

    async def _start_turn(
        self: CodexManager,
        session: SessionState,
        prompt: str,
        client: JsonRpcProcess | None = None,
        *,
        auth: dict[str, Any] | None = None,
        quota_workspace: str | None = None,
        auth_observed_at: datetime.datetime | None = None,
    ) -> str:
        if client is None:
            client = await self._acquire_owned_client(session.session_id, session.launch_kind)
        if session.owner_root_session_id is None:
            session.owner_root_session_id = self._root_session_id
        await session.attach_executor_async(_client_pid(client))
        provider = session.codex_model_provider or session.codex_state_provider
        # 課金先の観測の取り直しはCLIを起動しうるため、同期の許可判定より先にループの外で行う。  pyfltr: allow-comment
        allocation = await run_file_operation(config_resolution.allocation_kinds, "codex")
        limit = connection_limit.current()
        if limit is not None:
            kind = codex_connection.recorded_explicit_kind(provider, session.codex_subscription_provider)
            limit.require_match("codex", kind)
            if codex_connection.configured_provider(limit.kind) != provider:
                raise ValueError(Check.AUTHORITY.explain("起動時のCodex接続先と現在の接続設定が一致しません。"))
        subscription: bool | None = await run_file_operation(codex_connection.subscription_provider_for, provider) is not None
        if limit is not None:
            subscription = limit.kind == "subscription"
        elif not codex_providers.has_provider_configuration() and provider in (None, "openai"):
            subscription = provider == "openai" if provider is not None else None
        if (
            limit is None
            and (subscription or provider is None or provider == session.codex_subscription_provider)
            and "subscription" not in allocation
        ):
            raise ValueError(Check.AUTHORITY.explain(config_resolution.ALLOCATION_DENIAL))
        turn_params: codex_types.TurnParams = {
            "threadId": session.session_id,
            "input": [{"type": "text", "text": prompt}],
            "cwd": session.cwd,
            "approvalPolicy": "never",
            "sandboxPolicy": {"type": "dangerFullAccess"},
        }
        decision = await _current_service_tier(
            client.request,
            session.cwd,
            subscription=subscription,
            provider=provider,
            auth=auth,
            quota_workspace=quota_workspace,
            auth_observed_at=auth_observed_at,
            stage=session.model_type,
            model=session.model,
            effort=session.effort,
        )
        if session.model is not None:
            turn_params["model"] = session.model
        if session.effort is not None:
            turn_params["effort"] = session.effort
        reply = session.codex_reply_start
        if reply is not None:
            turn_params["clientUserMessageId"] = reply.correlation
        params: dict[str, Any] = dict(turn_params)

        payg = (
            PaygBinding(
                await run_file_operation(
                    functools.partial(
                        config_resolution.open_payg_turn,
                        "codex",
                        launch=session.session_id,
                        turn=reply.correlation if reply is not None else f"turn-{session.turn_seq}",
                        model=session.model,
                        role=codex_connection.role_of(session.model_type),
                        session_id=session.session_id,
                    )
                )
            )
            if await run_file_operation(
                functools.partial(
                    codex_connection.provider_kind, provider, subscription_provider=session.codex_subscription_provider
                )
            )
            == "payg"
            else None
        )
        delivered = False

        def sent() -> None:
            nonlocal delivered
            delivered = True
            # `turn/completed`は`turn/start`の応答より先に処理されうるため、応答を待たない。  pyfltr: allow-comment
            if payg is not None and reply is None:
                payg.bind(session)
            fast_mode = params.get("serviceTier") == "priority"
            if reply is None:
                self._mark_turn_start_sent(session, fast_mode=fast_mode)
            else:
                reply.notified_sent = True
                session.fast_mode = fast_mode

        session.codex_start_requested = True
        try:
            response = await _send_with_service_tier(
                client,
                "turn/start",
                params,
                decision,
                provider=provider,
                on_sent=sent,
            )
        except BaseException as error:
            if payg is not None:
                if not delivered or not self._turn_start_response_is_ambiguous(session, error):
                    payg.unbind()
                    payg.release_unbound()
                elif reply is not None:
                    payg.bind(session)
            raise
        # 応答待ちの間に監視が旧結果を確定しうる追送では、`begin_reply`の直前のここで結び付ける。  pyfltr: allow-comment
        if payg is not None and reply is not None:
            payg.bind(session)
        turn = response.get("turn")
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if not isinstance(turn_id, str) or not turn_id:
            raise TurnStartResponseError("turn/start returned no turn.id")
        if reply is None:
            session.record_turn_started(turn_id)
            session.touch()
            await self._notify_waiters()
        return turn_id

    async def _notify_waiters(self: CodexManager) -> None:
        async with self._condition:
            self._condition.notify_all()

    @staticmethod
    def _turn_start_response_is_ambiguous(session: SessionState, error: BaseException) -> bool:
        if not session.codex_start_requested or isinstance(error, TurnStartNotSentError):
            return False
        return session.codex_reply_start is not None or not isinstance(error, JsonRpcResponseError)

    @staticmethod
    def _mark_turn_start_sent(session: SessionState, *, fast_mode: bool) -> None:
        session.record_turn_sent()
        session.fast_mode = fast_mode
        session.touch()
