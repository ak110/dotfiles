from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime
import functools
import json
import logging
import pathlib
import subprocess
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from typing import Any

from agent_toolkit._agents_server import (
    admission,
    advice_request,
    backends,
    codex_weekly_reserve,
    engine_availability,
    launch_prompts,
    launch_requests,
    manager_mode_start,
    plugin_root,
    result_contract,
    session_handoff,
    session_identity,
    state,
    status_file,
    subagent_contract,
    unavailable_candidates,
    unstarted_switch,
    wait_targets,
)
from agent_toolkit._agents_server import model_override as _model_override
from agent_toolkit._agents_server.codex_protocol import AppServerError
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
from agent_toolkit._agents_server.launch_requests_preflight import require_working_directory
from agent_toolkit._agents_server.plugin_root import SERVER_PLUGIN_ROOT
from agent_toolkit._agents_server.responses import excluded_candidate_payload
from agent_toolkit._agents_server.session_errors import ActionableRuntimeError, SessionInitializationTimeoutError
from agent_toolkit._agents_server.session_state import StartRequest
from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate, SessionResumeState, SessionState
from agent_toolkit._atk import claude_connection as _claude_connection
from agent_toolkit._atk import codex_connection as _codex_connection
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk import config_resolution as _config_resolution
from agent_toolkit._atk import usage_refresh as _usage_refresh
from agent_toolkit._common import (
    claude_quota_guard,
    codex_models,
    display_time,
    session_launchers,
    startup_documents,
    startup_features,
    task_documents,
    usage_forecast,
    usage_settings,
)
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.plugin_roots import PluginRootError
lazy from agent_toolkit._agents_server.codex_start import CodexQuotaUnavailable

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


START_RESOURCE_GUARD: contextvars.ContextVar[Callable[[SessionState | None], Awaitable[None]] | None] = contextvars.ContextVar(
    "START_RESOURCE_GUARD", default=None
)
HANDOFF_RESERVE: contextvars.ContextVar[Callable[[str], Awaitable[None]] | None] = contextvars.ContextVar(
    "HANDOFF_RESERVE", default=None
)
HANDOFF_FINISH: contextvars.ContextVar[Callable[[dict[str, Any]], Awaitable[None]] | None] = contextvars.ContextVar(
    "HANDOFF_FINISH", default=None
)
HANDOFF_CANDIDATE: contextvars.ContextVar[Callable[[SessionState | None], Awaitable[None]] | None] = contextvars.ContextVar(
    "HANDOFF_CANDIDATE", default=None
)
CLAUDE_QUOTA_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar("CLAUDE_QUOTA_OVERRIDE", default=None)


def _refresh_claude_weekly_quota() -> None:
    try:
        selected = next(
            item
            for item in _claude_connection.candidates("delegate", payg_mode="exclude").connections
            if item.kind in {"subscription", "inherit"}
        )
        _usage_refresh.refresh_claude(selected, None)
    except (OSError, ValueError, StopIteration, subprocess.TimeoutExpired) as error:
        _LOG.warning("Claudeの週次の使用率を取得し直せないため、直近の観測で判定する: %s", error)


def _check_claude_weekly_quota(model_type: str) -> None:
    if _config_resolution.PAYG_MODE.get() == "only":
        return
    override = CLAUDE_QUOTA_OVERRIDE.get()
    if override and override.strip():
        _LOG.info("claude_quota_override reason=%s model_type=%s", override.strip(), model_type)
        return
    if _atk_config.resolve_mutable_setting("claude_worker_quota_guard") != "true":
        return
    if _claude_connection.managed():
        role = "cli" if model_type == "cli" else "orchestrate" if model_type == "orchestrate" else "delegate"
        available = _claude_connection.candidates(role).connections
        if not available or available[0].kind != "subscription":
            return
    window, prediction = claude_quota_guard.observed()
    if claude_quota_guard.stale(window):
        _refresh_claude_weekly_quota()
        window, prediction = claude_quota_guard.observed()
    if window is None or not claude_quota_guard.exceeds_threshold(prediction):
        return
    used = window.get("used_percent")
    used_text = f"{used:g}%" if isinstance(used, (int, float)) else "不明"
    reset_text = display_time.format_display_time(window.get("resets_at"), weekday=True)
    forecast_text = usage_forecast.format_forecast_ja(prediction)
    raise backends.StartCandidateUnavailable(
        f"Claude週次枠の保護により新規Claudeサブスク委譲を抑制した"
        f"（使用率={used_text}、閾値={claude_quota_guard.THRESHOLD_PERCENT}%、見込み={forecast_text}、次回リセット={reset_text}）",
        next_action=(
            "急ぎでない作業は別エンジン候補またはリセット後へ回す。"
            "緊急のバグ修正など今すぐClaudeで続行する必要があると判断した場合は、"
            '`start`へ`claude_quota_override="<理由>"`を渡して再実行する。'
        ),
        scope="launch_engine",
    )


