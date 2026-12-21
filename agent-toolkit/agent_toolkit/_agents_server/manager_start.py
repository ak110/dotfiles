from __future__ import annotations

import asyncio
import datetime
import functools
import json
import logging
import pathlib
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal, cast

from agent_toolkit._agents_server import (
    admission,
    advice_request,
    api_credits,
    backends,
    codex_weekly_reserve,
    configured_model,
    engine_availability,
    gemini,
    handoff_next_action,
    launch_models,
    launch_prompts,
    launch_requests,
    managed_interrupt,
    manager_start_lifecycle,
    manager_types,
    plugin_root,
    result_contract,
    service_turns,
    session_identity,
    state,
    unstarted_switch,
)
from agent_toolkit._agents_server.context_deliveries import ContextDeliveries
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.input_validation import (
    validate_cwd,
    validate_model_effort,
    validate_prompt,
)
from agent_toolkit._agents_server.launch_requests import (
    MODEL_TYPE_NEXT_ACTION,
    wrap_delivery_body,
)
from agent_toolkit._agents_server.manager_start_lifecycle import (
    CLAUDE_QUOTA_OVERRIDE,
    HANDOFF_CANDIDATE,
    HANDOFF_FINISH,
    HANDOFF_RESERVE,
    PAYG_ONLY_ENGINES,
    START_RESOURCE_GUARD,
    _confirm_prelaunch_failure,
    _finish_unstarted_handoff,
    check_model_override,
)
from agent_toolkit._agents_server.plugin_root import SERVER_PLUGIN_ROOT
from agent_toolkit._agents_server.responses import excluded_candidate_payload
from agent_toolkit._agents_server.session_errors import (
    CALLER_EXCLUDED_REASON,
    ActionableRuntimeError,
    CandidatesQuotaExhausted,
    SessionInitializationTimeoutError,
    attach_start_failure,
    confirm_before_creation,
    mark_start_not_created,
    start_not_created_evidence,
)
from agent_toolkit._agents_server.session_state import StartRequest
from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate, SessionState
from agent_toolkit._atk import antigravity_usage as _antigravity_usage
from agent_toolkit._atk import candidate_exclusions, payg_launch
from agent_toolkit._atk import claude_connection as _claude_connection
from agent_toolkit._atk import claude_usage_refresh as _claude_usage_refresh
from agent_toolkit._atk import config_resolution as _config_resolution
from agent_toolkit._atk import config_settings as _config_settings
from agent_toolkit._atk import launch_refresh as _launch_refresh
from agent_toolkit._common import (
    antigravity_cli,
    claude_quota_guard,
    connection_limit,
    runtime_environment,
    session_launchers,
    startup_documents,
    startup_features,
    task_documents,
    unavailable_candidates,
)
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.plugin_roots import PluginRootError
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._agents_server.codex_protocol import ResourceReleaseError
lazy from agent_toolkit._agents_server.codex_start import CodexQuotaUnavailable

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")

__all__ = [
    "CLAUDE_QUOTA_OVERRIDE",
    "HANDOFF_CANDIDATE",
    "HANDOFF_FINISH",
    "HANDOFF_RESERVE",
    "PAYG_ONLY_ENGINES",
    "START_RESOURCE_GUARD",
    "ManagerStart",
    "_finish_unstarted_handoff",
    "check_model_override",
]


def _fetch_claude_quota(role: str) -> None:
    if connection_limit.current() == ("claude", "subscription"):
        selected = _claude_connection.configured_connection("subscription")
    else:
        selected = next(
            item
            for item in _claude_connection.candidates(role, payg_mode="exclude").connections
            if item.kind in {"subscription", "inherit"}
        )
    _claude_usage_refresh.refresh_claude(selected, None)


def _refresh_claude_quota(role: str) -> bool:
    return _launch_refresh.refresh_for_launch("claude", lambda: _fetch_claude_quota(role))


def check_antigravity_quota(model: str | None, recorded: str | None = None) -> bool:
    """サブスクリプションで起動する候補の枯渇を観測と除外の記録（`recorded`）で判定する。  pyfltr: allow-comment

    尽きていれば、特典の経路で起動できる候補はTrueを返し、他の候補は観測の解除の時刻まで外す。
    記録だけの枯渇は候補の解決が外す（`_recorded_exclusions`）ため、ここでは外さない。
    """
    if _config_resolution.agy_payment(model) != "subscription":
        return False
    now = datetime.datetime.now(datetime.UTC)
    resets_at = _antigravity_usage.antigravity_exhausted_until(model, now=now.timestamp())
    credits = _config_resolution.agy_credits_ready(model)
    if resets_at is None:
        return credits and recorded is not None and candidate_exclusions.quota_exclusion("agy", recorded)
    if credits:
        return True
    until = datetime.datetime.fromtimestamp(resets_at, datetime.UTC)
    raise backends.StartCandidateUnavailable(antigravity_cli.describe_quota("観測残量0%", until), retain_until=until)


