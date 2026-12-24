"""Codex接続先の切替と状態互換性。"""

from __future__ import annotations

import asyncio
import datetime
import logging
import typing
import uuid
from typing import Any

from agent_toolkit._agents_server import (
    api_credits,
    codex_providers,
    codex_resume_state,
    codex_types,
    configured_model,
    connection_kind,
    resume_waits,
    shared_roots,
    turn_state,
)
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._agents_server.codex_instructions import (
    _current_service_tier,
    _send_with_service_tier,
    codex_instruction_fields,
)
from agent_toolkit._agents_server.codex_protocol import (
    DEFAULT_WAIT_TIMEOUT,
    AppServerError,
    JsonRpcResponseError,
    RequestNotSentError,
    _client_pid,
    redact_diagnostic,
)
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import SessionState, begin_reply
from agent_toolkit._atk import codex_connection, usage_limit_policy
from agent_toolkit._common import codex_fast_mode, connection_limit, session_record_paths, startup_features

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.codex_manager_contract import CodexManager

_LOG = logging.getLogger("agent-toolkit.agents-server.codex")


class CodexConnectionsMixin:
    """Codex接続先の切替と状態互換性。

    AppServerManagerへ合成して使うため、各メソッドでは合成後の共有状態と他の責務を参照する。
    """

    async def _switch_provider(self: CodexManager, session: SessionState, client: Any) -> Exception | str | None:
        """新しいturnを開始する前に、同じthreadを独立API認証の次候補へcold resumeする。

        新しいCodexは接続先の変更を拒否する。観測は`docs/development/audit-records.md`の
        「agent-toolkit/agent_toolkit/_agents_server/codex_connections.py：接続先の変更の拒否：2026年12月24日」にある。
        pyfltr: allow-comment
        """
        if (
            connection_limit.current() is not None
            or session.turn_start_ambiguous
            or session.turn_start_sent
            and not session.turn_completed
        ):
            return "切替条件を満たさない"
        selection = await codex_providers.select(
            client.request,
            session.cwd,
            primary=session.codex_model_provider,
            role=codex_connection.role_of(session.model_type),
            client=client,
        )
        if session.codex_model_provider:
            session.codex_attempted_provider_ids.add(session.codex_model_provider)
        if session.codex_subscription_provider:
            session.codex_attempted_provider_ids.add(session.codex_subscription_provider)
        original = session.codex_model_provider
        rejection: JsonRpcResponseError | None = None
        for candidate in selection.candidates:
            if candidate in session.codex_attempted_provider_ids:
                continue
            session.codex_attempted_provider_ids.add(candidate)
            if session.interrupt_requested:
                return "切替中に中断を要求された"
            try:
                await self._close_for_provider_switch(session, client)
                if session.interrupt_requested:
                    return "切替中に中断を要求された"
                session.codex_model_provider = candidate
                await self._resume_thread(
                    session,
                    client,
                    self._writer_session_ids.get(session.session_id),
                    auth=selection.auth,
                    quota_workspace=selection.quota_workspace,
                    auth_observed_at=selection.auth_observed_at,
                )
            except JsonRpcResponseError as exc:
                session.codex_model_provider = original
                _LOG.info(
                    "Codex接続先の再開が拒否されました: session_id=%s provider=%s %s",
                    session.session_id,
                    candidate,
                    exc.diagnostic()[1],
                )
                rejection = exc
                continue
            except (AppServerError, TimeoutError, OSError) as exc:
                session.codex_model_provider = original
                _LOG.info("Codex接続先の再開を確定できません: session_id=%s provider=%s", session.session_id, candidate)
                return exc
            except BaseException:
                session.codex_model_provider = original
                raise
            await connection_kind.confirm_codex(session)
            _LOG.info("Codex接続先を確定しました: session_id=%s provider=%s", session.session_id, candidate)
            return None
        return rejection or "未試行の接続先がない"

    async def _close_for_provider_switch(self: CodexManager, session: SessionState, client: Any) -> None:
        async with asyncio.timeout(DEFAULT_WAIT_TIMEOUT):
            await self._close_thread(session.session_id, client, session=session)

    async def _close_thread(self: CodexManager, thread_id: str, client: Any, *, session: SessionState | None = None) -> None:
        closed = asyncio.Event()
        self._resume_close_events[thread_id] = closed
        try:
            if getattr(client, "closed", False) or getattr(client, "reader_failure", None) is not None:
                raise AppServerError("Codex App Server connection lost before thread closure")
            response = await client.request("thread/unsubscribe", {"threadId": thread_id})
            if response.get("status") == "notLoaded":
                return
            if response.get("status") not in {"unsubscribed", "notSubscribed"}:
                raise AppServerError("thread/unsubscribe returned an unexpected status")
            async with self._condition:
                await self._condition.wait_for(
                    lambda: (
                        closed.is_set()
                        or session is not None
                        and session.interrupt_requested
                        or getattr(client, "closed", False)
                        or getattr(client, "reader_failure", None) is not None
                    )
                )
            if not closed.is_set() and not (session is not None and session.interrupt_requested):
                raise AppServerError("thread/unsubscribe did not complete the connection closure")
        finally:
            self._resume_close_events.pop(thread_id, None)

    async def _resume_thread_reconnecting(
        self: CodexManager, session: SessionState, client: Any, handoff_prompt: str = ""
    ) -> tuple[Any, str | None]:
        """保持した接続で会話を再開し、書き込む前の検査で失敗した時だけ新しい接続で1回やり直す。

        書き込む前の失敗は相手が再開の要求を受け取っていないことを示すため、同じ会話を重ねずにやり直せる。
        書込所有の衝突、互換性の不一致、送出後の失敗はやり直さず、そのまま送出する。  pyfltr: allow-comment
        """
        writer_session_id = self._writer_session_ids.get(session.session_id)
        try:
            return client, await self._resume_thread(session, client, writer_session_id)
        except RequestNotSentError as error:
            _LOG.warning(
                "保持したCodex接続が送出前に失敗したため、新しい接続で再開をやり直します: session=%s error=%s",
                session.session_id,
                error,
            )
        await self._release_owned_client(session.session_id)
        client = await self._acquire_owned_client(session.session_id, session.launch_kind, handoff_prompt)
        await session.attach_executor_async(_client_pid(client))
        return client, await self._resume_thread(session, client, writer_session_id)

    async def _resume_thread(
        self: CodexManager,
        session: SessionState,
        client: Any,
        writer_session_id: str | None = None,
        *,
        auth: dict[str, Any] | None = None,
        quota_workspace: str | None = None,
        auth_observed_at: datetime.datetime | None = None,
    ) -> str | None:
        """保存済みCodex threadを現在の実行条件で再開する。"""
        if archive := self._archive_tasks.get(session.session_id):
            await asyncio.shield(archive)
        selection = await self._apply_connection_order(session, client)
        try:
            target = await self._compatible_resume_provider(session, client)
        except RequestNotSentError:
            raise
        except (AppServerError, TimeoutError, OSError) as error:
            raise codex_resume_state.IncompatibleResumeError(
                "Codexの再開条件を取得できず、再開先との状態互換性を確認できない"
            ) from error
        subscription: bool | None = await run_file_operation(codex_connection.subscription_provider_for, target) is not None
        if connection_limit.current() is not None and selection is not None:
            subscription = selection.subscription
        elif not codex_providers.has_provider_configuration() and target == "openai":
            subscription = True
        resume_params: codex_types.ResumeParams = {
            "threadId": session.session_id,
            "cwd": session.cwd,
            "approvalPolicy": "never",
            "sandbox": "danger-full-access",
        }
        decision = await _current_service_tier(
            client.request,
            session.cwd,
            subscription=subscription,
            provider=target,
            auth=selection.auth if selection is not None else auth,
            quota_workspace=selection.quota_workspace if selection is not None else quota_workspace,
            auth_observed_at=selection.auth_observed_at if selection is not None else auth_observed_at,
            stage=session.model_type,
            model=session.model,
            effort=session.effort,
        )
        if session.model is not None:
            resume_params["model"] = session.model
        resume_params["modelProvider"] = target
        profile = startup_features.effective(session.launch_kind, session.startup_profile)
        config = self._base_thread_config(lightweight=profile == "lightweight")
        owner_session_id = self._root_session_id
        if owner_session_id is not None:
            writer_session_id = writer_session_id or uuid.uuid4().hex
            config["mcp_servers"] = self._agents_server_config(owner_session_id, writer_session_id, client)["mcp_servers"]
        if session.launch_kind == "explore" and profile == "lightweight":
            config = await run_file_operation(self._explore_config, config)
        resume_params["config"] = config
        if profile != "full":
            resume_params = typing.cast(codex_types.ResumeParams, startup_features.codex_thread_config(dict(resume_params)))
        resume_params = {**resume_params, **await run_file_operation(codex_instruction_fields, session.launch_kind)}
        if owner_session_id is not None and writer_session_id is not None:
            # `thread/resume`の送信前に`hosts`索引を公開する。子MCPが起動時に直接の親を確定でき、  pyfltr: allow-comment
            # その親が起動した孫を復旧候補へ戻せるようにするためである。  pyfltr: allow-comment
            await run_file_operation(shared_roots.write_host_alias, owner_session_id, writer_session_id, session.session_id)
        resume_response = await self._request_thread_resume(client, resume_params, decision=decision)
        resumed_thread = resume_response.get("thread")
        if not isinstance(resumed_thread, dict) or resumed_thread.get("id") != session.session_id:
            raise AppServerError("thread/resume returned an unexpected thread.id")
        if (session.codex_model_provider is not None or "modelProvider" in resume_response) and resume_response.get(
            "modelProvider"
        ) != target:
            raise AppServerError("thread/resume did not confirm the requested connection")
        if session.codex_state_provider is not None and session.codex_state_provider != target:
            await codex_fast_mode.invalidate_provider(session.codex_state_provider)
        session.codex_state_provider = target
        return writer_session_id

    @staticmethod
    async def _compatible_resume_provider(session: SessionState, client: Any) -> str:
        # 状態の生成先の観測根拠は`docs/development/audit-records.md`の
        # 「agent-toolkit/agent_toolkit/_agents_server/codex_resume_state.py：会話状態の生成先：2026年10月23日」にある。
        target = session.codex_model_provider
        if target is None:
            effective = await codex_fast_mode.read_with_retry(
                client.request, "config/read", {"cwd": session.cwd, "includeLayers": False}
            )
            configuration = effective.get("config")
            if not isinstance(configuration, dict):
                raise codex_resume_state.IncompatibleResumeError("Codexの再開先設定を取得できず、状態互換性を確認できない")
            target = configuration.get("model_provider") or "openai"
            if not codex_providers.has_provider_configuration():
                target = codex_connection.SUBSCRIPTION_PROVIDER
        if not isinstance(target, str):
            raise codex_resume_state.IncompatibleResumeError("Codexの再開先設定が不正で、状態互換性を確認できない")
        if session.codex_state_provider != target:
            record = await client.request("thread/read", {"threadId": session.session_id, "includeTurns": False})
            thread = record.get("thread")
            path = thread.get("path") if isinstance(thread, dict) else None
            await run_file_operation(
                codex_resume_state.validate_resume,
                session.session_id,
                target,
                session.codex_state_provider,
                path if isinstance(path, str) else None,
            )
        return target

    async def _mark_incompatible_resume(
        self: CodexManager,
        session: SessionState,
        error: codex_resume_state.IncompatibleResumeError,
        *,
        new_reply: bool = False,
    ) -> None:
        if session.pending_result is not None:
            resume_waits.finalize_pending_result(session, touch=False)
        if new_reply:
            progress = (session.agent_message, session.plan, session.commentary, session.diff_changed, session.last_action)

            begin_reply(session, preserve_waits=True)
            session.agent_message, session.plan, session.commentary, session.diff_changed, session.last_action = progress
        session.status = "failed"
        session.error = {"message": str(error), "codexErrorInfo": codex_resume_state.INCOMPATIBLE_STATE}
        session.record_turn_completed()
        session.touch()
        await self._notify_waiters()

    async def _request_thread_resume(
        self: CodexManager, client: Any, params: codex_types.ResumeParams, *, decision: codex_fast_mode.FastTier | None = None
    ) -> dict[str, Any]:
        """unsubscribe後の閉鎖と再開が競合した場合だけ、閉鎖通知を待って再送する。  pyfltr: allow-comment

        待つ前に届いた閉鎖通知も保持し、固定秒数の待機へ置き換えない。
        """
        if "baseInstructions" not in params:
            params = {**params, **await run_file_operation(codex_instruction_fields)}

        async def send_resume() -> dict[str, Any]:
            if decision is None:
                return await client.request("thread/resume", params)
            return await _send_with_service_tier(
                client,
                "thread/resume",
                typing.cast(dict[str, Any], params),
                decision,
                provider=params.get("modelProvider"),
                record_start=True,
            )

        thread_id = params["threadId"]
        closed = asyncio.Event()
        self._resume_close_events[thread_id] = closed
        try:
            async with asyncio.timeout(shared_state.SESSION_INITIALIZATION_TIMEOUT):
                if await run_file_operation(session_record_paths.has_archived_codex_record, thread_id):
                    try:
                        await client.request("thread/unarchive", {"threadId": thread_id})
                    except JsonRpcResponseError as exc:
                        missing = redact_diagnostic(f"no archived rollout found for thread id {thread_id}")
                        message = str(exc).removeprefix("thread/unarchive: ").removeprefix("thread/unarchive: ")
                        if message != missing:
                            raise AppServerError(
                                f"Codexのアーカイブを解除できません: {exc}. "
                                f"`codex unarchive {thread_id}` で解除して再送してください"
                            ) from exc
                try:
                    return await send_resume()
                except JsonRpcResponseError as exc:
                    if str(exc) != (
                        f"thread/resume: thread {thread_id} is closing; retry thread/resume after the thread is closed"
                    ):
                        raise
                    async with self._condition:
                        await self._condition.wait_for(
                            lambda: (
                                closed.is_set()
                                or getattr(client, "closed", False)
                                or getattr(client, "reader_failure", None) is not None
                            )
                        )
                    if not closed.is_set():
                        raise
                return await send_resume()
        except JsonRpcResponseError as exc:
            if exc.method == "thread/resume" and thread_id in str(exc) and "already has an active writer" in str(exc):
                raise codex_resume_state.ThreadWriterConflictError(str(exc)) from exc
            raise
        finally:
            self._resume_close_events.pop(thread_id, None)

    def _hold_provider_failure(self: CodexManager, session: SessionState, error: Any = None) -> bool:
        """候補切替の間は失敗を公開せず、既存の監視から継続を一度だけ配送する。"""
        if (
            session.interrupt_requested
            or not self._provider_failure(session, error)
            or not codex_providers.has_provider_configuration()
        ):
            return False
        session.hold_result(
            turn_state.CodexProviderWait(
                {"status": session.status, "agent_message": session.agent_message, "error": session.error}
            )
        )
        kind = codex_connection.provider_kind(
            session.codex_model_provider, subscription_provider=session.codex_subscription_provider
        )
        if kind == "credits":
            api_credits.record_shortage("codex")
        session.status = "running"
        return True

    @staticmethod
    def _provider_failure(session: SessionState, error: Any = None) -> bool:
        """利用上限で終了した失敗と、移行済みAPIが受け付けなかった失敗だけを、代替の接続先での試行の対象と判定する。

        オーケストレーターは会話の中で接続を切り替えないため対象にしない。
        """
        if not session.codex_model_provider or not session.turn_completed or session.turn_start_ambiguous:
            return False
        if codex_connection.role_of(session.model_type) in {"cli", "orchestrator"}:
            return False
        result = session.pending_result
        status = result["status"] if result is not None else session.status
        if error is None:
            error = result["error"] if result is not None else session.error
        if isinstance(error, dict) and error.get("codexErrorInfo") == codex_resume_state.WRITER_CONFLICT:
            return False
        limit = error.get("usageLimit") if isinstance(error, dict) else None
        if isinstance(limit, dict) and usage_limit_policy.should_wait("codex", limit.get("type")):
            return False
        if session.codex_provider_resume_pending:
            return True
        is_subscription = session.codex_model_provider == session.codex_subscription_provider
        if (
            status == "failed"
            and is_subscription
            and codex_providers.fallback_failure(error, subscription=True)
            and usage_limit_policy.routes("codex", limit.get("type") if isinstance(limit, dict) else None)[0] == "candidate"
            and configured_model.has_other_pass1_candidate(session)
        ):
            return False
        return status == "failed" and codex_providers.fallback_failure(error, subscription=is_subscription)

    @staticmethod
    async def _apply_connection_order(session: SessionState, client: Any) -> codex_providers.ProviderSelection | None:
        role = codex_connection.role_of(session.model_type)
        if limit := connection_limit.current():
            kind = codex_connection.recorded_explicit_kind(session.codex_model_provider, session.codex_subscription_provider)
            limit.require_match("codex", kind)
            return await codex_providers.select(
                client.request, session.cwd, primary=session.codex_model_provider, role=role, client=client
            )
        if not codex_connection.outside_order(
            session.codex_model_provider, role, subscription_provider=session.codex_subscription_provider
        ):
            return None
        selection = await codex_providers.select(client.request, session.cwd, role=role, client=client)
        _LOG.info("Codex接続先を使用順の先頭へ移しました: session_id=%s provider=%s", session.session_id, selection.primary)
        session.codex_model_provider = selection.primary
        session.codex_subscription_provider = selection.primary if selection.subscription else None
        await connection_kind.confirm_codex(session)
        return selection
