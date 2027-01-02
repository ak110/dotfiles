from __future__ import annotations

import asyncio
import functools
import logging
import pathlib
import shutil
import sqlite3
import typing
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal, cast

from agent_toolkit._agents_server import (
    api_credits,
    child_environment,
    claude_plugins,
    claude_settings,
    claude_stream,
    connection_plan,
    engine_types,
    launch_requests,
    launch_requests_preflight,
    repeated_output,
    result_projection,
    resume_waits,
    session_errors,
    session_identity,
    turn_state,
    unread_sends,
)
from agent_toolkit._agents_server import (
    connection_kind as connection_kind_records,
)
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._agents_server.claude_channels import ChildCompletionDelivery, ChildCompletionPrompt, _CommandChannel
from agent_toolkit._agents_server.claude_diagnostics import (
    _DEBUG_LOG_DIR_NAME,
    _InitializationDiagnostic,
    _owned_runtime_processes,
    _prepare_debug_file,
)
from agent_toolkit._agents_server.claude_messages import (
    consume_assistant_message,
)
from agent_toolkit._agents_server.claude_options import (
    _LAUNCH_ALLOWED_TOOLS,
    _build_options,
    _settings_from_cmdline,
    plugin_roots,
)
from agent_toolkit._agents_server.claude_stream import ClaudeStream
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._agents_server.session_errors import SessionInitializationTimeoutError, SessionOwnerGoneError
from agent_toolkit._agents_server.session_state import PaygBinding
from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate, ResumePrompt, SessionState, begin_reply
from agent_toolkit._atk import claude_connection, claude_connection_plan, config_resolution
from agent_toolkit._common import claude_connection as connection_settings
from agent_toolkit._common import connection_limit, delivery_class, payg_spending

__all__ = [
    "ClaudeServerManager",
    "LaunchKind",
    "SessionOwnerGoneError",
    "_CommandChannel",
    "_DEBUG_LOG_DIR_NAME",
    "_InitializationDiagnostic",
    "_LAUNCH_ALLOWED_TOOLS",
    "_build_options",
    "_owned_runtime_processes",
    "_prepare_debug_file",
    "_settings_from_cmdline",
    "check_dependencies",
    "consume_assistant_message",
    "plugin_roots",
    "shutil",
]

_LOG = logging.getLogger("agent-toolkit.agents-server.claude")

type UnreadFollowups = Callable[[], Awaitable[tuple[str, ...]]]


_EMPTY_CREDITS = "特典クレジットの残高不足が分かった"


class _ChannelReplaced(Exception):
    pass


def check_dependencies() -> None:
    options = _build_options(str(pathlib.Path.cwd()), None, None)
    claude_settings.cleanup_settings(options)


