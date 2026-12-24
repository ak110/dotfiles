"""Claude Agent SDKを1セッション1長命タスクで所有するバックエンド。

`ClaudeSDKClient`の接続、メッセージ消費、継続入力、切断は同じセッションタスクが担当する。
MCP層はキューへ入力を渡し、クライアントへ直接アクセスしない。
"""

from __future__ import annotations

# Codexだけを使う場合はClaude Agent SDKを読み込まない。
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
    engine_availability,
    engine_types,
    launch_requests,
    launch_requests_preflight,
    result_projection,
    resume_waits,
    session_errors,
    session_identity,
)
from agent_toolkit._agents_server import (
    connection_kind as connection_kind_records,
)
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._agents_server.claude_channels import ChildCompletionDelivery, ChildCompletionPrompt, _CommandChannel
from agent_toolkit._agents_server.claude_diagnostics import (
    _DEBUG_LOG_DIR_NAME,
    _DEBUG_LOG_RETENTION,
    _InitializationDiagnostic,
    _owned_runtime_processes,
    _prepare_debug_file,
    rename_debug_file_for_session,
)
from agent_toolkit._agents_server.claude_messages import (
    _connection_kind,
    _returns_to_subscription,
    consume_assistant_message,
    subscription_connection,
)
from agent_toolkit._agents_server.claude_options import (
    _LAUNCH_ALLOWED_TOOLS,
    _build_options,
    _settings_from_cmdline,
    plugin_roots,
)
from agent_toolkit._agents_server.claude_stream import ClaudeStream
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.session_errors import SessionInitializationTimeoutError, SessionOwnerGoneError
from agent_toolkit._agents_server.session_state import PaygBinding
from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate, ResumePrompt, SessionState, begin_reply
from agent_toolkit._atk import claude_connection, config_resolution
from agent_toolkit._common import claude_connection as connection_settings
from agent_toolkit._common import connection_limit, delivery_class, payg_spending

__all__ = [
    "ClaudeServerManager",
    "LaunchKind",
    "SessionOwnerGoneError",
    "_CommandChannel",
    "_DEBUG_LOG_DIR_NAME",
    "_DEBUG_LOG_RETENTION",
    "_InitializationDiagnostic",
    "_LAUNCH_ALLOWED_TOOLS",
    "_build_options",
    "_owned_runtime_processes",
    "_prepare_debug_file",
    "_settings_from_cmdline",
    "check_dependencies",
    "consume_assistant_message",
    "plugin_roots",
    "rename_debug_file_for_session",
    "shutil",
]

_LOG = logging.getLogger("agent-toolkit.agents-server.claude")


def _avoid_empty_credits(
    selected: connection_settings.Connection, session: SessionState | None, env: Mapping[str, str]
) -> connection_settings.Connection:
    """直前の1時間に残高不足が分かっていれば、続きを始める接続を`credits`から次の接続へ替える。  pyfltr: allow-comment"""
    choices = resume_waits.connection_choices("delegate", env=env, payg_mode=config_resolution.PAYG_MODE.get()).connections
    first = next(iter(api_credits.order(choices, _connection_kind, engine="claude")), selected)
    if first.kind == "credits" or session is not None and first.kind in session.claude_connection_failures:
        return selected
    _LOG.info("claude_connection_reordered reason=api_credits resumed=true selected=%s", first.kind)
    return first


def _leaves_empty_credits(session: SessionState) -> bool:
    """残高不足が分かっている`credits`の会話が、次のturnで移れる接続を持つか（条件は`resume`と同じ）。  pyfltr: allow-comment"""
    if session.claude_connection != "credits" or engine_types.claude_connection_role(session.model_type) != "delegate":
        return False
    current = connection_settings.Connection("credits")
    return _avoid_empty_credits(current, session, child_environment.inherited()).kind != "credits"


def check_dependencies() -> None:
    """Claude Agent SDKの依存を読み込み、optionsを構築する。"""
    options = _build_options(str(pathlib.Path.cwd()), None, None)
    claude_settings.cleanup_settings(options)