def _payg_pass_candidates(candidates: list[ModelCandidate], model_type: str) -> list[ModelCandidate]:
    role = _codex_connection.role_of(model_type)
    eligible: list[ModelCandidate] = []
    for candidate in candidates:
        engine = candidate[0]
        if engine == "claude":
            if (
                _config_resolution.payg_budget_status("claude").allowed
                and _claude_connection.managed()
                and bool(_claude_connection.candidates(role, payg_mode="only").connections)
            ):
                eligible.append(candidate)
        elif engine == "codex" and (
            _config_resolution.payg_budget_status("codex").allowed
            and _codex_connection.managed()
            and bool(_codex_connection.provider_entries(role, payg_mode="only"))
        ):
            eligible.append(candidate)
    return eligible


async def _finish_unstarted_handoff() -> None:
    if finish := HANDOFF_FINISH.get():
        await finish({"status": "failed"})


@contextlib.asynccontextmanager
async def _confirm_prelaunch_failure(*, confirmed: bool = True) -> AsyncGenerator[None]:
    try:
        yield
    except Exception:
        if confirmed:
            await _finish_unstarted_handoff()
        raise


def _weekly_limit_active(session: SessionState, *, wall_now: float, loop_now: float) -> bool:
    resume_at = session.usage_limit_resume_at
    if session.status != "failed" and (session.status != "running" or resume_at is None or resume_at <= loop_now):
        return False
    error = (session.pending_result or {}).get("error") if resume_at is not None else session.error
    if not isinstance(error, dict):
        return False
    if session.engine == "claude":
        limit = session.usage_limit
        return (
            error.get("apiErrorStatus") == 429
            and limit is not None
            and limit.is_wait_target
            and limit.limit_type in {"seven_day", "seven_day_opus", "seven_day_sonnet"}
            and limit.resets_at is not None
            and limit.resets_at > wall_now
        )
    if session.engine != "codex" or error.get("codexErrorInfo") != "usageLimitExceeded":
        return False
    usage = error.get("usageLimit")
    resets = usage.get("resetsAt") if isinstance(usage, dict) and usage.get("type") == "seven_day" else None
    if isinstance(resets, str):
        with contextlib.suppress(ValueError, OverflowError, OSError):
            return usage_settings.deadline(resets) > wall_now
    return False