class ClaudeServerManager(ClaudeStream):
    START_FAILURE_EXCLUDES_CANDIDATE: typing.ClassVar[bool] = False

    ACCEPTS_INPUT_WHILE_RUNNING: typing.ClassVar[bool] = True
    INTERRUPT_REQUIRES_TURN_ID: typing.ClassVar[bool] = False

    async def __aenter__(self) -> ClaudeServerManager:
        return self

    async def __aexit__(self, *_exception: object) -> None:
        await self.close()

    async def start(
        self,
        prompt: str,
        cwd: str,
        model: str | None = None,
        effort: str | None = None,
        *,
        model_type: str | None = None,
        launch_kind: LaunchKind = "delegate",
        excluded_candidates: frozenset[ModelCandidate] = frozenset(),
        request_prompt: str | None = None,
        result_contract_recovery_consumed: bool = False,
    ) -> SessionState:
        role = engine_types.claude_connection_role(model_type)
        inherited_env = child_environment.inherited()
        await run_file_operation(config_resolution.allocation_kinds, "claude")
        limit = connection_limit.current()
        if limit is not None:
            limit.require_match("claude", limit.kind)
            if limit.prepaid:
                if claude_connection.managed():
                    choices = claude_connection.candidates(role, env=inherited_env, payg_mode="exclude")
                else:
                    choice = claude_connection.configured_connection("subscription", env=inherited_env)
                    choices = claude_connection.Candidates((choice,), role=role)
            else:
                choice = claude_connection.configured_connection(limit.kind, env=inherited_env)
                choices = claude_connection.Candidates((choice,), role=role)
        else:
            choices = claude_connection.candidates(role, env=inherited_env)
        failures = list(choices.diagnostics)
        blocks = connection_plan.STARTING_BLOCKS.get() or {}
        connections, excluded = choices.connections, ""
        if limit is None or limit.prepaid:
            connections, excluded = await run_file_operation(connection_plan.startable, choices.connections, blocks)
        if excluded:
            _LOG.info("claude_connection_excluded order=%s", ",".join(item.kind for item in connections))
        if (
            not connections
            and config_resolution.PAYG_MODE.get() == "exclude"
            and claude_connection.candidates(role, env=inherited_env, payg_mode="only").connections
        ):
            from agent_toolkit._agents_server.codex_protocol import StartCandidateUnavailable

            raise StartCandidateUnavailable(
                "Claudeのサブスクリプション・クレジット接続が無いため1巡目では起動せず、他候補を先に試す",
                scope="launch_engine",
            )
        if excluded and not connections:
            from agent_toolkit._agents_server.codex_protocol import StartCandidateUnavailable

            raise StartCandidateUnavailable(
                "; ".join((f"Claudeの使える接続がない。除いた接続: {excluded}", *failures)), scope="launch_engine"
            )
        from agent_toolkit._agents_server import launch_admission, manager_start_lifecycle  # noqa: PLC0415

        for index, connection in enumerate(connections):
            if (
                connection.kind == "subscription"
                and choices.connections[0].kind == "credits"
                and manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.get()
            ):
                block = await run_file_operation(
                    launch_admission.claude_subscription_block, model_type or "delegate", new_work=True
                )
                if block is not None:
                    raise block
            _LOG.info("claude_connection_attempt connection=%s role=%s resumed=false", connection.kind, role)
            try:
                session = await self._start_owned_task(
                    prompt,
                    cwd,
                    model,
                    effort,
                    session_id=None,
                    model_type=model_type,
                    launch_kind=launch_kind,
                    excluded_candidates=excluded_candidates,
                    turn_seq=1,
                    request_prompt=request_prompt,
                    result_contract_recovery_consumed=result_contract_recovery_consumed,
                    api_env_file=connection.api_env_file,
                    connection_kind=connection.kind,
                    isolation_env_files=connection.isolation_env_files,
                )
                session.claude_connection_diagnostics = choices.warnings
                _LOG.info("claude_connection_selected session_id=%s connection=%s", session.session_id, connection.kind)
                return session
            except claude_plugins.PluginPreparationError:
                raise
            except (SessionInitializationTimeoutError, session_identity.DuplicateSessionIdentityError) as error:
                if (
                    index
                    and isinstance(error, SessionInitializationTimeoutError)
                    and not isinstance(error, session_errors.OrganizationSettingsUnavailable)
                ):
                    error.uncreated = False
                _LOG.info(
                    "claude_connection_failed connection=%s phase=initialization error_type=%s",
                    connection.kind,
                    type(error).__name__,
                )
                raise
            except (OSError, ValueError, RuntimeError) as error:
                _LOG.info(
                    "claude_connection_failed connection=%s phase=initialization error_type=%s%s",
                    connection.kind,
                    type(error).__name__,
                    f" reason={error}" if isinstance(error, payg_spending.Refused) else "",
                )
                if connection.kind == "inherit":
                    raise
                failures.append(f"{connection.kind}: {type(error).__name__}: {error}。認証と利用枠を確認する")
        raise RuntimeError("Claude接続候補が全て不成立: " + "; ".join(failures))

    async def resume(
        self,
        session_id: str,
        prompt: ResumePrompt,
        cwd: str,
        model: str | None = None,
        effort: str | None = None,
        *,
        model_type: str | None = None,
        launch_kind: LaunchKind = "delegate",
        excluded_candidates: frozenset[ModelCandidate] = frozenset(),
        turn_seq: int = 0,
        fast_mode: bool | None = None,
        api_env_file: str | None = None,
        connection_kind: connection_settings.ConnectionKind = "inherit",
        connection_blocks: Mapping[str, claude_connection_plan.Block] | None = None,
        request_prompt: str | None = None,
        result_contract_recovery_consumed: bool = False,
        existing_session: SessionState | None = None,
        isolation_env_files: tuple[str, ...] = (),
        handoff_prompt: str = "",
        finish_on_init_error: bool = True,
    ) -> SessionState:
        del fast_mode
        if existing_session is not None:
            await launch_requests.reject_stale_role_reply(existing_session)
        await run_file_operation(config_resolution.allocation_kinds, "claude")
        limit = connection_limit.current()
        prior_kind = (existing_session.claude_connection or "inherit") if existing_session else connection_kind
        try:
            if limit is not None:
                limit.require_match("claude", prior_kind)
                if limit.prepaid:
                    if claude_connection.managed():
                        selected_connection = claude_connection.apply_current_settings(
                            connection_settings.Connection(
                                cast(connection_settings.ConnectionKind, prior_kind),
                                api_env_file or (existing_session.claude_api_env_file if existing_session else None),
                                isolation_env_files,
                            ),
                            role=(existing_session.claude_role if existing_session else None)
                            or engine_types.claude_session_role(model_type),
                            env=child_environment.inherited(),
                        )
                    else:
                        selected_connection = claude_connection.configured_connection(
                            "subscription", env=child_environment.inherited()
                        )
                else:
                    selected_connection = claude_connection.configured_connection(limit.kind, env=child_environment.inherited())
            else:
                selected_connection = claude_connection.apply_current_settings(
                    connection_settings.Connection(
                        cast(connection_settings.ConnectionKind, prior_kind),
                        api_env_file or (existing_session.claude_api_env_file if existing_session else None),
                        isolation_env_files,
                    ),
                    role=(existing_session.claude_role if existing_session else None)
                    or engine_types.claude_session_role(model_type),
                    env=child_environment.inherited(),
                )
        except (RuntimeError, ValueError) as error:
            if delivery_class.classify(error) == delivery_class.UNDETERMINED:
                delivery_class.mark(error, delivery_class.RESENDABLE)
            raise
        role = engine_types.claude_connection_role(model_type)
        planned = existing_session or SessionState(
            session_id,
            cwd,
            model=model,
            effort=effort,
            engine="claude",
            model_type=model_type,
            launch_kind=launch_kind,
            claude_api_env_file=api_env_file,
            claude_connection=prior_kind,
            claude_blocks=dict(connection_blocks or {}),
        )
        if limit is None:
            previous_kind = selected_connection.kind
            selected_connection = await run_file_operation(connection_plan.connection_for_turn, planned, selected_connection)
            if selected_connection.kind != previous_kind:
                _LOG.info(
                    "claude_connection_moved session_id=%s previous=%s selected=%s",
                    session_id,
                    previous_kind,
                    selected_connection.kind,
                )
        connection_kind = selected_connection.kind
        api_env_file = selected_connection.api_env_file
        isolation_env_files = selected_connection.isolation_env_files
        await self._stop_owned_task(session_id)
        if existing_session is not None:
            # バックグラウンドタスクは止めた旧CLIプロセスに属し、プロセスの終了で止まる。旧プロセスは受信列へ
            # 終了を通知せず、新しいプロセスの`stopped`の通知は初期化メッセージより前に届くため、ここで追跡を終える。
            # 観測根拠は`docs/development/audit-records-agents-server.md`の
            # 「agent-toolkit/agent_toolkit/_agents_server/claude.py：CLIプロセスの終了とバックグラウンドタスクの通知：2026年11月19日」にある。
            # pyfltr: allow-comment(判断の理由)
            existing_session.live_tasks.clear()
            existing_session.agents_wait_tool_uses.clear()
            # SDKは作業ディレクトリがないと接続で失敗し、その時点で会話は次のターンへ進んでいるため、先に拒否する。
            # pyfltr: allow-comment(外部制約)
            launch_requests_preflight.require_working_directory(cwd)
            begin_reply(existing_session, preserve_waits=True)
            if isinstance(prompt, ChildCompletionPrompt):
                prompt.child_delivery.reply_key = (existing_session.turn_seq, existing_session.started_at)
        selected = connection_kind
        _LOG.info("claude_connection_attempt connection=%s role=%s resumed=true", selected, role)
        start = functools.partial(
            self._start_owned_task,
            cwd=cwd,
            model=model,
            effort=effort,
            session_id=session_id,
            model_type=model_type,
            launch_kind=launch_kind,
            excluded_candidates=excluded_candidates,
            turn_seq=turn_seq + 1,
            request_prompt=request_prompt,
            result_contract_recovery_consumed=result_contract_recovery_consumed,
            api_env_file=api_env_file,
            connection_kind=selected,
            existing_session=existing_session,
            isolation_env_files=isolation_env_files,
            handoff_prompt=handoff_prompt,
        )
        try:
            with connection_plan.STARTING_BLOCKS.set(planned.claude_blocks):
                session = await self._resume_until_initialized(
                    start, prompt, existing_session, turn_seq + 1, finish=finish_on_init_error
                )
        except claude_plugins.PluginPreparationError:
            raise
        except (OSError, ValueError, RuntimeError, SessionInitializationTimeoutError) as error:
            _LOG.info(
                "claude_connection_failed connection=%s phase=initialization error_type=%s",
                selected,
                type(error).__name__,
            )
            raise
        _LOG.info("claude_connection_selected session_id=%s connection=%s", session.session_id, selected)
        return session

    async def _resume_until_initialized(
        self,
        start: Callable[[ResumePrompt], Awaitable[SessionState]],
        prompt: ResumePrompt,
        existing: SessionState | None,
        turn_seq: int,
        *,
        finish: bool,
    ) -> SessionState:
        try:
            for _ in range(shared_state.SESSION_INITIALIZATION_ATTEMPTS - 1):
                try:
                    return await start(prompt)
                except session_errors.OrganizationSettingsUnavailable as error:
                    again = prompt.again()
                    if again is None or existing is not None and existing.interrupt_requested:
                        raise
                    _LOG.warning("claude_resume_retry reason=organization_settings error=%s", error)
                    await asyncio.sleep(shared_state.SESSION_INITIALIZATION_RETRY_INTERVAL)
                    prompt = again
            return await start(prompt)
        except BaseException as error:
            unowned: asyncio.Future[SessionState] = asyncio.get_running_loop().create_future()
            if (
                finish
                and existing is not None
                and shared_state.finish_unowned_start(unowned, turn_seq, error, session=existing)
            ):
                await self._notify_waiters()
            raise

    async def _start_owned_task(
        self,
        prompt: str | ResumePrompt,
        cwd: str,
        model: str | None,
        effort: str | None,
        *,
        session_id: str | None,
        model_type: str | None,
        launch_kind: LaunchKind,
        excluded_candidates: frozenset[ModelCandidate],
        turn_seq: int,
        api_env_file: str | None = None,
        connection_kind: connection_settings.ConnectionKind = "inherit",
        request_prompt: str | None = None,
        result_contract_recovery_consumed: bool = False,
        existing_session: SessionState | None = None,
        isolation_env_files: tuple[str, ...] = (),
        handoff_prompt: str = "",
    ) -> SessionState:
        if limit := connection_limit.current():
            limit.require_match("claude", connection_kind)
        diagnostic = _InitializationDiagnostic()
        if connection_kind == "subscription" and not isolation_env_files:
            isolation_env_files = claude_connection.apply_current_settings(
                connection_settings.Connection(connection_kind),
                role=engine_types.claude_session_role(model_type),
                env=child_environment.inherited(),
            ).isolation_env_files
        payg: PaygBinding | None = None

        def reserved(turn: payg_spending.Turn) -> None:
            nonlocal payg
            payg = PaygBinding(turn)

        if connection_kind == "payg":
            reserve = functools.partial(
                config_resolution.open_payg_turn,
                "claude",
                launch=session_id or payg_spending.launch_id(),
                turn=str(turn_seq),
                model=model,
                role=engine_types.claude_connection_role(model_type),
                session_id=session_id,
            )
            try:
                await run_file_operation(reserve, on_success=reserved)
            except asyncio.CancelledError:
                if payg is not None:
                    await run_file_operation(payg.release_unbound)
                raise
        elif session_id is not None:
            await run_file_operation(payg_spending.default().leave, session_id)
        try:
            session = await self._start_reserved_task(
                prompt,
                cwd,
                model,
                effort,
                session_id=session_id,
                model_type=model_type,
                launch_kind=launch_kind,
                excluded_candidates=excluded_candidates,
                turn_seq=turn_seq,
                api_env_file=api_env_file,
                connection_kind=connection_kind,
                request_prompt=request_prompt,
                result_contract_recovery_consumed=result_contract_recovery_consumed,
                existing_session=existing_session,
                isolation_env_files=isolation_env_files,
                handoff_prompt=handoff_prompt,
                diagnostic=diagnostic,
                payg=payg,
            )
        except BaseException:
            if payg is not None and (
                diagnostic.stage in {"created", "creating_client", "connecting"}
                or (isinstance(prompt, ChildCompletionPrompt) and prompt.child_delivery.outcome == "not_sent")
            ):
                payg.unbind()
                await run_file_operation(payg.release_unbound)
            elif payg is not None and session_id is None and payg.session is None:
                # connected は送信中も含む。明細を照合できないため、終了週の間は見積額を保つ。
                # pyfltr: allow-comment(判断の理由)
                await run_file_operation(payg_spending.default().end, payg.turn, "finished")
            raise
        if payg is not None and session_id is None:
            try:
                await run_file_operation(payg_spending.default().bind, payg.turn, session.session_id)
            except (OSError, sqlite3.Error) as error:
                _LOG.warning("payg_turn_bind_failed session_id=%s error=%s", session.session_id, error)
        return session

    async def _start_reserved_task(
        self,
        prompt: str | ResumePrompt,
        cwd: str,
        model: str | None,
        effort: str | None,
        *,
        session_id: str | None,
        model_type: str | None,
        launch_kind: LaunchKind,
        excluded_candidates: frozenset[ModelCandidate],
        turn_seq: int,
        api_env_file: str | None,
        connection_kind: connection_settings.ConnectionKind,
        request_prompt: str | None,
        result_contract_recovery_consumed: bool,
        existing_session: SessionState | None,
        isolation_env_files: tuple[str, ...],
        handoff_prompt: str,
        diagnostic: _InitializationDiagnostic,
        payg: PaygBinding | None,
    ) -> SessionState:
        debug_file = await run_file_operation(_prepare_debug_file, launch_kind)
        diagnostic.debug_file = str(debug_file) if debug_file is not None else None
        credit_path = api_env_file if connection_kind == "credits" else None
        launch_request = request_prompt if request_prompt is not None else prompt if isinstance(prompt, str) else handoff_prompt
        credit_source = await run_file_operation(api_credits.credit_source, credit_path) if credit_path else None
        options = await run_file_operation(
            _build_options,
            cwd,
            model,
            effort,
            session_id,
            launch_kind=launch_kind,
            stderr=diagnostic.capture_stderr,
            debug_file=debug_file,
            root_session_id=self._root_session_id,
            api_env_file=api_env_file,
            connection_kind=connection_kind,
            isolation_env_files=isolation_env_files,
            startup_profile=existing_session.startup_profile if existing_session is not None else None,
            handoff_prompt=existing_session.prompt if existing_session else launch_request,
            model_type=model_type,
        )
        confirmed_connection = (
            await connection_kind_records.inherited_claude(child_environment.inherited(), cwd)
            if connection_kind == "inherit"
            else None
        )
        loop = asyncio.get_running_loop()
        if credit_path and credit_source != await run_file_operation(api_credits.credit_source, credit_path):
            credit_source = None
        prepared_reloader = claude_stream.ClaudePluginReloader(vars(options), loop)
        try:
            await asyncio.wait_for(
                prepared_reloader.prepare(),
                timeout=claude_plugins.PLUGIN_PREPARATION_TIMEOUT,
            )
        except BaseException as exc:
            stage = prepared_reloader.prepare_stage
            try:
                await prepared_reloader.close()
            finally:
                await run_file_operation(claude_settings.cleanup_settings, options)
            if isinstance(exc, asyncio.CancelledError):
                raise
            prep_error = claude_plugins.PluginPreparationError(
                f"Claude起動前のプラグイン準備に失敗（段={stage}）: {type(exc).__name__}: {exc}",
                stage=stage,
            )
            _LOG.error("Claude起動前準備失敗: stage=%s error_type=%s error=%s", stage, type(exc).__name__, exc)
            raise prep_error from exc
        initialized: asyncio.Future[SessionState] = loop.create_future()
        with config_resolution.payg_mode_scope("all"):
            task: asyncio.Task[Any] = asyncio.create_task(
                self._run(
                    prompt,
                    cwd,
                    model,
                    effort,
                    options,
                    initialized,
                    expected_session_id=session_id,
                    model_type=model_type,
                    launch_kind=launch_kind,
                    excluded_candidates=excluded_candidates,
                    turn_seq=turn_seq,
                    diagnostic=diagnostic,
                    api_env_file=api_env_file,
                    connection_kind=connection_kind,
                    existing_session=existing_session,
                    request_prompt=launch_request,
                    result_contract_recovery_consumed=result_contract_recovery_consumed,
                    confirmed_connection=confirmed_connection,
                    credit_source=credit_source,
                    payg=payg,
                    prepared_reloader=prepared_reloader,
                )
            )
        self._tasks.add(task)
        task.add_done_callback(self._forget_task)

        async def finish_failed_initialization(error: BaseException) -> None:
            await self._release_unstarted_task(task)
            if shared_state.finish_unowned_start(initialized, turn_seq, error):
                await self._notify_waiters()

        try:
            session = await asyncio.wait_for(initialized, timeout=shared_state.SESSION_INITIALIZATION_TIMEOUT)
            if diagnostic.mcp_recovery_task is not None:
                recovery_budget = (
                    max(
                        0.0,
                        shared_state.START_RESULT_DEADLINE_SECONDS
                        - shared_state.SESSION_INITIALIZATION_TIMEOUT * shared_state.SESSION_INITIALIZATION_ATTEMPTS
                        - shared_state.SESSION_INITIALIZATION_RETRY_INTERVAL
                        - shared_state.START_AVAILABILITY_TIMEOUT,
                    )
                    / 2
                )
                completed, _ = await asyncio.wait({diagnostic.mcp_recovery_task}, timeout=recovery_budget)
                if completed:
                    await diagnostic.mcp_recovery_task
        except TimeoutError as exc:
            await finish_task(asyncio.create_task(finish_failed_initialization(exc)))
            diagnostic.record_exception(exc)
            details = await diagnostic.public_async()
            _LOG.error("Claudeセッション初期化タイムアウト: diagnostic=%s", details)
            timeout = SessionInitializationTimeoutError(
                f"Claude session did not reach init within {shared_state.SESSION_INITIALIZATION_TIMEOUT:.0f}s: "
                f"cwd={cwd}, launch_kind={launch_kind}, model={model}; diagnostic={details}"
            )
            timeout.uncreated = session_id is None and initialized.cancelled() and task.done() and not diagnostic.init_received
            raise timeout from exc
        except BaseException as exc:
            blocked = (
                None if diagnostic.init_received else session_errors.organization_settings_unavailable(exc, connection_kind)
            )
            await finish_task(asyncio.create_task(finish_failed_initialization(blocked or exc)))
            diagnostic.record_exception(exc)
            _LOG.error("Claudeセッション初期化失敗: diagnostic=%s", await diagnostic.public_async())
            if blocked is None:
                raise
            blocked.uncreated = session_id is None
            raise delivery_class.mark(blocked, delivery_class.RESENDABLE) from exc
        session.claude_applied_effort = effort
        return session

    async def send_message(
        self,
        session: SessionState,
        prompt: str,
        *,
        child_delivery: ChildCompletionDelivery | None = None,
        unread: UnreadFollowups | None = None,
    ) -> engine_types.ReplyResult | engine_types.Steered:
        lock = self._reply_locks.get(session.session_id)
        if lock is None:
            lock = self._reply_locks[session.session_id] = asyncio.Lock()
        async with lock:
            while True:
                # 待ちの点検も同じ会話を始め直すため、始め直しが終わってから今の状態で届け方を決める。
                # 始め直す間の中断は、終了済みと答えずに排他を待つ。 pyfltr: allow-comment(判断の理由)
                async with session.turn_control_lock:
                    resume_waits.claim_hold(session)
                    delivered = await self._restart_for_reply(session, prompt, child_delivery, unread)
                if delivered is not None:
                    return delivered
                try:
                    if child_delivery is None:
                        return await self._send_message_owned(session, prompt)
                    return await self._send_message_owned(session, prompt, child_delivery=child_delivery)
                except _ChannelReplaced:
                    pass
                except SessionOwnerGoneError:
                    # 受け付けを待つ間に、CLIを止める保留が置かれた。会話は1つの経路だけで開き直す。
                    # pyfltr: allow-comment(判断の理由)
                    if child_delivery is not None or not resume_waits.reopens_engine(session):
                        raise

    def is_running(self, session: SessionState) -> bool:
        return session.session_id in self._channels

    async def _restart_for_reply(
        self,
        session: SessionState,
        prompt: str,
        child_delivery: ChildCompletionDelivery | None,
        unread: UnreadFollowups | None,
    ) -> engine_types.ReplyResult | None:
        held = resume_waits.HeldTurn.of(session) if resume_waits.reopens_engine(session) else None
        if not self.is_running(session) and held is None:
            return None
        switching = session.claude_api_resume_pending
        held_without_pending = session.awaiting_auto_resume and not resume_waits.has_pending_auto_resume_targets(session)
        waits_for_children = resume_waits.waits_only_for_children(session)
        if held is None and not (session.terminal or held_without_pending or waits_for_children):
            return None
        repeated = isinstance(session.hold, turn_state.RepeatedOutputWait)
        change = None if switching or repeated else await self.connection_change(session)
        if waits_for_children and not resume_waits.waits_only_for_children(session):
            return None
        role = session.claude_role or engine_types.claude_session_role(session.model_type)
        used = connection_plan.used(session)
        if (
            change is None
            and not repeated
            and used is not None
            and used.kind == "credits"
            and ((limit := connection_limit.current()) is None or limit.prepaid)
        ):
            following = await run_file_operation(connection_plan.connection_for_turn, session, used)
            if following.kind != used.kind:
                change = _EMPTY_CREDITS
        if (
            change is None
            and held is None
            and (
                waits_for_children
                or session.claude_applied_effort == session.effort
                and not claude_connection.outside_order(session.claude_connection, role)
            )
        ):
            return None
        notice = resume_waits.CONNECTION_FAILURE_NOTICE if switching else repeated_output.RESUME_NOTICE if repeated else ""
        if change is not None:
            notice = resume_waits.stopped_wait_notice(session, change)
        if held is not None and unread is not None:
            # 止まったCLIが残りの追送を読み始めた後に照合しないよう、先に止める。 pyfltr: allow-comment(判断の理由)
            await self._stop_owned_task(session.session_id)
            notice = unread_sends.attach(notice, await unread())
        if notice:
            prompt = f"{launch_requests.wrap_delivery_body(notice)}\n{prompt}"
        previous = session.previous_result() if session.terminal and not session.awaiting_auto_resume else None
        try:
            await self.restart(session, prompt, child_delivery=child_delivery, finish_on_init_error=held is None)
        except BaseException as error:
            if held is not None:
                if not isinstance(error, payg_spending.Refused) or not resume_waits.hold_after_payg_refusal(
                    session, held, error
                ):
                    unowned: asyncio.Future[SessionState] = asyncio.get_running_loop().create_future()
                    shared_state.finish_unowned_start(unowned, held.turn_seq + 1, error, session=session)
                await self._notify_waiters()
            raise
        return {"delivery": "reply_started", "previous_result": previous}

    async def _send_message_owned(
        self, session: SessionState, prompt: str, *, child_delivery: ChildCompletionDelivery | None = None
    ) -> engine_types.ReplyResult | engine_types.Steered:
        channel = self._channels.get(session.session_id)
        extra: dict[str, Any] = {} if child_delivery is None else {"child_delivery": child_delivery}
        retry = child_delivery is not None and session.claude_child_resume_retry_turn == session.turn_seq
        if channel is None:
            if retry:
                previous = session.previous_result() if session.terminal and not session.awaiting_auto_resume else None
                await self._reopen_for_child(session, prompt, child_delivery)
                return {"delivery": "reply_started", "previous_result": previous}
            raise SessionOwnerGoneError("the Claude session owner task has ended")
        held_without_pending = session.awaiting_auto_resume and not resume_waits.has_pending_auto_resume_targets(session)
        role = session.claude_role or engine_types.claude_session_role(session.model_type)
        payg = (
            PaygBinding(
                await run_file_operation(
                    functools.partial(
                        config_resolution.open_payg_turn,
                        "claude",
                        launch=session.session_id,
                        turn=str(session.turn_seq + 1),
                        model=session.model,
                        role="orchestrate" if session.model_type == "orchestrate" else role,
                        session_id=session.session_id,
                    )
                )
            )
            if session.claude_connection == "payg" and (session.terminal or held_without_pending or child_delivery is not None)
            else None
        )
        future: asyncio.Future[tuple[str, dict[str, Any] | None]] | None = None
        try:
            async with session.turn_control_lock:
                resume_waits.claim_hold(session)
                if not session.terminal and session.interrupt_requested:
                    raise result_projection.resend_after_wait("the active Claude turn is being interrupted")
                if self._channels.get(session.session_id, channel) is not channel:
                    raise _ChannelReplaced
                future = channel.send("prompt", prompt, payg=payg, **extra)
                receipt, previous_result = await future
                actual_delivery = cast(engine_types.ReplyDelivery | Literal["steered"], receipt)
        except BaseException as error:
            not_sent = future is None or (
                isinstance(error, SessionOwnerGoneError) and child_delivery is not None and child_delivery.outcome == "not_sent"
            )
            if payg is not None and (future is None or not payg.owned or not future.cancelled()):
                payg.release_unbound()
            if not isinstance(error, SessionOwnerGoneError) or not retry or not not_sent:
                raise
            await self._reopen_for_child(session, prompt, child_delivery)
            return {"delivery": "reply_started", "previous_result": None}
        if payg is not None:
            payg.release_unbound()
        if actual_delivery in ("reply_started", "reply_failed", "reply_ambiguous"):
            return {"delivery": actual_delivery, "previous_result": previous_result}
        return {"delivery": actual_delivery}

    async def _reopen_for_child(
        self, session: SessionState, prompt: str, child_delivery: ChildCompletionDelivery | None
    ) -> None:
        async with session.turn_control_lock:
            resume_waits.claim_hold(session)
            await self._resume_next_turn(session, prompt, child_delivery=child_delivery)

    async def set_effort(self, session: SessionState, value: str) -> None:
        channel = self._channels.get(session.session_id)
        if channel is None:
            raise SessionOwnerGoneError("the Claude session owner task has ended")
        delivery, _previous = await channel.send("effort", value)
        if delivery != "effort_applied":
            raise RuntimeError(f"Claude effort設定を確認できない: {delivery}")

    async def connection_change(self, session: SessionState) -> str | None:
        if (limit := connection_limit.current()) is not None and not limit.prepaid:
            return None
        decision = await run_file_operation(connection_plan.plan, session)
        if not isinstance(decision, claude_connection_plan.Move) or decision.last_resort:
            return None
        if session.claude_connection == "credits":
            return _EMPTY_CREDITS
        returned = decision.connection.kind == "subscription"
        return "サブスクリプションの利用枠が戻った" if returned else "今の接続を使えない"

    async def restart(
        self,
        session: SessionState,
        prompt: str,
        *,
        child_delivery: ChildCompletionDelivery | None = None,
        finish_on_init_error: bool = True,
    ) -> None:
        used = connection_plan.used(session)
        try:
            await self._resume_next_turn(
                session, prompt, child_delivery=child_delivery, finish_on_init_error=finish_on_init_error
            )
        except BaseException:
            if used is not None:
                connection_plan.use(session, used)
            raise

    async def _resume_next_turn(
        self,
        session: SessionState,
        prompt: str,
        *,
        child_delivery: ChildCompletionDelivery | None = None,
        finish_on_init_error: bool = True,
    ) -> None:
        if child_delivery is not None and not child_delivery.accept(session):
            raise RuntimeError("子の完了通知を待っていたターンは終了しました")
        resume_prompt = ResumePrompt(prompt) if child_delivery is None else ChildCompletionPrompt(prompt, child_delivery)
        try:
            await self.resume(
                session.session_id,
                resume_prompt,
                session.cwd,
                session.model,
                session.effort,
                model_type=session.model_type,
                launch_kind=session.launch_kind,
                excluded_candidates=session.excluded_candidates,
                turn_seq=session.turn_seq,
                existing_session=session,
                finish_on_init_error=finish_on_init_error and child_delivery is None,
            )
        except BaseException:
            if (
                child_delivery is not None
                and child_delivery.outcome == "not_sent"
                and child_delivery.owns_reply(session)
                and not session.terminal
            ):
                child_delivery.held.restore(session)
            raise
        finally:
            resume_prompt.close()

    async def interrupt(self, session: SessionState) -> None:
        channel = self._channels.get(session.session_id)
        if channel is None and session.session_id not in self._residual_processes:
            raise SessionOwnerGoneError("the Claude session owner task has ended")
        if session.terminal:
            return
        session.interrupt_requested = True
        session.touch()
        try:
            if channel is None:
                await self._reclaim_runtime(session.session_id)
                delivery = "interrupt_accepted"
            else:
                future = channel.send("interrupt", "")
                delivery, _ = await future
        except Exception:
            session.interrupt_requested = False
            session.touch()
            await self._notify_waiters()
            raise
        if delivery != "interrupt_accepted":
            session.interrupt_requested = False
            session.touch()
            await self._notify_waiters()
            raise session_errors.DelegateBackendError(f"unexpected Claude interrupt delivery: {delivery}")
        await self._stop_owned_task(session.session_id)
        if session.pending_result is not None:
            resume_waits.finalize_pending_result(session, touch=False)
        resume_waits.clear_usage_limit_wait(session)
        session.api_error = None
        self._finalize_turn(session, {"status": "interrupted", "agent_message": session.agent_message, "error": session.error})
        await self._notify_waiters()