def _check_agy_candidate(model_type: str, launch_kind: LaunchKind, candidate: ModelCandidate) -> bool:
    recorded = unavailable_candidates.load_unavailable_candidates(
        model_type, launch_kind, now=datetime.datetime.now(datetime.UTC)
    ).get(candidate)
    return check_antigravity_quota(candidate[1], recorded)


def _clear_started_candidate(
    model_type: str, launch_kind: LaunchKind, candidate: ModelCandidate, connection: str | None
) -> None:
    """起動できた候補の除外の記録を消す。特典で起動した時は、サブスクリプションの枯渇の記録を残す。  pyfltr: allow-comment"""
    now = datetime.datetime.now(datetime.UTC)
    if connection == "credits":
        recorded = unavailable_candidates.load_unavailable_candidates(model_type, launch_kind, now=now).get(candidate)
        if recorded is not None and candidate_exclusions.quota_exclusion(candidate[0], recorded):
            return
    unavailable_candidates.clear_unavailable_candidate(model_type, launch_kind, candidate, now=now)


def quota_new_work(launcher: str | None) -> bool:
    """この起動がprocess-loopの新しい作業か。  pyfltr: allow-comment

    起動元をたどるとスーパーバイザーに着き、仕上げの起動でない時に真を返す。

    仕上げの起動は、後任と`claude_quota_override`を渡した起動（`FINISHING_LAUNCH`・`CLAUDE_QUOTA_OVERRIDE`）である。
    `CLAUDE_QUOTA_NEW_WORK`の指定があればそれを使う。
    """
    specified = manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.get()
    if specified is not None:
        return specified
    if manager_start_lifecycle.FINISHING_LAUNCH.get() or (CLAUDE_QUOTA_OVERRIDE.get() or "").strip():
        return False
    return managed_interrupt.under_supervisor(launcher)


def check_claude_subscription_quota(model_type: str, *, new_work: bool) -> None:
    role = "cli" if model_type == "cli" else "orchestrate" if model_type == "orchestrate" else "delegate"
    block = configured_model.claude_quota_block(
        new_work=new_work, model_type=model_type, refresh=lambda: _refresh_claude_quota(role)
    )
    if block is None:
        return
    window, prediction, decision = block
    now = datetime.datetime.now(datetime.UTC)
    released_at = claude_quota_guard.released_at(window, now=now.timestamp()) if decision.reason == "pace" else None
    try:
        claude_quota_guard.record_quota_block(now.timestamp(), released_at)
    except OSError, ValueError:
        _LOG.warning("claude_quota_block_record_failed", exc_info=True)
    raise backends.StartCandidateUnavailable(
        claude_quota_guard.format_block_reason(window, prediction, decision),
        next_action=(
            "上限に達しているため、別エンジン候補かリセット後へ回す。"
            if decision.reason == "reached"
            else "使用率が前回のリセットからの経過の割合を超え、Claudeの従量課金の週予算もないため、"
            "process-loopの新しい作業のClaudeでの起動を後回しにした。工程の次の候補（Codex・agy）があればそちらで起動する。"
            "着手済みの作業を仕上げる起動（止めると使った枠と時間が無駄になる起動）なら、ユーザーに尋ねずに"
            '`start`へ`claude_quota_override="<理由>"`を渡して再実行する。新しい作業は経過の割合が使用率に並ぶまで待つか、'
            "急ぎの不良なら`agent-toolkit:delegate/SKILL.md`「利用枠の配分」に従って次回リセットまで保護を外す。"
        ),
        scope="launch_engine",
        retain_until=None if released_at is None else datetime.datetime.fromtimestamp(released_at, datetime.UTC),
    )


def check_claude_quota(model_type: str, *, new_work: bool) -> None:
    if _config_resolution.PAYG_MODE.get() == "only":
        return
    role = "cli" if model_type == "cli" else "orchestrate" if model_type == "orchestrate" else "delegate"
    limit = connection_limit.current()
    if limit is not None and limit.kind != "subscription":
        return
    if limit is None and _claude_connection.managed():
        available = _claude_connection.candidates(role).connections
        if role == "delegate" and available and available[0].kind == "credits":
            available = api_credits.order(
                available, lambda connection: connection.kind, engine="claude", guard_credit_file=available[0].api_env_file
            )
        if not available or available[0].kind != "subscription":
            return
    check_claude_subscription_quota(model_type, new_work=new_work)


def _payg_pass_candidates(candidates: list[ModelCandidate], model_type: str) -> list[ModelCandidate]:
    engines = {engine for engine in {candidate[0] for candidate in candidates} if payg_launch.available(engine, model_type)}
    return [candidate for candidate in candidates if candidate[0] in engines]


