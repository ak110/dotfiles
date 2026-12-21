"""Codex会話の開始と再開。"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
import typing
from typing import Any

from agent_toolkit._agents_server import (
    codex_auto_reset,
    codex_providers,
    codex_resume_state,
    codex_types,
    connection_kind,
    session_identity,
    shared_roots,
)
from agent_toolkit._agents_server import state as shared_state
from agent_toolkit._agents_server.codex_instructions import (
    _current_service_tier,
    _send_with_service_tier,
    codex_instruction_fields,
)
from agent_toolkit._agents_server.codex_protocol import (
    AppServerError,
    JsonRpcResponseError,
    StartCandidateUnavailable,
    _client_pid,
)
from agent_toolkit._agents_server.codex_rpc import JsonRpcProcess
from agent_toolkit._agents_server.delivery_records import before_send_error
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.input_validation import validate_cwd, validate_model_effort, validate_prompt
from agent_toolkit._agents_server.session_errors import SessionInitializationTimeoutError
from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate, ResumePrompt, SessionState, initialize_turn
from agent_toolkit._atk import codex_connection, config_resolution
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk.usage_limit_policy import should_wait
from agent_toolkit._common import connection_limit, display_time, startup_features, usage_observation, usage_settings

if typing.TYPE_CHECKING:
    from agent_toolkit._agents_server.codex_manager_contract import CodexManager

_LOG = logging.getLogger("agent-toolkit.agents-server.codex")
_RECOVERY_OBSERVATION_MAX_AGE = 60.0


def _quota_origin(
    client: JsonRpcProcess, provider: str | None, resets_at: int | None, limit_type: str | None
) -> codex_types.CurrentQuotaOrigin | None:
    binding = getattr(client, "quota_binding", None)
    if (
        limit_type not in ("seven_day", "five_hour")
        or not provider
        or resets_at is None
        or binding is None
        or not binding.weekly_id
    ):
        return None
    if binding.completed.generation != client.quota_generation:
        return None
    return {
        "provider": provider,
        "account": binding.account,
        "contract": binding.contract,
        "weekly_id": binding.weekly_id,
        "resets_at": resets_at,
        "observed_at": binding.completed.observed_at,
        "limit_type": limit_type,
    }


def _same_recovered_quota(origin: codex_types.QuotaOrigin, latest: codex_types.QuotaOrigin) -> bool:
    if any(origin[key] != latest[key] for key in ("provider", "account", "contract", "weekly_id")):
        return False
    old_reset, new_reset = origin["resets_at"], latest["resets_at"]
    observed = latest["observed_at"]
    return observed > origin["observed_at"] and codex_providers.same_or_next_window(old_reset, new_reset, observed)


def _observed_quota_recovered(origin: codex_types.QuotaOrigin, now: float) -> bool:
    account, contract, weekly_id = (origin[key] for key in ("account", "contract", "weekly_id"))
    short_id = "codex:primary" if weekly_id == "codex:secondary" else "codex:secondary"
    windows, metadata = usage_observation.read_codex_quota(
        account, contract, (weekly_id, short_id), context=f"{usage_settings.context_id()}:codex"
    )
    weekly, short = windows.get(weekly_id), windows.get(short_id)
    if weekly is None or short is None or weekly.duration_seconds != 604800 or short.duration_seconds != 18000:
        return False
    if weekly.observed_at != short.observed_at or not 0 <= now - weekly.observed_at <= _RECOVERY_OBSERVATION_MAX_AGE:
        return False
    if not all(codex_providers.recovered_window(window.used_percent, window.resets_at, now) for window in (weekly, short)):
        return False
    metadata_at = metadata.get("observed_at")
    if (
        metadata.get("ordinaryUsageAllowed") is not True
        or metadata.get("spendControlReached") is True
        or (metadata.get("account"), metadata.get("contract")) != (account, contract)
        or not isinstance(metadata_at, (int, float))
        or metadata_at != weekly.observed_at
    ):
        return False
    window = short if origin.get("limit_type") == "five_hour" else weekly
    return window.resets_at is not None and _same_recovered_quota(
        origin, {**origin, "resets_at": window.resets_at, "observed_at": window.observed_at}
    )


class CodexQuotaUnavailable(StartCandidateUnavailable):
    def __init__(self, reason: str, next_action: str, origin: codex_types.CurrentQuotaOrigin | None) -> None:
        super().__init__(reason, next_action=next_action)
        self.origin = origin


class CodexStartMixin:
    """Codex会話の開始と再開。

    AppServerManagerへ合成して使うため、各メソッドでは合成後の共有状態と他の責務を参照する。
    """

    def session_quota_origin(self: CodexManager, session: SessionState) -> codex_types.CurrentQuotaOrigin | None:
        client = self._owned_client(session)
        window = session.error.get("usageLimit") if isinstance(session.error, dict) else None
        if client is None or not isinstance(window, dict) or window.get("type") not in ("seven_day", "five_hour"):
            return None
        raw = window.get("resetsAt")
        if not isinstance(raw, str):
            return None
        try:
            resets_at = int(usage_settings.deadline(raw))
        except ValueError, OverflowError:
            return None
        return _quota_origin(client, session.codex_subscription_provider, resets_at, window["type"])

    async def recovered_quota(
        self: CodexManager, origin: codex_types.QuotaOrigin, cwd: str, launch_kind: LaunchKind, model_type: str
    ) -> bool:
        if not codex_providers.has_provider_configuration():
            return False
        try:
            role = codex_connection.role_of(model_type)
            same_provider = next(iter(codex_connection.provider_entries(role)), None) == ("subscription", origin["provider"])
            async with asyncio.timeout(10), contextlib.AsyncExitStack() as resources:
                client = None
                if same_provider:
                    for identifier, active in self._clients.items():
                        session = self.sessions.get(identifier)
                        binding = getattr(active, "quota_binding", None)
                        if (
                            session is not None
                            and session.cwd == cwd
                            and session.codex_model_provider == origin["provider"]
                            and binding is not None
                            and binding.completed.generation == active.quota_generation
                            and (binding.account, binding.contract, binding.weekly_id)
                            == (origin["account"], origin["contract"], origin["weekly_id"])
                        ):
                            client = active
                            break
                    if client is not None:
                        generation = client.quota_generation
                        if (
                            await run_file_operation(_observed_quota_recovered, origin, time.time())
                            and generation == client.quota_generation
                        ):
                            return True
                if client is None:
                    client = await self._ensure_client(launch_kind)
                    resources.push_async_callback(self._discard_client, client)
                selection = await codex_providers.select(client.request, cwd, role=role, client=client, recovery_windows=True)
                limit_type = origin.get("limit_type", "seven_day")
                resets_at = selection.short_resets_at if limit_type == "five_hour" else selection.weekly_resets_at
                latest = _quota_origin(client, selection.primary, resets_at, limit_type)
                return selection.ordinary_windows_clear and latest is not None and _same_recovered_quota(origin, latest)
        except OSError, RuntimeError, ValueError, KeyError, TypeError:
            return False

    async def start(
        self: CodexManager,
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
        validate_prompt(prompt)
        validate_cwd(cwd)
        validate_model_effort(model, effort)
        async with contextlib.AsyncExitStack() as resources:
            client = await self._ensure_client(launch_kind, prompt)
            resources.push_async_callback(self._discard_client, client)
            thread_response, selection, attempted, owner_session_id, writer_session_id = await self._start_thread(
                client, cwd, model, launch_kind, role=codex_connection.role_of(model_type), stage=model_type, effort=effort
            )
            session_id = thread_response["thread"]["id"]
            await session_identity.validate_identity(self._validate_session_id, session_id, None)
            if owner_session_id is not None and writer_session_id is not None:
                await run_file_operation(shared_roots.write_host_alias, owner_session_id, writer_session_id, session_id)
            self._clients[session_id] = client
            self._unassigned_clients.pop(id(client), None)
            resources.pop_all()
        if writer_session_id is not None:
            self._writer_session_ids[session_id] = writer_session_id
        session = SessionState(
            session_id=session_id,
            cwd=cwd,
            model_type=model_type,
            launch_kind=launch_kind,
            excluded_candidates=excluded_candidates,
            model=model,
            effort=effort,
            engine="codex",
            turn_seq=1,
            publish_registry=self._publish_registry,
            prompt=request_prompt if request_prompt is not None else prompt,
            result_contract_recovery_consumed=result_contract_recovery_consumed,
            codex_model_provider=(thread_response.get("modelProvider") or selection.primary) if selection else None,
            codex_subscription_provider=selection.primary if selection is not None and selection.subscription else None,
            codex_state_provider=thread_response.get("modelProvider") or (selection.primary if selection else None),
            codex_attempted_provider_ids=attempted,
        )
        await connection_kind.confirm_codex(session, client.request)
        self.sessions[session_id] = session
        await session.attach_executor_async(_client_pid(client))
        initialize_turn(session)
        session.status = "starting"
        session.touch()
        try:
            if selection is None:
                await self._reset_before_reply(session, client)
            if selection is None or selection.auth is None:
                await self._start_turn(session, prompt, client)
            else:
                await self._start_turn(
                    session,
                    prompt,
                    client,
                    auth=selection.auth,
                    quota_workspace=selection.quota_workspace,
                    auth_observed_at=selection.auth_observed_at,
                )
        except Exception as exc:  # noqa: BLE001  # 起動失敗をsessionの状態へ記録する
            if self._turn_start_response_is_ambiguous(session, exc):
                await self._mark_turn_start_ambiguous(session, exc, client)
            else:
                await self._mark_failed(session, exc)
            await session.drain_registration()
            return session
        await session.drain_registration()
        return session

    async def _start_thread(
        self: CodexManager,
        client: JsonRpcProcess,
        cwd: str,
        model: str | None,
        launch_kind: LaunchKind,
        *,
        role: config_resolution.ConnectionRole = "delegate",
        stage: str | None = None,
        effort: str | None = None,
    ) -> tuple[codex_types.StartedThread, codex_providers.ProviderSelection | None, set[str], str | None, str | None]:
        start_params: codex_types.StartParams = {
            "cwd": cwd,
            # Codexが承認を要すると判定するコマンドは拒否され、PermissionRequest hookは呼ばれない。
            # 委譲先の標準手順は承認を要しない操作で構成し、ホストの権限制約を維持する。
            "approvalPolicy": "never",
            "sandbox": "danger-full-access",
        }
        if model is not None:
            start_params["model"] = model
        profile = startup_features.effective(launch_kind)
        config, owner_session_id, writer_session_id = self._thread_config(lightweight=profile == "lightweight", client=client)
        if launch_kind == "explore" and profile == "lightweight":
            config = await run_file_operation(self._explore_config, config)
        params: dict[str, Any] = {**start_params, "config": config}
        if profile != "full":
            params = startup_features.codex_thread_config(params)
        params.update(await run_file_operation(codex_instruction_fields, launch_kind))
        attempted: set[str] = set()
        try:
            async with asyncio.timeout(shared_state.SESSION_INITIALIZATION_TIMEOUT):
                selection = None
                if codex_providers.has_provider_configuration():
                    selection = await codex_providers.select(
                        client.request, cwd, role=role, client=client, project_allocation=True
                    )
                    if not codex_providers.has_provider_configuration():
                        selection = None
                thread_response = None
                if (
                    selection is not None
                    and selection.subscription
                    and selection.ordinary_usage_allowed is False
                    and selection.usage_limit_type != "five_hour"
                    and await run_file_operation(codex_auto_reset.enabled)
                ):
                    reset = await codex_auto_reset.reset_with_client(client)
                    if reset.recovered:
                        selection = dataclasses.replace(
                            selection, ordinary_usage_allowed=True, usage_limit_type=None, usage_limit_resets_at=None
                        )
                    else:
                        _LOG.info("Codex起動前の自動リセットで回復を確認できない: %s", reset.diagnostic)
                if selection is not None and (selection.primary or selection.candidates):
                    order = (selection.primary, *selection.candidates)
                    failures: list[str] = []
                    if (
                        selection.subscription
                        and selection.ordinary_usage_allowed is False
                        and not should_wait("codex", selection.usage_limit_type)
                    ):
                        order = selection.candidates
                        resets = display_time.format_display_time(selection.usage_limit_resets_at)
                        skipped = (
                            "サブスクリプションが利用上限で通常利用できない"
                            f"（ordinaryUsageAllowed=false、上限種別={selection.usage_limit_type or '不明'}、"
                            f"解除予定={resets}）。"
                            f"期間配分の上限の方針（wait={_atk_config.limit_policy('codex').wait}）"
                            "はこの上限の解除を待たない"
                        )
                        if not order:
                            # 利用上限は時間の経過で解除され、接続先の設定や認証の欠陥を示さない。
                            # 候補の不成立として返し、同じ起動要求の次の候補へ進める。
                            raise CodexQuotaUnavailable(
                                f"Codexの接続を開始していない（provider={selection.primary}）: {skipped}。"
                                "他に利用可能なCodex接続先が無い",
                                (
                                    f"解除予定={resets}まで待って同じ工程名で再試行するか、工程別設定へ他の接続先を加える。"
                                    if resets != "不明"
                                    else "解除時刻は不明のため利用上限の回復を待って同じ工程名で再試行するか、"
                                    "工程別設定へ他の接続先を加える。"
                                ),
                                _quota_origin(
                                    client, selection.primary, selection.usage_limit_resets_at, selection.usage_limit_type
                                ),
                            )
                        failures.append(f"{selection.primary}: 試していない。{skipped}")
                    for candidate in order:
                        attempted.add(candidate)
                        try:
                            tier = await _current_service_tier(
                                client.request,
                                cwd,
                                provider=candidate,
                                auth=selection.auth,
                                quota_workspace=selection.quota_workspace,
                                auth_observed_at=selection.auth_observed_at,
                                subscription=(selection.subscription if candidate == selection.primary else False),
                                stage=stage,
                                effort=effort,
                                model=model,
                            )
                            thread_response = await _send_with_service_tier(
                                client,
                                "thread/start",
                                {**params, "modelProvider": candidate},
                                tier,
                                provider=candidate,
                                record_start=True,
                            )
                        except JsonRpcResponseError as exc:
                            detail, logged = exc.diagnostic()
                            _LOG.info("Codex接続先の開始が拒否されました: provider=%s %s", candidate, logged)

                            if candidate == selection.primary and selection.subscription:
                                raise
                            failures.append(f"{candidate}: {detail}")
                            continue
                        if thread_response.get("modelProvider") != candidate:
                            raise AppServerError("thread/start did not confirm the requested connection")
                        break
                    if thread_response is None:
                        raise AppServerError("Codex connection candidates were rejected: " + "; ".join(failures))
                else:
                    # 接続を登録していない場合も、設定ファイルの別の課金先を暗黙には使わない。  pyfltr: allow-comment
                    params["modelProvider"] = codex_connection.SUBSCRIPTION_PROVIDER
                    tier = await _current_service_tier(
                        client.request, cwd, subscription=None, stage=stage, model=model, effort=effort
                    )
                    thread_response = await _send_with_service_tier(
                        client, "thread/start", params, tier, provider=None, record_start=True
                    )
                    if (
                        thread_response.get("modelProvider", codex_connection.SUBSCRIPTION_PROVIDER)
                        != codex_connection.SUBSCRIPTION_PROVIDER
                    ):
                        raise AppServerError("thread/start did not confirm the subscription provider")
        except codex_providers.NoAvailableProvider as exc:
            raise StartCandidateUnavailable(str(exc), scope="launch_engine") from exc
        except TimeoutError as exc:
            diagnostic_method = getattr(client, "initialization_diagnostic", None)
            diagnostic = (
                diagnostic_method()
                if callable(diagnostic_method)
                else {"stage": "thread_start_response_wait", "pid": "unavailable"}
            )
            _LOG.error("Codex thread/start初期化timeout: diagnostic=%s", diagnostic)
            raise SessionInitializationTimeoutError(
                f"Codex thread/start did not return within {shared_state.SESSION_INITIALIZATION_TIMEOUT:.0f}s: "
                f"cwd={cwd}, launch_kind={launch_kind}; diagnostic={diagnostic}"
            ) from exc
        thread = thread_response.get("thread")
        if not isinstance(thread, dict) or not isinstance(thread.get("id"), str) or not thread["id"]:
            raise AppServerError("thread/start returned no thread.id")
        return (
            typing.cast(codex_types.StartedThread, thread_response),
            selection,
            attempted,
            owner_session_id,
            writer_session_id,
        )

    async def resume(
        self: CodexManager,
        session_id: str,
        prompt: ResumePrompt,
        cwd: str,
        model: str | None = None,
        effort: str | None = None,
        *,
        model_type: str | None = None,
        launch_kind: LaunchKind = "delegate",
        excluded_candidates: frozenset[ModelCandidate] = frozenset(),
        request_prompt: str | None = None,
        result_contract_recovery_consumed: bool = False,
        turn_seq: int = 0,
        fast_mode: bool | None = None,
        model_provider: str | None = None,
        subscription_provider: str | None = None,
        state_provider: str | None = None,
        handoff_prompt: str = "",
    ) -> SessionState:
        validate_cwd(cwd)
        validate_model_effort(model, effort)
        if limit := connection_limit.current():
            kind = codex_connection.recorded_explicit_kind(model_provider, subscription_provider)
            limit.require_match("codex", kind)
        try:
            client = await self._acquire_owned_client(session_id, launch_kind, handoff_prompt)
        except Exception as exc:
            prompt.before_send_error = before_send_error("acquire_client", exc)
            raise
        session = SessionState(
            session_id=session_id,
            cwd=cwd,
            model_type=model_type,
            launch_kind=launch_kind,
            excluded_candidates=excluded_candidates,
            model=model,
            effort=effort,
            engine="codex",
            turn_seq=turn_seq + 1,
            fast_mode=fast_mode,
            publish_registry=self._publish_registry,
            prompt=request_prompt if request_prompt is not None else prompt if isinstance(prompt, str) else handoff_prompt,
            result_contract_recovery_consumed=result_contract_recovery_consumed,
            codex_model_provider=model_provider,
            codex_subscription_provider=subscription_provider,
            codex_state_provider=state_provider,
            context_deliveries=prompt.deliveries,
        )
        self.sessions[session_id] = session
        await session.attach_executor_async(_client_pid(client))
        initialize_turn(session)
        try:
            client, writer_session_id = await self._resume_thread_reconnecting(session, client, handoff_prompt)
            await connection_kind.confirm_codex(session, client.request)
            if writer_session_id is not None:
                self._writer_session_ids[session.session_id] = writer_session_id

            async def start_resumed_turn(value: str) -> None:
                await self._start_turn(session, value, client)

            await prompt.deliver(start_resumed_turn)
        except asyncio.CancelledError as exc:
            if session.codex_start_requested and not session.turn_id and not session.turn_completed:
                prompt.record_delivery("reply_ambiguous")
                await self._mark_turn_start_ambiguous(session, exc, client)
            else:
                await self._cancel_resume(session)
        except codex_resume_state.IncompatibleResumeError as exc:
            prompt.record_delivery("reply_failed")
            await self._mark_incompatible_resume(session, exc)
        except Exception as exc:  # noqa: BLE001  # 送信失敗をsessionの状態へ記録する
            if self._turn_start_response_is_ambiguous(session, exc):
                prompt.record_delivery("reply_ambiguous")
                await self._mark_turn_start_ambiguous(session, exc, client)
            else:
                prompt.record_delivery("reply_failed")
                if not session.codex_start_requested:
                    prompt.before_send_error = before_send_error("thread/resume", exc)
                await self._mark_failed(session, exc, followup=True)
        await session.drain_registration()
        return session

    async def _cancel_resume(self: CodexManager, session: SessionState) -> None:
        if not session.turn_start_sent:
            session.status = "interrupted"
            session.record_turn_completed()
            session.interrupt_requested = False
            session.touch()
            await self._notify_waiters()
            return

        if not session.turn_id and not session.turn_completed:
            async with self._condition:
                await self._condition.wait_for(lambda: bool(session.turn_id) or session.turn_completed)
        if session.turn_completed:
            return

        session.interrupt_requested = True
        session.touch()
        await self._notify_waiters()
        await self.interrupt(session)
        async with self._condition:
            await self._condition.wait_for(lambda: session.turn_completed)