async def check_model_override(
    manager: ManagerStart,
    model_type: str | None,
    *,
    default_type: str | None = None,
    reason: str | None = None,
    evidence: str | None = None,
    inherited: bool = False,
    launch: Mapping[str, Any],
    launch_kind: LaunchKind = "delegate",
    fallback_phase: str | None = None,
    wi_task: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    if (
        model_type is None
        or model_type == "write"
        or (model_type in _atk_config.MODEL_TYPES and (default_type is None or model_type == default_type))
    ):
        return []
    next_action = (
        f"開始する工程名（役割の工程: {default_type or '役割文書を参照'}）をmodel_typeへ明示する。"
        if inherited
        else "該当する工程名で起動し直す。taskではmodel_typeを省略できる。"
    )
    if inherited or reason not in ("user_instruction", "fallback_failure") or not (evidence or "").strip():
        raise ActionableError(
            "候補外の起動には本人指定または全候補の週間上限を根拠とするmodel_overrideが必要です。委譲先は起動していない。",
            next_action=next_action + "本人指定にはmodel_override=user_instructionと根拠を渡す。"
            "同じWIの担当モデルの指定はmodel_override_evidence=wi:<WI名.md>で参照する。",
        )
    assert evidence is not None
    if reason == "user_instruction":
        if len(model_type.splitlines()) != 1 or "\r" in model_type or "\n" in model_type:
            raise ActionableError("モデルの指定は1行で渡す。委譲先は起動していない。", next_action=next_action)
        launcher, state_root = await run_file_operation(manager.model_override_context)
        await run_file_operation(
            _model_override.require,
            evidence,
            model_type,
            default_type or launch["mode"],
            launch=launch,
            launcher=launcher,
            state_root=state_root,
            wi_task=wi_task,
        )
    if reason == "fallback_failure":
        known_phase = default_type or fallback_phase
        requested_phase = evidence.removeprefix("phase:") if evidence.startswith("phase:") else None
        phase = known_phase or requested_phase
        if (
            phase not in _atk_config.MODEL_TYPES
            or phase is None
            or (requested_phase is not None and requested_phase != phase)
            or (known_phase is None and phase in {"cli", "write"})
            or not await manager.has_weekly_limit_for_all(phase, launch_kind, launch)
        ):
            raise ActionableError(
                "工程設定の全候補に、今回の起動区分に対応する週間上限を確認できない。委譲先は起動していない。",
                next_action=next_action + "設定内の継続手段を使う。同じWIに候補外の本人指定があれば"
                "model_override=user_instructionとmodel_override_evidence=wi:<WI名.md>を渡す。",
            )
    return [
        {
            "scope": "model-override",
            "message": (
                f"モデル設定の上書き: 工程={default_type or '候補列直接指定'}; 指定値={model_type}; "
                f"区分={reason}; 根拠={evidence.strip()}。{next_action}"
            ),
        }
    ]


class ManagerStart(manager_mode_start.ManagerModeStart):  # pylint: disable=too-many-ancestors  # 責務別のmixinへ分割したため。
    def model_override_context(self) -> tuple[dict[str, Any], pathlib.Path | None]:
        return self.launcher_record_context(), self._state_root()

    async def has_weekly_limit_for_all(self, phase: str, launch_kind: LaunchKind, launch: Mapping[str, Any]) -> bool:
        try:
            candidates, excluded, _ = await self._resolve_start_candidates(phase, launch_kind=launch_kind)
        except ActionableError:
            return False
        needed = set(candidates) | excluded.keys()
        cwd = pathlib.Path(launch["cwd"])
        wall_now = datetime.datetime.now(datetime.UTC).timestamp()
        loop_now = asyncio.get_running_loop().time()
        # 古い拒否より、後から起動した同じ候補の観測を優先する。pyfltr: allow-comment
        for session in reversed(self.sessions.values()):
            if session.model_type != phase or session.launch_kind != launch_kind or pathlib.Path(session.cwd) != cwd:
                continue
            candidate = state.selected_candidate(session)
            if candidate is not None and candidate in needed:
                if not _weekly_limit_active(session, wall_now=wall_now, loop_now=loop_now):
                    return False
                needed.remove(candidate)
        return not needed and bool(candidates)

    async def _resolve_start_candidates(
        self,
        model_type: str,
        *,
        launch_kind: LaunchKind,
        excluded_candidates: Mapping[ModelCandidate, str] | None = None,
    ) -> tuple[list[ModelCandidate], dict[ModelCandidate, str], ModelCandidate]:
        await self._drain_candidate_records()
        try:
            candidates = await run_file_operation(
                _atk_config.parse_unresolved_model_candidates,
                model_type,
            )
        except ValueError as error:
            raise ActionableError(str(error), next_action=MODEL_TYPE_NEXT_ACTION) from error
        preferred = candidates[0] if candidates else None
        unsupported = dict(excluded_candidates or {})
        candidates = [candidate for candidate in candidates if candidate not in unsupported]
        if codex_models.needs_catalog(candidates):
            catalog_error = None
            try:
                catalog = await backends.model_catalog(self._backend(backends.CODEX_ENGINE)).list_models()
            except (AppServerError, SessionInitializationTimeoutError, codex_models.CatalogResponseError) as error:
                catalog_error = str(error)
                catalog = []
            resolved = []
            for candidate in candidates:
                if catalog_error is not None and codex_models.requires_catalog(candidate):
                    unsupported[candidate] = catalog_error
                    continue
                try:
                    resolved_candidate = codex_models.resolve_candidate(candidate, catalog)
                    if candidate == preferred:
                        preferred = resolved_candidate
                    resolved.append(resolved_candidate)
                except codex_models.CatalogResolutionError as error:
                    unsupported[candidate] = str(error)
            candidates = [candidate for candidate in resolved if candidate not in unsupported]
        if not candidates:
            raise ActionableError(
                "no model candidates remain: " + "; ".join(unsupported.values()), next_action=MODEL_TYPE_NEXT_ACTION
            )
        assert preferred is not None
        recorded = await run_file_operation(
            unavailable_candidates.load_unavailable_candidates,
            model_type,
            launch_kind,
            now=datetime.datetime.now(datetime.UTC),
        )
        excluded = {
            candidate: recorded[candidate]
            for candidate in candidates
            if candidate in recorded
            and backends.excludes_with_recorded_reason(candidate[0], recorded[candidate])
            and not (candidate[0] == "codex" and engine_availability.codex_quota_exclusion(recorded[candidate]))
        }
        remaining = [item for item in candidates if item not in excluded]
        if not remaining:
            return candidates, unsupported, preferred
        return remaining, excluded | unsupported, preferred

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
    ) -> dict[str, Any]:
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
        startup_document: pathlib.Path | None = None,
        startup_inputs: Mapping[str, str] | None = None,
        explicit_role_model: bool = False,
        task_role: str | None = None,
    ) -> dict[str, Any]:
        async with _confirm_prelaunch_failure():
            validate_prompt(prompt)
            validate_cwd(cwd)
            ticket = await admission.acquire(await run_file_operation(self.launcher_session_id), state_root=self._state_root())
        try:
            response = await self._start_admitted(
                model_type,
                prompt,
                cwd,
                launch_kind=launch_kind,
                label=label,
                excluded_candidates=excluded_candidates,
                startup_document=startup_document,
                startup_inputs=startup_inputs,
                explicit_role_model=explicit_role_model,
                task_role=task_role,
            )
        finally:
            ticket.release()
        response.update(ticket.response_fields())
        return response

    @staticmethod
    def _startup_documents(
        role_document: pathlib.Path | None,
        inputs: Mapping[str, str] | None,
        engine: str,
        cwd: str,
    ) -> str:
        """起動の本文へ入れる資料を、候補のhostとcwdで解決する。

        役割の起動の失敗は、役割の版と対応付けて起動前に返す。役割文書の無い起動は資料を入れない。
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
        startup_document: pathlib.Path | None = None,
        startup_inputs: Mapping[str, str] | None = None,
        explicit_role_model: bool = False,
        task_role: str | None = None,
    ) -> dict[str, Any]:
        """モデル設定の候補を先頭から試し、起動できたturnを返す。

        `model_type`は工程別設定または直接指定された候補列を表す。

        起動直後にengineの可用性を理由として終了した候補とagyの失敗候補を
        除外集合へ加えて次候補へ進む。Claudeの依存読込失敗も型付きの候補不成立として扱う。
        engine共通能力の不成立は同じ要求内の同engine候補を全て除外し、永続記録へ渡さない。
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
            candidates, excluded, preferred = await self._resolve_start_candidates(
                model_type,
                launch_kind=launch_kind,
                excluded_candidates=excluded_candidates,
            )
        unavailable_response: dict[str, Any] | None = None
        unavailable_session: SessionState | None = None
        excluded_session_ids: dict[ModelCandidate, str] = {}
        candidate_actions: dict[ModelCandidate, str] = {}
        preferred_codex_quota: dict[str, Any] | None = None
        uncertain_start = False
        display_label = label if label is not None else launch_kind
        result_guidance = result_contract.initial_result_guidance(launch_kind, role_document or task_role)
        async with _confirm_prelaunch_failure():
            parent_model = await run_file_operation(self.launcher_model) if launch_kind == "delegate" else None
        if model_type == "cli":
            passes: list[tuple[str, list[ModelCandidate]]] = [("all", candidates)]
        else:
            payg_candidates = await run_file_operation(_payg_pass_candidates, candidates, model_type)
            passes = [("exclude", candidates)]
            if payg_candidates:
                passes.append(("only", payg_candidates))
        permanent_excluded: set[ModelCandidate] = set()
        for pass_index, (payg_mode, pass_candidates) in enumerate(passes):
            pass_excluded = set(excluded) if pass_index == 0 else set(permanent_excluded)
            with _config_resolution.payg_mode_scope(payg_mode):
                for candidate_index, candidate in enumerate(pass_candidates):
                    if candidate in pass_excluded:
                        continue
                    has_more = candidate_index + 1 < len(pass_candidates) or pass_index + 1 < len(passes)
                    async with _confirm_prelaunch_failure(confirmed=not uncertain_start and unavailable_session is None):
                        engine, model, effort = candidate
                        backend_type = backends.backend_class(engine)
                        if backend_type is None:
                            raise ActionableError(f"unsupported engine: {engine}", next_action=MODEL_TYPE_NEXT_ACTION)
                        validate_model_effort(model, effort)

                        try:
                            resource_instructions = await run_file_operation(
                                launch_prompts.plugin_resource_instructions, SERVER_PLUGIN_ROOT, engine, cwd, starting=True
                            )
                            initial_documents = await run_file_operation(
                                self._startup_documents, startup_document, startup_inputs, engine, cwd
                            )
                            initial_body = launch_requests.with_startup_documents(prompt, initial_documents)
                            delivery_body = resource_instructions + "\n\n" + wrap_delivery_body(initial_body + result_guidance)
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
                            pass_excluded.update(engine_items)
                            permanent_excluded.update(engine_items)
                            _LOG.warning("startup_material_unavailable engine=%s reason=%s", engine, reason)
                            continue
                    try:
                        if engine == "claude":
                            await run_file_operation(_check_claude_weekly_quota, model_type)
                        elif engine == "codex":
                            await codex_weekly_reserve.check_start(model_type)
                        session = await self._start_until_initialized(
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
                    except backends.StartCandidateUnavailable as exc:
                        if candidate == preferred and isinstance(exc, CodexQuotaUnavailable):
                            preferred_codex_quota = exc.origin  # pylint: disable=no-member
                        if exc.scope == "launch_engine":
                            engine_items = {item: exc.reason for item in candidates if item[0] == engine}
                            excluded.update(engine_items)
                            pass_excluded.update(engine_items)
                            if exc.next_action:
                                candidate_actions.update({item: exc.next_action for item in candidates if item[0] == engine})
                        else:
                            excluded[candidate] = exc.reason
                            pass_excluded.add(candidate)
                            if exc.next_action:
                                candidate_actions[candidate] = exc.next_action
                            if engine != "codex" or not engine_availability.codex_quota_exclusion(exc.reason):
                                await run_file_operation(
                                    unavailable_candidates.record_unavailable_candidate,
                                    model_type,
                                    launch_kind,
                                    candidate,
                                    exc.reason,
                                    now=datetime.datetime.now(datetime.UTC),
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
                        if not backend_type.START_FAILURE_EXCLUDES_CANDIDATE:
                            raise
                        uncertain_start = True
                        reason = str(exc) or type(exc).__name__
                        excluded[candidate] = reason
                        pass_excluded.add(candidate)
                        if isinstance(exc, ActionableError):
                            candidate_actions[candidate] = exc.next_action
                        unavailable_response = None
                        unavailable_session = None
                        _LOG.warning(
                            "cli_start_failed engine=%s model_type=%s model=%s reason=%s", engine, model_type, model, reason
                        )
                        continue
                    if record_candidate := HANDOFF_CANDIDATE.get():
                        await record_candidate(session)
                    session.engine = engine
                    preferred_reason = excluded.get(preferred)
                    launch_reason = (
                        "preferred"
                        if candidate == preferred
                        else "unknown"
                        if preferred_reason is None
                        else "usage_limit"
                        if preferred[0] == "codex" and engine_availability.codex_quota_exclusion(preferred_reason)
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
                    await self._save_started_session(session)
                    if guard := START_RESOURCE_GUARD.get():
                        await guard(session)
                    await self._await_start_outcome(session)

                    session.availability_checked = True
                    response: dict[str, Any] = {
                        "session_id": session.session_id,
                        "status": session.status,
                        "engine": engine,
                        "model_type": model_type,
                        "model": model,
                        "effort": effort,
                        "launch_preference": {k: v for k, v in session.launch_preference.items() if k != "detail"},
                    }
                    response.update(state.fast_mode_fields(session.engine, session.fast_mode))
                    diagnostics = session.claude_connection_diagnostics + session.claude_mcp_diagnostics
                    if diagnostics:
                        response["warnings"] = list(diagnostics)
                    effective_excluded = {item: reason for item, reason in excluded.items() if item != candidate}
                    if effective_excluded:
                        response["excluded_candidates"] = excluded_candidate_payload(effective_excluded, excluded_session_ids)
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
                        response["label"] = session.label
                        return response
                    if unavailable_reason is None:
                        await run_file_operation(
                            unavailable_candidates.clear_unavailable_candidate,
                            model_type,
                            launch_kind,
                            candidate,
                            now=datetime.datetime.now(datetime.UTC),
                        )
                        if excluded:
                            _LOG.info(
                                "engine_switch session_id=%s model_type=%s launch_kind=%s excluded=%s selected=%s",
                                session.session_id,
                                model_type,
                                launch_kind,
                                json.dumps(excluded_candidate_payload(excluded, excluded_session_ids), ensure_ascii=False),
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
                        response["label"] = session.label
                        return response
                    unavailable_response, unavailable_session = response, session
                    excluded[candidate] = unavailable_reason
                    pass_excluded.add(candidate)
                    if (
                        candidate == preferred
                        and engine == "codex"
                        and engine_availability.codex_quota_exclusion(unavailable_reason)
                    ):
                        read_origin = getattr(self._backend(engine), "session_quota_origin", None)
                        if callable(read_origin) and isinstance(origin := read_origin(session), dict):
                            preferred_codex_quota = origin
                    if has_more:
                        excluded_session_ids[candidate] = session.session_id
                        await self._abandon_unavailable_session(session)
                        if record_candidate is not None:
                            await record_candidate(None)
        if unavailable_response is not None:
            assert unavailable_session is not None
            unavailable_response["excluded_candidates"] = excluded_candidate_payload(excluded, excluded_session_ids)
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
            unavailable_response["label"] = unavailable_session.label
            return unavailable_response
        if not uncertain_start:
            await _finish_unstarted_handoff()
        raise ActionableRuntimeError(
            "no available model candidates: "
            f"{model_type}; excluded={excluded_candidate_payload(excluded, excluded_session_ids)}",
            next_action="\n".join(
                f"{engine}:{model}/{effort}: "
                + candidate_actions.get(
                    (engine, model, effort),
                    "`excluded`の除外理由と候補の起動診断を確認し、原因を解消して同じ工程名で起動し直す",
                )
                for engine, model, effort in sorted(excluded)
            ),
        )

    async def switch_unstarted_candidate(self, session: SessionState) -> bool:
        return await unstarted_switch.switch(self, session)

    async def start_handoff(
        self,
        session_id: str,
        *,
        model_type: str | None = None,
        model_override: str | None = None,
        model_override_evidence: str | None = None,
        record_only: bool = False,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        current = await self.resolve_handoff_predecessor(session_id)
        predecessor = SessionResumeState.from_session(current) if isinstance(current, SessionState) else current
        assert predecessor.model_type is not None
        if cwd is None:
            require_working_directory(predecessor.cwd, session_id)
            cwd = predecessor.cwd
        else:
            validate_cwd(cwd)
        document = task_documents.launched_task_document(predecessor.prompt)
        role_type = await run_file_operation(launch_requests.current_role_model, predecessor, include_explicit=True)
        previous_phase = predecessor.model_type if predecessor.model_type in _atk_config.MODEL_TYPES else None
        inherited_type = predecessor.model_type
        if inherited_type in _atk_config.MODEL_TYPES and role_type and not launch_requests.role_model_was_explicit(predecessor):
            inherited_type = role_type
        successor_type = model_type if model_type is not None else inherited_type
        if document is None:
            launch_requests.validate_model_type_for_mode(predecessor.launch_kind, successor_type)
        wi_task, reason, evidence, inherited = _model_override.handoff_override(
            predecessor, role_type, model_type, model_override, model_override_evidence
        )
        warnings = await check_model_override(
            self,
            successor_type,
            default_type=role_type or previous_phase,
            reason=reason,
            evidence=evidence,
            inherited=inherited,
            launch_kind=predecessor.launch_kind,
            wi_task=wi_task,
            launch={
                "mode": "handoff",
                "cwd": cwd,
                "handoff_from": predecessor.session_id,
                "label": predecessor.label or None,
                **({"subagent_md_path": str(document)} if document is not None else {}),
            },
        )
        reason = session_handoff.availability_reason(
            predecessor.engine,
            predecessor.status,
            session_handoff.predecessor_error(predecessor),
        )
        candidate = state.selected_candidate(predecessor)
        excluded = (
            {candidate: reason}
            if candidate is not None
            and reason is not None
            and not (predecessor.engine == "codex" and engine_availability.codex_quota_exclusion(reason))
            else {}
        )
        prepare = (
            functools.partial(session_handoff.prepare_prompt, record_only=True)
            if record_only
            else session_handoff.prepare_prompt
        )
        prompt = await run_file_operation(prepare, predecessor)
        if predecessor.launch_kind != "shell":
            prompt = await subagent_contract.prepare_handoff(prompt, predecessor.session_id, predecessor.prompt, warnings)
        if reserve := HANDOFF_RESERVE.get():
            await reserve(cwd)
        async with _confirm_prelaunch_failure():
            if isinstance(current, SessionState):
                # 終了通知がCLIの後始末より先に届いても、後任と前任が同じworktreeへ同時に作用しない。
                await self._backend(current.engine).release_session(current)
        with (
            startup_features.selection(predecessor.startup_profile),
            state.MODEL_OVERRIDE_RECORD.set(warnings[0]["message"] if warnings else None),
        ):
            response = await self._start_with_admission(
                successor_type,
                prompt,
                cwd,
                launch_kind=predecessor.launch_kind,
                label=await run_file_operation(session_handoff.successor_label, cwd, predecessor.label or None),
                excluded_candidates=excluded,
                explicit_role_model=model_type is not None or launch_requests.role_model_was_explicit(predecessor),
                task_role=predecessor.task_role,
            )
        response["cwd"] = cwd
        if warnings:
            response.setdefault("warnings", []).extend(warnings)
        if finish := HANDOFF_FINISH.get():
            if response["status"] not in {"running", "completed"} and (failed := self.sessions.get(response["session_id"])):
                await self._backend(failed.engine).release_session(failed)
            await finish(response)
        return response

    async def _save_started_session(self, session: SessionState) -> list[dict[str, str]]:
        """開始済みの情報を公開し、共有状態などの補助的な保存に失敗してもsessionが存在しないとは扱わない。"""
        warnings: list[dict[str, str]] = []
        if self._status_writer is not None:
            session.owner_root_session_id = self._status_writer.root_session_id
        try:
            session.touch()
        except OSError as error:
            _LOG.exception("開始済みsessionの共有状態更新に失敗: session_id=%s", session.session_id)
            warnings.append({"scope": "shared-state", "message": str(error)})
        await session.drain_registration()
        await self._drain_diagnostics()
        registration_error = await session.publish_registration_async()
        if registration_error is not None:
            warnings.append({"scope": "registration", "message": registration_error})
        if session.announced:
            try:
                await self._drain_candidate_records()
            except OSError as error:
                warnings.append({"scope": "shared-state", "message": str(error)})
        writer = self._status_writer
        if writer is None:
            return warnings
        saved = False
        try:
            await writer.flush_async()
            saved = True
        except status_file.ProjectionWriteError as error:
            warnings.append({"scope": "projection", "message": str(error)})
        except OSError as error:
            _LOG.exception(
                "開始済みsessionの結果・共有状態保存に失敗: session_id=%s writer=%s", session.session_id, writer.path
            )
            warnings.append({"scope": "shared-state", "message": str(error)})
        if session.announced and not saved:
            # 正常時は既存の表示・hook登録を使い、表示へ届かない起動だけを同じ待機登録へ補う。
            try:
                await run_file_operation(
                    wait_targets.retain_wait_targets,
                    writer.root_session_id,
                    writer.path.name,
                    [session.session_id],
                    writer.state_root,
                )
            except OSError as error:
                _LOG.exception("開始済みsessionの待機登録に失敗: session_id=%s writer=%s", session.session_id, writer.path)
                warnings.append({"scope": "wait-target", "message": str(error)})
        return warnings

    async def _start_until_initialized(
        self,
        engine: str,
        prompt: str,
        cwd: str,
        model: str | None,
        effort: str | None,
        *,
        model_type: str,
        launch_kind: LaunchKind,
        excluded_candidates: frozenset[ModelCandidate],
        request_prompt: str,
    ) -> SessionState:
        """初期化の上限超過だけを同じ候補で再試行し、全試行の超過を例外で確定する。

        上限超過はbackendがそのsessionの資源を解放してから返るため、再試行は新しい起動として成立する。
        上限超過が続けば例外を上位へ返し、engineごとの候補切替条件を適用する。
        """
        last_timeout: SessionInitializationTimeoutError | None = None
        timeout_diagnostics: list[str] = []
        for attempt in range(1, state.SESSION_INITIALIZATION_ATTEMPTS + 1):
            _LOG.info(
                "session初期化を開始します: engine=%s attempt=%d/%d model_type=%s launch_kind=%s",
                engine,
                attempt,
                state.SESSION_INITIALIZATION_ATTEMPTS,
                model_type,
                launch_kind,
            )
            if guard := START_RESOURCE_GUARD.get():
                await guard(None)
            try:
                session = await self._backend(engine).start(
                    prompt,
                    cwd,
                    model,
                    effort,
                    model_type=model_type,
                    launch_kind=launch_kind,
                    excluded_candidates=excluded_candidates,
                    request_prompt=request_prompt,
                )
                _LOG.info(
                    "session初期化が完了しました: engine=%s attempt=%d/%d session_id=%s",
                    engine,
                    attempt,
                    state.SESSION_INITIALIZATION_ATTEMPTS,
                    session.session_id,
                )
                return session
            except ImportError as exc:
                reason = backends.start_dependency_failure(engine, exc)
                if reason is None:
                    raise
                raise backends.StartCandidateUnavailable(reason) from exc
            except SessionInitializationTimeoutError as exc:
                last_timeout = exc
                timeout_diagnostics.append(f"attempt={attempt}: {exc}")
                _LOG.warning(
                    "session初期化timeout: engine=%s attempt=%d/%d exception_type=%s exception=%s",
                    engine,
                    attempt,
                    state.SESSION_INITIALIZATION_ATTEMPTS,
                    type(exc).__name__,
                    exc,
                )
                if attempt < state.SESSION_INITIALIZATION_ATTEMPTS:
                    _LOG.warning("session初期化が上限へ達したため同じ候補で再試行します: engine=%s, 試行=%d", engine, attempt)
        assert last_timeout is not None
        raise SessionInitializationTimeoutError(
            f"{engine} session initialization timed out on every attempt: "
            f"attempts={state.SESSION_INITIALIZATION_ATTEMPTS}, cwd={cwd}, "
            f"model_type={model_type}, launch_kind={launch_kind}, "
            f"diagnostics=[{'; '.join(timeout_diagnostics)}]"
        ) from last_timeout

    async def _abandon_unavailable_session(self, session: SessionState) -> None:
        """次候補へ進む前に、可用性の失敗で終了したsessionの全資源を解放する。"""
        await self._backend(session.engine).release_session(session)
        await session.drain_registration()
        self._cancel_retention_timer(session.session_id)
        self.sessions.pop(session.session_id, None)
        if self._status_writer is not None and session.finalized_at is not None:
            await self._status_writer.delete_result_async(
                session.session_id, collector="start-unavailable", expected_end=(session.turn_seq, session.finalized_at)
            )
            self._status_writer.schedule()

    async def _await_start_outcome(self, session: SessionState, timeout: float = state.START_AVAILABILITY_TIMEOUT) -> None:
        """起動直後の可用性失敗を確定するため、上限付きで終了を待つ。

        engineの可用性失敗は最初のモデル出力より前に生じるため、モデル出力を観測した時点で待機を打ち切る。
        Claudeでは、APIの応答開始（`message_start`）をモデル出力の観測とする。
        Weekly limitか5時間の利用上限の解除待ちへ入った時点でも打ち切り、`start`は`running`を返す。
        上限内に終了もモデル出力もしないsessionと、打ち切ったsessionは通常の実行中として扱い、
        以降は`atk agents wait`が観測する。
        """
        if self._start_outcome_observed(session):
            return
        with contextlib.suppress(TimeoutError):
            async with self._condition:
                await asyncio.wait_for(
                    self._condition.wait_for(lambda: self._start_outcome_observed(session)),
                    timeout=timeout,
                )

    @staticmethod
    def _start_outcome_observed(session: SessionState) -> bool:
        return session.result_available or session.model_output_observed or session.usage_limit_resume_at is not None