class _CreationProgress:
    """委譲先を作りうる段階へ進んだかを、候補の試行から起動の呼出元へ渡す。  pyfltr: allow-comment"""

    def __init__(self) -> None:
        self.possible = False


class ManagerStart(manager_start_lifecycle.ManagerStartLifecycle):
    async def start(
        self,
        model_type: str,
        prompt: str,
        cwd: str,
        *,
        launch_kind: LaunchKind = "delegate",
        label: str | None = None,
        excluded_candidates: Mapping[ModelCandidate, str] | None = None,
        startup_document: pathlib.Path | None = None,
        startup_inputs: Mapping[str, str] | None = None,
        explicit_role_model: bool = False,
    ) -> manager_types.Started:
        launch_requests.validate_start_label(label)
        return await self._start_with_admission(
            model_type,
            prompt,
            cwd,
            launch_kind=launch_kind,
            label=label,
            excluded_candidates=excluded_candidates,
            startup_document=startup_document,
            startup_inputs=startup_inputs,
            explicit_role_model=explicit_role_model,
        )

    async def switch_unstarted_candidate(self, session: SessionState) -> bool:
        return await unstarted_switch.switch(self, session)

    async def _start_with_admission(
        self,
        model_type: str,
        prompt: str,
        cwd: str,
        *,
        launch_kind: LaunchKind,
        label: str | None,
        excluded_candidates: Mapping[ModelCandidate, str] | None = None,
        last_candidate: ModelCandidate | None = None,
        startup_document: pathlib.Path | None = None,
        startup_inputs: Mapping[str, str] | None = None,
        explicit_role_model: bool = False,
        task_role: str | None = None,
    ) -> manager_types.Started:
        observation = session_launchers.START_OBSERVATION.get()
        if observation is not None:
            in_flight = self._in_flight_starts.get(observation)
            if in_flight is not None:
                return (await asyncio.shield(in_flight)).copy()
            existing = self._existing_start_observation_response(observation)
            if existing is not None:
                return existing
            future: asyncio.Future[manager_types.Started] = asyncio.get_running_loop().create_future()
            future.add_done_callback(lambda item: item.exception() if not item.cancelled() else None)
            self._in_flight_starts[observation] = future
        else:
            future = None
        try:
            async with _confirm_prelaunch_failure():
                with confirm_before_creation("start_inputs"):
                    validate_prompt(prompt)
                    validate_cwd(cwd)
                with confirm_before_creation("launch_admission"):
                    ticket = await admission.acquire(
                        await run_file_operation(self.launcher_session_id),
                        state_root=self._state_root(),
                        model_type=model_type,
                    )
            creation = _CreationProgress()
            try:
                retry_after_override = True
                while True:
                    response = await self._start_admitted(
                        model_type,
                        prompt,
                        cwd,
                        launch_kind=launch_kind,
                        label=label,
                        excluded_candidates=excluded_candidates,
                        last_candidate=last_candidate,
                        startup_document=startup_document,
                        startup_inputs=startup_inputs,
                        explicit_role_model=explicit_role_model,
                        task_role=task_role,
                        retry_after_override=retry_after_override,
                        creation=creation,
                    )
                    if response is not None:
                        break
                    retry_after_override = False
            except Exception as error:
                # 委譲先を作りうる段階の前に抜けた例外へ、作成前の失敗の印を付ける。  pyfltr: allow-comment
                if not creation.possible and start_not_created_evidence(error) is None:
                    mark_start_not_created(error, "candidate_preparation")
                raise
            finally:
                ticket.release()
            if fields := ticket.response_fields():
                response["admission_wait_seconds"] = fields["admission_wait_seconds"]
                response["admission_limit"] = fields["admission_limit"]
        except BaseException as error:
            if future is not None and not future.done():
                future.set_exception(error)
            raise
        else:
            if observation is not None and future is not None:
                self._completed_start_responses.pop(observation, None)
                self._completed_start_responses[observation] = response.copy()
                if len(self._completed_start_responses) > 128:
                    oldest = next(iter(self._completed_start_responses))
                    self._completed_start_responses.pop(oldest, None)
                if not future.done():
                    future.set_result(response.copy())
            return response
        finally:
            if observation is not None and future is not None:
                self._in_flight_starts.pop(observation, None)

    def _existing_start_observation_response(self, observation: str) -> manager_types.Started | None:
        saved = self._completed_start_responses.get(observation)
        if saved is not None:
            response: manager_types.Started = saved.copy()
            session = self.sessions.get(response["session_id"])
            if session is not None:
                response["status"] = cast(manager_types.Status, session.status)
            return response
        for session in self.sessions.values():
            if session.start_observation == observation:
                observed: manager_types.Started = {
                    "session_id": session.session_id,
                    "status": cast(manager_types.Status, session.status),
                    "engine": session.engine,
                    "model_type": session.model_type,
                    "model": session.model,
                    "effort": session.effort,
                    "label": session.label,
                }
                if self._status_writer is not None:
                    observed["root_session_id"] = self._status_writer.root_session_id
                return observed
        return None

    async def _restart_after_credits_rejection(
        self,
        session: SessionState,
        start: Callable[[], Awaitable[SessionState]],
        check_subscription: Callable[[], Awaitable[bool]],
    ) -> SessionState:
        """特典の経路がモデル出力の前に残高不足（402）で失敗した候補を、サブスクリプションで起動し直す。  pyfltr: allow-comment

        `_restart_with_gemini_credits`の逆向きで、次の候補へ進む前に同じ候補を起動し、候補順の位置を保つ。
        402の観測で特典が外れた後の支払い区分がサブスクリプションでなければ、今どおり失敗として返す。
        サブスクリプションの枯渇が観測で分かれば、起動せずに候補を外して次の候補へ進ませる。
        """
        if session.gemini_connection != "credits":
            return session
        await self._await_start_outcome(session)
        if (
            session.current_turn_output_observed
            or session.status != "failed"
            or not gemini.payment_required(str(session.error or ""))
            or await run_file_operation(_config_resolution.agy_payment, session.model) != "subscription"
        ):
            return session
        try:
            if await check_subscription():
                return session
        except backends.StartCandidateUnavailable:
            await self._abandon_unavailable_session(session)
            raise
        _LOG.info("agy_credits_rejected session_id=%s retry=subscription", session.session_id)
        await self._abandon_unavailable_session(session)
        return await start()

    async def _restart_with_gemini_credits(
        self, session: SessionState, start: Callable[[], Awaitable[SessionState]]
    ) -> SessionState:
        """起動時の上限の通知でサブスクリプションの枯渇が分かった候補を、特典の経路で起動し直す。  pyfltr: allow-comment

        次の候補へ進む前に同じ候補を起動し、候補順の位置を保つ。

        特典で起動できない候補と、モデルが出力した後の失敗は、今どおり上限の失敗として返す。
        """
        if session.gemini_connection is not None or not await run_file_operation(
            _config_resolution.agy_credits_ready, session.model
        ):
            return session
        await self._await_start_outcome(session)
        reason = self._unavailable_reason(session)
        # 上限の通知は本文に残るがモデル出力に数えない。モデルが動いた後の失敗は起動し直さない。  pyfltr: allow-comment
        if reason is None or session.current_turn_output_observed or not candidate_exclusions.quota_exclusion("agy", reason):
            return session
        _LOG.info("agy_subscription_exhausted session_id=%s retry=credits", session.session_id)
        await self._abandon_unavailable_session(session)
        with _config_resolution.agy_subscription_exhausted():
            return await start()

    async def _observe_started_session(self, session: SessionState, registration_warnings: list[dict[str, str]]) -> None:
        gate = service_turns.current()
        if (
            gate is not None
            and session.turn_start_sent
            and not session.turn_start_ambiguous
            and not registration_warnings
            and HANDOFF_FINISH.get() is None
        ):
            await gate.observe_until_preparing(self._await_start_outcome(session))
        else:
            await self._await_start_outcome(session)

    @staticmethod
    def _startup_documents(
        role_document: pathlib.Path | None,
        inputs: Mapping[str, str] | None,
        engine: str,
        cwd: str,
    ) -> str:
        """起動の本文へ入れる資料を、候補のhostとcwdで解決する。

        役割の起動の失敗は、役割文書の配布元と対応付けて起動前に返す。役割文書のない起動は資料を入れない。
        """
        if role_document is None:
            return ""
        return plugin_root.SERVER_RUNTIME_CODE.check_role(
            "起動時資料の検査",
            role_document,
            lambda: startup_documents.compose(
                role_document,
                inputs or {},
                host=engine,
                project=cwd,
            ),
        )

    async def _start_admitted(
        self,
        model_type: str,
        prompt: str,
        cwd: str,
        *,
        launch_kind: LaunchKind = "delegate",
        label: str | None = None,
        excluded_candidates: Mapping[ModelCandidate, str] | None = None,
        last_candidate: ModelCandidate | None = None,
        startup_document: pathlib.Path | None = None,
        startup_inputs: Mapping[str, str] | None = None,
        explicit_role_model: bool = False,
        task_role: str | None = None,
        retry_after_override: bool,
        creation: _CreationProgress | None = None,
    ) -> manager_types.Started | None:
        """モデル設定の候補を先頭から試し、起動できたturnを返す。

        端末の設定候補が全滅し、同じ受付で配分を選び直す場合だけNoneを返す。  pyfltr: allow-comment

        `model_type`は工程別設定または直接指定された候補列を表す。

        起動直後にengineの可用性を理由として終了した候補とagyの失敗候補を
        除外集合へ加えて次候補へ進む。Claudeの依存読込失敗も型付きの候補不成立として扱う。
        engine共通能力の不成立は同じ要求内の同engine候補をすべて除外し、永続記録へ渡さない。
        Claude/Codexで候補を変えても結果が変わらない失敗は、そのまま委譲元へ返す。
        候補を除外して後続の候補で成立した場合は、除外した候補と除外の根拠を応答へ加える。
        """
        async with _confirm_prelaunch_failure():
            validate_prompt(prompt)
            await self._drain_diagnostics()
            validate_cwd(cwd)
            startup_features.effective(launch_kind)
            await launch_requests.check_plugin_commands(cwd)
            role_document = startup_document or task_documents.launched_task_document(prompt)
            explicit_model_spec = model_type not in _config_settings.MODEL_TYPES
            models = launch_models.LaunchModels(model_type, explicit_model_spec)
            candidates, excluded, preferred = await self._resolve_start_candidates(
                model_type,
                models=models,
                launch_kind=launch_kind,
                excluded_candidates=excluded_candidates,
            )
        recorded = {
            candidate: excluded[candidate]
            for candidate in candidates
            if candidate in excluded and candidate_exclusions.quota_exclusion(candidate[0], excluded[candidate])
        }
        unavailable_response: manager_types.StartFields | None = None
        unavailable_session: SessionState | None = None
        excluded_session_ids: dict[ModelCandidate, str] = {}
        excluded_resets: dict[ModelCandidate, datetime.datetime] = {}
        candidate_actions: dict[ModelCandidate, str] = {}
        preferred_codex_quota: dict[str, Any] | None = None
        uncertain_start = False
        creation = creation if creation is not None else _CreationProgress()
        display_label = label if label is not None else launch_kind
        result_guidance = result_contract.initial_result_guidance(launch_kind, role_document or task_role)
        async with _confirm_prelaunch_failure():
            parent_model = await run_file_operation(self.launcher_model) if launch_kind == "delegate" else None
            # 起動の時に決めて会話に残し、最初の応答より前の切り替えでも同じ判定を使う。  pyfltr: allow-comment
            new_work = await run_file_operation(lambda: quota_new_work(self.launcher_session_id()))
        type Passes = list[tuple[_config_resolution.PaygMode | Literal["recorded"], list[ModelCandidate]]]
        passes: Passes
        if connection_limit.current() is not None or model_type == "cli":
            passes = [("all", candidates)]
        else:
            payg_candidates = await run_file_operation(_payg_pass_candidates, candidates, model_type)
            # サブスクリプションで拒否済みのengineは、従量課金の巡だけで試す。  # pyfltr: allow-comment
            payg_only = {candidate for candidate in candidates if candidate[0] in PAYG_ONLY_ENGINES.get()}
            for candidate in payg_only:
                excluded[candidate] = CALLER_EXCLUDED_REASON
            regular = [candidate for candidate in candidates if candidate not in payg_only]
            passes = []
            passes.extend(
                await run_file_operation(
                    _config_resolution.payment_passes,
                    model_type,
                    [candidate for candidate in regular if candidate not in excluded],
                    payg_candidates,
                    not explicit_model_spec,
                )
            )
            retry = [candidate for candidate in regular if candidate in recorded]
            if retry:
                index = len(passes) - int(bool(passes and passes[-1][0] == "only"))
                passes.insert(index, ("recorded", retry))
        if last_candidate in candidates:
            others: Passes = [
                (mode, [candidate for candidate in batch if candidate != last_candidate]) for mode, batch in passes
            ]
            fallback: Passes = [
                (mode, [candidate for candidate in batch if candidate == last_candidate]) for mode, batch in passes
            ]
            passes = others + fallback
        passes = [(mode, batch) for mode, batch in passes if batch]
        # 接続の拒否で同じ候補の別の支払いを除外しない。記録だけで外した候補は再試行の巡に残す。  pyfltr: allow-comment
        regular_excluded = set(excluded) - set(recorded)
        metered_excluded: set[ModelCandidate] = set()
        unavailable_candidate: ModelCandidate | None = None

        async def release_unavailable(*, successor_started: bool = False) -> None:
            nonlocal unavailable_response, unavailable_session, unavailable_candidate
            if unavailable_session is not None and unavailable_candidate is not None:
                excluded_session_ids[unavailable_candidate] = unavailable_session.session_id
                try:
                    await self._abandon_unavailable_session(unavailable_session)
                except ResourceReleaseError as error:
                    if not successor_started:
                        raise
                    _LOG.warning(
                        "start_unavailable_release_failed session_id=%s successor_started=true error=%s",
                        unavailable_session.session_id,
                        error,
                    )
            unavailable_response, unavailable_session, unavailable_candidate = None, None, None

        for pass_index, (payg_mode, pass_candidates) in enumerate(passes):
            pass_excluded = metered_excluded if payg_mode == "only" else regular_excluded
            if payg_mode == "all":
                pass_excluded.update(recorded)
            mode = "exclude" if payg_mode == "recorded" else payg_mode
            async for candidate_index, original, candidate, scope in models.attempts(
                pass_candidates, mode, excluded, pass_excluded, self._backend
            ):
                choice = None if explicit_model_spec or connection_limit.current() is not None else (model_type, original)
                with _config_resolution.payg_mode_scope(mode, choice):
                    if candidate == last_candidate and uncertain_start:
                        continue
                    if original == preferred and original not in excluded:
                        preferred = candidate
                    has_more = candidate_index + 1 < len(pass_candidates) or pass_index + 1 < len(passes)
                    async with _confirm_prelaunch_failure(confirmed=not uncertain_start and unavailable_session is None):
                        engine, model, effort = candidate
                        backend_type = backends.backend_class(engine)
                        if backend_type is None:
                            raise ActionableError(
                                Check.MISTAKE.explain(f"unsupported engine: {engine}"), next_action=MODEL_TYPE_NEXT_ACTION
                            )
                        validate_model_effort(model, effort)

                        try:
                            resource_prefix = await run_file_operation(
                                launch_prompts.resource_prefix,
                                ContextDeliveries(),
                                "server",
                                SERVER_PLUGIN_ROOT,
                                engine,
                                cwd,
                                starting=True,
                                launch_kind=launch_kind,
                            )
                            initial_documents = await run_file_operation(
                                self._startup_documents, startup_document, startup_inputs, engine, cwd
                            )
                            initial_body = launch_requests.with_startup_documents(prompt, initial_documents)
                            delivery_body = resource_prefix.apply(wrap_delivery_body(initial_body + result_guidance))
                            if await run_file_operation(
                                advice_request.advice_request_eligible,
                                parent_model,
                                engine,
                                model,
                                model_type=model_type,
                                launch_kind=launch_kind,
                                startup_document=role_document,
                            ):
                                delivery_body += "\n\n" + launch_prompts.ADVICE_REQUEST_NOTICE
                        except PluginRootError as exc:
                            reason = str(exc)
                            engine_items = {item: reason for item in candidates if item[0] == engine}
                            excluded.update(engine_items)
                            regular_excluded.update(engine_items)
                            metered_excluded.update(engine_items)
                            _LOG.warning("startup_material_unavailable engine=%s reason=%s", engine, reason)
                            continue
                    earlier_creation_possible = creation.possible
                    try:
                        subscription_exhausted = False
                        if engine == "claude":
                            await run_file_operation(functools.partial(check_claude_quota, model_type, new_work=new_work))
                        elif engine == "codex":
                            await codex_weekly_reserve.check_start(model_type)
                        elif engine == "agy":
                            subscription_exhausted = await run_file_operation(
                                _check_agy_candidate, model_type, launch_kind, candidate
                            )
                        creation.possible = True
                        start_candidate = functools.partial(
                            self._start_until_initialized,
                            engine,
                            delivery_body,
                            cwd,
                            model,
                            effort,
                            model_type=model_type,
                            launch_kind=launch_kind,
                            excluded_candidates=frozenset(item for item in excluded if item != candidate),
                            request_prompt=prompt,
                        )
                        with _config_resolution.agy_subscription_exhausted(subscription_exhausted):
                            session = await start_candidate()
                        if engine == "agy" and not subscription_exhausted:
                            session = await self._restart_after_credits_rejection(
                                session,
                                start_candidate,
                                functools.partial(run_file_operation, _check_agy_candidate, model_type, launch_kind, candidate),
                            )
                            session = await self._restart_with_gemini_credits(session, start_candidate)
                    except backends.StartCandidateUnavailable as exc:
                        if start_not_created_evidence(exc) is not None:
                            creation.possible = earlier_creation_possible
                        if candidate == preferred and isinstance(exc, CodexQuotaUnavailable):
                            preferred_codex_quota = dict(exc.origin) if exc.origin is not None else None
                        if exc.scope == "launch_engine":
                            # サブスク枠の不足は同じ製品でも別の候補のクレジットを妨げない。  pyfltr: allow-comment
                            quota = candidate_exclusions.quota_exclusion(engine, exc.reason)
                            engine_items = {
                                item: exc.reason
                                for item in candidates
                                if item[0] == engine and (not quota or item == candidate)
                            }
                            excluded.update(engine_items)
                            pass_excluded.update(engine_items)
                            if exc.retain_until is not None:
                                excluded_resets.update(dict.fromkeys(engine_items, exc.retain_until))
                            if exc.next_action:
                                candidate_actions.update(dict.fromkeys(engine_items, exc.next_action))
                        else:
                            excluded[candidate] = exc.reason
                            pass_excluded.add(candidate)
                            if exc.retain_until is not None:
                                excluded_resets[candidate] = exc.retain_until
                            if exc.next_action:
                                candidate_actions[candidate] = exc.next_action
                            if engine != "codex" or not candidate_exclusions.codex_quota_exclusion(exc.reason):
                                await run_file_operation(
                                    unavailable_candidates.record_unavailable_candidate,
                                    model_type,
                                    launch_kind,
                                    candidate,
                                    exc.reason,
                                    now=datetime.datetime.now(datetime.UTC),
                                    retain_until=exc.retain_until,
                                )
                        _LOG.warning(
                            "モデル開始前の起動環境が成立しません: engine=%s model_type=%s launch_kind=%s reason=%s",
                            engine,
                            model_type,
                            launch_kind,
                            exc.reason,
                        )
                        continue
                    except session_identity.DuplicateSessionIdentityError:
                        raise
                    except Exception as exc:
                        if (
                            isinstance(exc, SessionInitializationTimeoutError)
                            and exc.uncreated
                            and not earlier_creation_possible
                        ):
                            mark_start_not_created(exc, "backend_initialization")
                        if not backend_type.START_FAILURE_EXCLUDES_CANDIDATE:
                            raise
                        reason = str(exc) or type(exc).__name__
                        if engine == "agy" and engine_availability.model_rejection({"message": reason}):
                            reason = engine_availability.ENGINE_MODEL_REJECTED_REASON
                            await run_file_operation(launch_models.record_rejection, model_type, launch_kind, candidate, scope)
                        elif start_not_created_evidence(exc) is None:
                            uncertain_start = True
                        excluded[candidate] = reason
                        pass_excluded.add(candidate)
                        if isinstance(exc, ActionableError):
                            candidate_actions[candidate] = exc.next_action
                        if unavailable_session is not None:
                            await release_unavailable()
                            if record_released := HANDOFF_CANDIDATE.get():
                                await record_released(None)
                        _LOG.warning(
                            "cli_start_failed engine=%s model_type=%s model=%s reason=%s", engine, model_type, model, reason
                        )
                        continue
                    session.context_deliveries.record(resource_prefix)
                    await release_unavailable(successor_started=True)
                    if connection_limit.current() is not None:
                        await run_file_operation(
                            connection_limit.bind_session,
                            session.session_id,
                            runtime_environment.environment(),
                            self._state_root(),
                        )
                    session.label = display_label
                    if record_candidate := HANDOFF_CANDIDATE.get():
                        await record_candidate(session)
                    session.engine = engine
                    preferred_reason = excluded.get(preferred)
                    launch_reason: manager_types.PreferenceReason = (
                        "preferred"
                        if candidate == preferred
                        else "unknown"
                        if preferred_reason is None
                        else "usage_limit"
                        if preferred[0] == "codex" and candidate_exclusions.codex_quota_exclusion(preferred_reason)
                        else "unavailable"
                    )
                    session.launch_preference = {
                        "preferred": dict(zip(("engine", "model", "effort"), preferred, strict=True)),
                        "reason": launch_reason,
                        **(
                            {"detail": redact_secrets(preferred_reason)}
                            if launch_reason != "preferred" and preferred_reason
                            else {}
                        ),
                    }
                    session.preferred_codex_quota = preferred_codex_quota if launch_reason == "usage_limit" else None
                    session.explicit_role_model = explicit_role_model
                    session.claude_quota_new_work = new_work
                    session.task_role = startup_document.name if startup_document is not None else task_role
                    session.start_request = StartRequest(
                        prompt, startup_document, dict(startup_inputs) if startup_inputs else None
                    )

                    if self._status_writer is not None:
                        await self._status_writer.launcher_session_id_async()
                    session.launcher_session_id = self.launcher_session_id()
                    session.start_observation = session_launchers.START_OBSERVATION.get()
                    if session.status == "starting":
                        session.status = "running"
                    registration_warnings = await self._save_started_session(session)
                    if guard := START_RESOURCE_GUARD.get():
                        await guard(session)
                    await self._observe_started_session(session, registration_warnings)

                    session.availability_checked = True
                    response: manager_types.StartFields = {
                        "session_id": session.session_id,
                        "status": cast(manager_types.Status, session.status),
                        "engine": engine,
                        "model_type": model_type,
                        "model": model,
                        "effort": effort,
                        "launch_preference": cast(
                            manager_types.LaunchPreference,
                            {k: v for k, v in session.launch_preference.items() if k != "detail"},
                        ),
                    }
                    if fast := state.fast_mode_fields(session.engine, session.fast_mode):
                        response["fast_mode"] = fast["fast_mode"]
                    diagnostics = session.claude_connection_diagnostics + session.claude_mcp_diagnostics
                    if diagnostics:
                        response["warnings"] = list(diagnostics)
                    effective_excluded = {item: reason for item, reason in excluded.items() if item != candidate}
                    if effective_excluded:
                        response["excluded_candidates"] = cast(
                            list[manager_types.ExcludedCandidate],
                            excluded_candidate_payload(effective_excluded, excluded_session_ids),
                        )
                    if self._status_writer is not None:
                        response["root_session_id"] = self._status_writer.root_session_id
                    unavailable_reason = self._unavailable_reason(session)
                    changed_model = unstarted_switch.configured_model_changed(session)
                    if changed_model:
                        unstarted = not session.has_started_work and has_more
                        unavailable_reason = engine_availability.usage_limit_reason(session) if unstarted else None
                    if changed_model and unavailable_reason is None:
                        session.label = display_label
                        session.prompt = prompt
                        session.announced = True
                        persistence_warnings = await self._save_started_session(session)
                        if persistence_warnings:
                            response["persistence_warnings"] = persistence_warnings
                        return {**response, "label": session.label}
                    if unavailable_reason is None:
                        await run_file_operation(
                            _clear_started_candidate, model_type, launch_kind, candidate, session.gemini_connection
                        )
                        if excluded:
                            _LOG.info(
                                "engine_switch session_id=%s model_type=%s launch_kind=%s excluded=%s selected=%s",
                                session.session_id,
                                model_type,
                                launch_kind,
                                json.dumps(
                                    excluded_candidate_payload(excluded, excluded_session_ids, excluded_resets),
                                    ensure_ascii=False,
                                ),
                                json.dumps({"engine": engine, "model": model, "effort": effort}, ensure_ascii=False),
                            )
                        session.label = display_label
                        session.prompt = prompt
                        session.announced = True
                        persistence_warnings = await self._save_started_session(session)
                        if persistence_warnings:
                            response["persistence_warnings"] = persistence_warnings
                        _LOG.info(
                            "session_transition event=start session_id=%s writer=mcp-manager status=%s turn_seq=%d",
                            session.session_id,
                            session.status,
                            session.turn_seq,
                        )
                        return {**response, "label": session.label}
                    unavailable_response, unavailable_session, unavailable_candidate = response, session, candidate
                    excluded[candidate] = unavailable_reason
                    pass_excluded.add(candidate)
                    if (
                        candidate == preferred
                        and engine == "codex"
                        and candidate_exclusions.codex_quota_exclusion(unavailable_reason)
                    ):
                        read_origin = getattr(self._backend(engine), "session_quota_origin", None)
                        if callable(read_origin) and isinstance(origin := read_origin(session), dict):
                            preferred_codex_quota = origin
        if (
            retry_after_override
            and models.user_selected
            and not uncertain_start
            and not (unavailable_session and unavailable_session.has_started_work)
        ):
            await self._drain_candidate_records()
            _, origin = await run_file_operation(_config_resolution.stage_model_candidates, model_type, launch_kind=launch_kind)
            if origin in {"decision", "initial"}:
                await release_unavailable()
                if record_released := HANDOFF_CANDIDATE.get():
                    await record_released(None)
                return None
        if unavailable_response is not None:
            assert unavailable_session is not None
            unavailable_response["excluded_candidates"] = cast(
                list[manager_types.ExcludedCandidate],
                excluded_candidate_payload(excluded, excluded_session_ids, excluded_resets),
            )
            unavailable_session.label = display_label
            unavailable_session.prompt = prompt
            unavailable_session.announced = True
            persistence_warnings = await self._save_started_session(unavailable_session)
            if persistence_warnings:
                unavailable_response["persistence_warnings"] = persistence_warnings
            _LOG.info(
                "session_transition event=start session_id=%s writer=mcp-manager status=%s turn_seq=%d",
                unavailable_session.session_id,
                unavailable_session.status,
                unavailable_session.turn_seq,
            )
            return {**unavailable_response, "label": unavailable_session.label}
        if not uncertain_start:
            await _finish_unstarted_handoff(
                cast(
                    list[manager_types.ExcludedCandidate],
                    excluded_candidate_payload(excluded, excluded_session_ids, excluded_resets),
                )
            )
        tried = {item: reason for item, reason in excluded.items() if reason != CALLER_EXCLUDED_REASON}
        quota_only = bool(tried) and all(
            candidate_exclusions.quota_exclusion(engine, reason) for (engine, _, _), reason in tried.items()
        )
        payload = excluded_candidate_payload(excluded, excluded_session_ids, excluded_resets)
        failure = (CandidatesQuotaExhausted if quota_only else ActionableRuntimeError)(
            f"no available model candidates: {model_type}; excluded={payload}",
            next_action=handoff_next_action.FINISH_DRAFT
            if models.configured_writing and not uncertain_start
            else "\n".join(
                f"{engine}:{model}/{effort}: "
                + candidate_actions.get(
                    (engine, model, effort),
                    "`excluded`の除外理由と候補の起動診断を確認し、原因を解消して同じ工程名で起動し直す",
                )
                for engine, model, effort in sorted(excluded)
            ),
        )
        if not creation.possible:
            mark_start_not_created(failure, "candidate_selection")
        raise attach_start_failure(failure, "quota_exhausted" if quota_only else "unavailable", payload)
