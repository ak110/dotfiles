from __future__ import annotations

import datetime
import functools
import json
import logging
import pathlib
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast

from agent_toolkit._agents_server import (
    admission,
    advice_request,
    backends,
    engine_availability,
    gemini,
    handoff_next_action,
    launch_admission,
    launch_models,
    launch_prompts,
    launch_requests,
    manager_start_lifecycle,
    manager_types,
    plugin_root,
    result_contract,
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
    PAYG_ONLY_ENGINES,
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
from agent_toolkit._atk import candidate_exclusions
from agent_toolkit._atk import config_resolution as _config_resolution
from agent_toolkit._atk import config_settings as _config_settings
from agent_toolkit._common import (
    connection_limit,
    runtime_environment,
    startup_documents,
    startup_features,
    stop_reasons,
    task_documents,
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
    "PAYG_ONLY_ENGINES",
    "ManagerStart",
    "check_model_override",
]


def _clear_started_candidate(
    model_type: str, launch_kind: LaunchKind, candidate: ModelCandidate, connection: str | None
) -> None:
    now = datetime.datetime.now(datetime.UTC)
    if connection == "credits":
        recorded = stop_reasons.load(model_type, launch_kind, now=now).get(candidate)
        if recorded is not None and candidate_exclusions.quota_exclusion(candidate[0], recorded):
            return
    stop_reasons.clear(model_type, launch_kind, candidate, now=now)


def quota_new_work(launcher: str | None) -> bool:
    specified = manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.get()
    if specified is not None:
        return specified
    finishing = manager_start_lifecycle.FINISHING_LAUNCH.get() or bool((CLAUDE_QUOTA_OVERRIDE.get() or "").strip())
    return launch_admission.new_work(launcher, finishing=finishing)


class _CreationProgress:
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
        replaces: str | None = None,
    ) -> manager_types.Started:
        with confirm_before_creation("start_inputs"):
            validate_prompt(prompt)
            validate_cwd(cwd)
        async with self._lane_worker(prompt, cwd, launch_kind, replaces=replaces):
            with confirm_before_creation("launch_admission"):
                ticket = await admission.acquire(
                    await run_file_operation(self.launcher_session_id),
                    model_type=model_type,
                    new=replaces is None,
                    wait_limit=admission.START_WAIT_SECONDS if admission.REPLY_AWAITED.get() else None,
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
                if not creation.possible and start_not_created_evidence(error) is None:
                    mark_start_not_created(error, "candidate_preparation")
                raise
            finally:
                ticket.release()
        if fields := ticket.response_fields():
            response["admission_wait_seconds"] = fields["admission_wait_seconds"]
            response["admission_limit"] = fields["admission_limit"]
        return response

    async def _restart_after_credits_rejection(
        self,
        session: SessionState,
        start: Callable[[], Awaitable[SessionState]],
        check_subscription: Callable[[], Awaitable[bool]],
    ) -> SessionState:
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
        if session.gemini_connection is not None or not await run_file_operation(
            _config_resolution.agy_credits_ready, session.model
        ):
            return session
        await self._await_start_outcome(session)
        reason = self._unavailable_reason(session)
        if reason is None or session.current_turn_output_observed or not candidate_exclusions.quota_exclusion("agy", reason):
            return session
        _LOG.info("agy_subscription_exhausted session_id=%s retry=credits", session.session_id)
        await self._abandon_unavailable_session(session)
        with _config_resolution.agy_subscription_exhausted():
            return await start()

    @staticmethod
    def _startup_documents(
        role_document: pathlib.Path | None,
        inputs: Mapping[str, str] | None,
        engine: str,
        cwd: str,
    ) -> str:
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
        validate_prompt(prompt)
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
        recorded = launch_admission.quota_recorded(excluded, candidates)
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
        parent_model = await run_file_operation(self.launcher_model) if launch_kind == "delegate" else None
        new_work = await run_file_operation(lambda: quota_new_work(self.launcher_session_id()))
        passes = await run_file_operation(
            launch_admission.trial_passes,
            model_type,
            candidates,
            excluded,
            recorded,
            explicit=explicit_model_spec,
            last_candidate=last_candidate,
        )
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
                            role_document=role_document,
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
                        subscription_exhausted = await launch_admission.check(
                            candidate, model_type, launch_kind=launch_kind, new_work=new_work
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
                                functools.partial(
                                    launch_admission.check, candidate, model_type, launch_kind=launch_kind, new_work=new_work
                                ),
                            )
                            session = await self._restart_with_gemini_credits(session, start_candidate)
                    except backends.StartCandidateUnavailable as exc:
                        if start_not_created_evidence(exc) is not None:
                            creation.possible = earlier_creation_possible
                        if candidate == preferred and isinstance(exc, CodexQuotaUnavailable):
                            preferred_codex_quota = dict(exc.origin) if exc.origin is not None else None
                        if exc.scope == "launch_engine":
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
                            if not candidate_exclusions.quota_exclusion(engine, exc.reason):
                                await run_file_operation(
                                    stop_reasons.record,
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
                        if start_not_created_evidence(exc) is not None:
                            creation.possible = earlier_creation_possible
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
                        )
                    session.label = display_label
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

                    session.launcher_session_id = self.launcher_session_id()
                    if session.status == "starting":
                        session.status = "running"
                    await self._save_started_session(session)
                    await self._await_start_outcome(session)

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