class ClaudeServerManager(ClaudeStream):
    """Claudeセッションの起動と継続入力を管理する。"""

    START_FAILURE_EXCLUDES_CANDIDATE: typing.ClassVar[bool] = False

    """起動状態や帰属が未確定の一般例外は返す。確認済みの起動前不成立だけを専用型で次候補へ渡す。"""

    ACCEPTS_INPUT_WHILE_RUNNING: typing.ClassVar[bool] = True
    INTERRUPT_REQUIRES_TURN_ID: typing.ClassVar[bool] = False

    """中断の要求にturnの識別子を使わない。"""

    """所有者のいない登録簿の記録を、委譲先CLIの記録から終了として引き継がない。"""

    async def __aenter__(self) -> ClaudeServerManager:
        return self

    async def __aexit__(self, *_exception: object) -> None:
        await self.close()

    @staticmethod
    def unavailable_reason(session: SessionState) -> str | None:
        """終了したsessionがengineの可用性を理由に失敗した場合、その除外理由を返す。

        429は利用枠の種類を付けて記録し、利用枠の種類を記録する前の実装が残した`429`と区別する。
        """

        def api_status_reason(status: Any) -> str:
            return str(status) if status != 429 else engine_availability.usage_limit_reason(session)

        return engine_availability.unavailable_reason(
            session, api_status_reason=api_status_reason, other_reason=engine_availability.model_rejection
        )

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
        # 課金先の観測の取り直しはCLIを起動しうるため、同期の許可判定より先にループの外で行う。  pyfltr: allow-comment
        await run_file_operation(config_resolution.allocation_kinds, "claude")
        limit = connection_limit.current()
        if limit is not None:
            limit.require_match("claude", limit.kind)
            choice = claude_connection.configured_connection(limit.kind, env=inherited_env)
            choices = claude_connection.Candidates((choice,), role=role)
        else:
            choices = claude_connection.candidates(role, env=inherited_env)
        failures = list(choices.diagnostics)
        failed = resume_waits.FAILED_CONNECTIONS.get()
        connections = tuple(item for item in choices.connections if failed is None or item.kind not in failed.failures)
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
        if failed is not None and not connections:
            from agent_toolkit._agents_server.codex_protocol import StartCandidateUnavailable

            raise StartCandidateUnavailable(
                "Claudeの失敗していない接続がない: " + "; ".join((*failed.failures, *failures)), scope="launch_engine"
            )
        if role == "delegate":
            # 同じプロセスで直前に残高不足を観測した場合は、クレジットで失敗して切り替える往復を省く。
            connections = api_credits.order(connections, _connection_kind, engine="claude")
            if connections != choices.connections:
                _LOG.info("claude_connection_reordered reason=api_credits order=%s", ",".join(c.kind for c in connections))
        for index, connection in enumerate(connections):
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
                # 従量課金の週予算による拒否は、認証値を含まない判定の内訳をログにも残す。  pyfltr: allow-comment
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
        subscription_retry_at: float | None = None,
        request_prompt: str | None = None,
        result_contract_recovery_consumed: bool = False,
        existing_session: SessionState | None = None,
        isolation_env_files: tuple[str, ...] = (),
        handoff_prompt: str = "",
        finish_on_init_error: bool = True,
    ) -> SessionState:
        """保存済みClaude sessionを新しい所有タスクで再開する。

        `subscription_retry_at`は、利用上限でAPIへ移した会話の解除予定時刻である。  pyfltr: allow-comment
        過ぎていればサブスクリプションへ戻す。
        `fast_mode`はCodexの速度の指定であり、本backendは受け取って使わない。
        """
        del fast_mode
        if existing_session is not None:
            await launch_requests.reject_stale_role_reply(existing_session)
        # 課金先の観測の取り直しはCLIを起動しうるため、同期の許可判定より先にループの外で行う。  pyfltr: allow-comment
        await run_file_operation(config_resolution.allocation_kinds, "claude")
        limit = connection_limit.current()
        prior_kind = (existing_session.claude_connection or "inherit") if existing_session else connection_kind
        try:
            if limit is not None:
                limit.require_match("claude", prior_kind)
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
            # 接続を選べない拒否は、CLIの起動と本文の送出より前に確定する。  pyfltr: allow-comment
            if delivery_class.classify(error) == delivery_class.UNDETERMINED:
                delivery_class.mark(error, delivery_class.RESENDABLE)
            raise
        role = engine_types.claude_connection_role(model_type)
        if limit is None and role == "delegate" and selected_connection.kind == "credits":
            selected_connection = await run_file_operation(
                _avoid_empty_credits, selected_connection, existing_session, child_environment.inherited()
            )
        elif limit is None and (
            subscription := await run_file_operation(
                subscription_connection, selected_connection.kind, subscription_retry_at, role
            )
        ):
            _LOG.info("claude_subscription_return session_id=%s", session_id)
            selected_connection = subscription
        connection_kind = selected_connection.kind
        api_env_file = selected_connection.api_env_file
        isolation_env_files = selected_connection.isolation_env_files
        await self._stop_owned_task(session_id)
        if existing_session is not None:
            # バックグラウンドタスクは止めた旧CLIプロセスに属し、プロセスの終了で止まる。旧プロセスは受信列へ
            # 終了を通知せず、新しいプロセスの`stopped`の通知は初期化メッセージより前に届くため、ここで追跡を終える。
            # 観測根拠は`docs/development/audit-records-agents-server.md`の
            # 「agent-toolkit/agent_toolkit/_agents_server/claude.py：CLIプロセスの終了とバックグラウンドタスクの通知：2026年11月19日」にある。  # noqa: E501
            existing_session.live_tasks.clear()
            existing_session.agents_wait_tool_uses.clear()
            # SDKは作業ディレクトリがないと接続で失敗し、その時点で会話は次のturnへ進んでいるため、先に拒否する。
            # 渡し先を決めてから次のturnを始めるまでに待機を増やさないよう、同期で確かめる。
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
        if existing_session is None:
            session.claude_subscription_retry_at = None if selected == "subscription" else subscription_retry_at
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
        """組織の設定を読み込めずに終わった再開を、新規の起動と同じ回数と間隔でやり直す。  pyfltr: allow-comment

        やり直す間はturnを失敗で確定しない。確定すると、起動した側が終わったものとして結果を受け取る。
        """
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
        payg = (
            PaygBinding(
                await run_file_operation(
                    functools.partial(
                        config_resolution.open_payg_turn,
                        "claude",
                        launch=session_id or payg_spending.launch_id(),
                        turn=str(turn_seq),
                        model=model,
                        role=engine_types.claude_connection_role(model_type),
                        session_id=session_id,
                    )
                )
            )
            if connection_kind == "payg"
            else None
        )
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
            # 最初の問い合わせを送った後か不明の失敗は、見込みのまま数える。  pyfltr: allow-comment
            if payg is not None and (
                diagnostic.stage in {"created", "creating_client", "connecting"}
                or (isinstance(prompt, ChildCompletionPrompt) and prompt.child_delivery.outcome == "not_sent")
            ):
                payg.unbind()
                payg.release_unbound()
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
        # 配送用に包んだ`prompt`は1行目が役割の見出しでないため、役割と入力は包む前の本文から読む。  pyfltr: allow-comment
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
                        shared_state.HOST_BACKGROUND_THRESHOLD_SECONDS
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
            # SDKがinitを届けないまま接続を保つ場合、所有タスクが失敗してもこの待機は解消しない。
            await finish_failed_initialization(exc)
            diagnostic.record_exception(exc)
            details = await diagnostic.public_async()
            _LOG.error("Claude session初期化timeout: diagnostic=%s", details)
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
            await finish_failed_initialization(blocked or exc)
            diagnostic.record_exception(exc)
            _LOG.error("Claude session初期化失敗: diagnostic=%s", await diagnostic.public_async())
            if blocked is None:
                raise
            blocked.uncreated = session_id is None
            raise delivery_class.mark(blocked, delivery_class.RESENDABLE) from exc
        if debug_file is not None:
            diagnostic.debug_file = str(
                await run_file_operation(rename_debug_file_for_session, debug_file, session.session_id, launch_kind)
            )
        await session.drain_registration()
        session.claude_applied_effort = effort
        return session

    async def send_message(
        self, session: SessionState, prompt: str, *, child_delivery: ChildCompletionDelivery | None = None
    ) -> engine_types.ReplyResult | engine_types.Steered:

        lock = self._reply_locks.get(session.session_id)
        if lock is None:
            lock = self._reply_locks[session.session_id] = asyncio.Lock()
        async with lock:
            if child_delivery is None:
                return await self._send_message_owned(session, prompt)
            return await self._send_message_owned(session, prompt, child_delivery=child_delivery)

    async def _send_message_owned(
        self, session: SessionState, prompt: str, *, child_delivery: ChildCompletionDelivery | None = None
    ) -> engine_types.ReplyResult | engine_types.Steered:
        channel = self._channels.get(session.session_id)
        extra: dict[str, Any] = {} if child_delivery is None else {"child_delivery": child_delivery}
        retry = child_delivery is not None and session.claude_child_resume_retry_turn == session.turn_seq
        if channel is None:
            if retry:
                previous = session.previous_result() if session.terminal and not session.awaiting_auto_resume else None
                await self._resume_next_turn(session, prompt, **extra)
                return {"delivery": "reply_started", "previous_result": previous}
            raise SessionOwnerGoneError("the Claude session owner task has ended")
        # 通常の追送と、孫sessionの終了・利用上限・過負荷の後の自動再開は、いずれもここで次のturnを始める。
        # 進行中のturnと、CLIが自ら次のturnを始め得る待機（バックグラウンドタスクなど）では所有タスクを止めない。
        held_without_pending = session.awaiting_auto_resume and not resume_waits.has_pending_auto_resume_targets(session)
        role = session.claude_role or engine_types.claude_session_role(session.model_type)
        waits_for_children = resume_waits.waits_only_for_children(session)
        if session.terminal or held_without_pending or waits_for_children:
            change = await self.connection_change(session)
            # 確かめる間に、待機が終わってCLIが次のturnを始めることがある。  # pyfltr: allow-comment
            if change is not None and (not waits_for_children or resume_waits.waits_only_for_children(session)):
                move, reason = change
                if notice := resume_waits.stopped_wait_notice(session, reason):
                    prompt = f"{launch_requests.wrap_delivery_body(notice)}\n{prompt}"
                return cast(engine_types.ReplyResult, await move(session, prompt, **extra))
            if not waits_for_children and (
                session.claude_applied_effort != session.effort
                or claude_connection.outside_order(session.claude_connection, role)
            ):
                previous = session.previous_result() if session.terminal and not session.awaiting_auto_resume else None
                await self._resume_next_turn(session, prompt, **extra)
                return {"delivery": "reply_started", "previous_result": previous}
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
            if session.claude_connection == "payg" and (session.terminal or held_without_pending)
            else None
        )
        future: asyncio.Future[tuple[str, dict[str, Any] | None]] | None = None
        try:
            async with session.turn_control_lock:
                if not session.terminal and session.interrupt_requested:
                    raise result_projection.resend_after_wait("the active Claude turn is being interrupted")
                future = channel.send("prompt", prompt, payg=payg, **extra)
                receipt, previous_result = await future
                actual_delivery = cast(engine_types.ReplyDelivery | Literal["steered"], receipt)
        except BaseException as error:
            not_sent = future is None or (
                isinstance(error, SessionOwnerGoneError) and child_delivery is not None and child_delivery.outcome == "not_sent"
            )
            # 待機だけを打ち切った要求は所有タスクがまだ送りうるため、取り消しも所有タスクに任せる。  pyfltr: allow-comment
            if payg is not None and (future is None or not payg.owned or not future.cancelled()):
                payg.release_unbound()
            if not isinstance(error, SessionOwnerGoneError) or not retry or not not_sent:
                raise
            await self._resume_next_turn(session, prompt, child_delivery=child_delivery)
            return {"delivery": "reply_started", "previous_result": None}
        if payg is not None:
            payg.release_unbound()
        if actual_delivery in ("reply_started", "reply_failed", "reply_ambiguous"):
            return {"delivery": actual_delivery, "previous_result": previous_result}
        return {"delivery": actual_delivery}

    async def set_effort(self, session: SessionState, value: str) -> None:
        channel = self._channels.get(session.session_id)
        if channel is None:
            raise SessionOwnerGoneError("the Claude session owner task has ended")
        # 所有taskだけがSDKの制御リクエストを送る。進行中のturnは中断しない。
        delivery, _previous = await channel.send("effort", value)
        if delivery != "effort_applied":
            raise RuntimeError(f"Claude effort設定を確認できない: {delivery}")

    async def return_to_subscription(
        self,
        session: SessionState,
        prompt: str,
        *,
        child_delivery: ChildCompletionDelivery | None = None,
        finish_on_init_error: bool = True,
    ) -> engine_types.ReplyResult | engine_types.Steered:
        """APIへ移した会話を、次のturnの指示とともにサブスクリプションの新しい所有タスクで再開する。

        接続は所有タスクの起動時に決まるため、上限でAPIへ移した場合と同じ再開の処理で同じsession IDを続ける。
        再開に失敗した場合はAPIの接続と戻す時刻を元へ戻し、呼び出し元へ失敗を伝える。
        """
        previous_result = session.previous_result() if session.terminal and not session.awaiting_auto_resume else None
        saved = (session.claude_connection, session.claude_api_env_file, session.claude_subscription_retry_at)
        session.claude_connection = "subscription"
        session.claude_api_env_file = None
        session.claude_subscription_retry_at = None
        session.claude_connection_failures.pop("subscription", None)
        session.claude_connection_failure_details.pop("subscription", None)
        _LOG.info("claude_subscription_return session_id=%s", session.session_id)
        try:
            await self._resume_next_turn(
                session, prompt, child_delivery=child_delivery, finish_on_init_error=finish_on_init_error
            )
        except BaseException:
            session.claude_connection, session.claude_api_env_file, session.claude_subscription_retry_at = saved
            raise
        return {"delivery": "reply_started", "previous_result": previous_result}

    async def leave_empty_credits(
        self,
        session: SessionState,
        prompt: str,
        *,
        child_delivery: ChildCompletionDelivery | None = None,
        finish_on_init_error: bool = True,
    ) -> engine_types.ReplyResult:
        """残高のない`credits`を離れ、`resume`が選ぶ次の接続で同じ会話を続ける。  pyfltr: allow-comment"""
        previous = session.previous_result() if session.terminal and not session.awaiting_auto_resume else None
        await self._resume_next_turn(session, prompt, child_delivery=child_delivery, finish_on_init_error=finish_on_init_error)
        return {"delivery": "reply_started", "previous_result": previous}

    async def connection_change(self, session: SessionState) -> tuple[Callable[..., Awaitable[object]], str] | None:
        """次のturnで今の接続を離れるべきなら、次の接続で再開する処理と理由を返す。  pyfltr: allow-comment"""
        if connection_limit.current() is not None:
            return None
        if await run_file_operation(_returns_to_subscription, session):
            return self.return_to_subscription, "サブスクリプションの利用枠が戻った"
        if await run_file_operation(_leaves_empty_credits, session):
            return self.leave_empty_credits, "特典クレジットの残高不足が分かった"
        return None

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
        except Exception:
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
        # 制御リクエストの受理とCLIの終了は別の事象である。所有タスクの後始末でCLIと子孫を回収してから停止を公開する。
        await self._stop_owned_task(session.session_id)
        if session.pending_result is not None:
            resume_waits.finalize_pending_result(session, touch=False)
        resume_waits.clear_usage_limit_wait(session)
        session.api_error = None
        self._finalize_turn(session, {"status": "interrupted", "agent_message": session.agent_message, "error": session.error})
        await self._notify_waiters()
