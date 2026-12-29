from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime
import functools
import logging
import pathlib
from collections.abc import AsyncGenerator, Mapping
from typing import Protocol

from agent_toolkit._agents_server import (
    backends,
    engine_availability,
    gemini,
    launch_models,
    launch_requests,
    manager_resume,
    manager_types,
    peer_sessions,
    session_handoff,
    state,
    subagent_contract,
)
from agent_toolkit._agents_server import model_override as _model_override
from agent_toolkit._agents_server.codex_protocol import AppServerError
from agent_toolkit._agents_server.file_operations import finish_task, run_file_operation
from agent_toolkit._agents_server.input_validation import validate_cwd, validate_prompt
from agent_toolkit._agents_server.launch_requests import MODEL_TYPE_NEXT_ACTION
from agent_toolkit._agents_server.launch_requests_preflight import require_working_directory
from agent_toolkit._agents_server.manager_base import SharedReservation
from agent_toolkit._agents_server.responses import excluded_candidate_payload
from agent_toolkit._agents_server.session_errors import (
    OrganizationSettingsUnavailable,
    SessionInitializationTimeoutError,
    StartInputError,
    attach_start_failure,
    confirm_before_creation,
    mark_start_not_created,
)
from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate, SessionResumeState, SessionState
from agent_toolkit._atk import candidate_exclusions, claude_connection, claude_usage_refresh, lane_workers, launch_refresh
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk import config_resolution as _config_resolution
from agent_toolkit._common import (
    codex_models,
    connection_limit,
    session_launchers,
    startup_features,
    task_documents,
)
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")

CLAUDE_QUOTA_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar("CLAUDE_QUOTA_OVERRIDE", default=None)
FINISHING_LAUNCH: contextvars.ContextVar[bool] = contextvars.ContextVar("FINISHING_LAUNCH", default=False)
"""着手済みの作業を仕上げる起動（後任、未開始の候補の切り替え、レーンの続きの工程）の間だけ真にする。
起動元の会話の有無では決めない。
新しい作業も起動中の会話から起動されるためである。 pyfltr: allow-comment(判断の理由)
"""
CLAUDE_QUOTA_NEW_WORK: contextvars.ContextVar[bool | None] = contextvars.ContextVar("CLAUDE_QUOTA_NEW_WORK", default=None)
PAYG_ONLY_ENGINES: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar("PAYG_ONLY_ENGINES", default=frozenset())


class NoResolvedCandidates(ActionableError):
    def __init__(self, excluded: Mapping[ModelCandidate, str]) -> None:
        super().__init__("no model candidates remain: " + "; ".join(excluded.values()), next_action=MODEL_TYPE_NEXT_ACTION)
        self.excluded = excluded
        attach_start_failure(self, "no_candidates", excluded_candidate_payload(excluded))


def _covered_by_subscription(candidates: list[ModelCandidate]) -> list[ModelCandidate]:
    def covered() -> list[ModelCandidate]:
        return [item for item in candidates if _config_resolution.subscription_covers_model(*item[:2])]

    found = covered()
    if len(found) == len(candidates):
        return found
    # 観測が古いだけでも枠の外と判定されるため、断る前に取り直す。 pyfltr: allow-comment(判断の理由)
    launch_refresh.refresh_for_launch(
        "claude", lambda: claude_usage_refresh.refresh_claude(claude_connection.configured_connection("subscription"), None)
    )
    return covered()


_WRITE_NEXT_ACTION = "別のモデルを起動せず、自分で文章を仕上げて、その理由を報告に残す"


def write_unavailable() -> bool:
    if (limit := connection_limit.current()) is None:
        return False
    try:
        candidates = _atk_config.parse_unresolved_model_candidates("write", launch_kind="write")
    except ValueError:
        return False
    matching = [candidate for candidate in candidates if candidate[0] == limit.engine]
    return not (_covered_by_subscription(matching) if matching and limit.kind == "subscription" else matching)


def _selects_configured_candidates(model_type: str, phase: str | None, launch_kind: LaunchKind) -> bool:
    if model_type in _atk_config.MODEL_TYPES:
        return False
    try:
        selected = set(_atk_config.parse_stage_model_candidates(model_type))
    except ValueError:
        return False
    for candidate_phase in _selectable_phases(phase, launch_kind):
        try:
            configured = _atk_config.parse_unresolved_model_candidates(candidate_phase)
        except ValueError:
            continue
        if selected.issubset(configured):
            return True
    return False


def _selectable_phases(phase: str | None, launch_kind: LaunchKind) -> tuple[str, ...]:
    if phase is not None:
        return (phase,)
    if launch_kind == "write":
        return ("write",)
    return ("review", "review_fast", "chores", "chores_fast") + (("execute",) if launch_kind == "delegate" else ())


def _configured_selection_hint(phase: str | None, launch_kind: LaunchKind) -> str:
    listed = []
    for candidate_phase in _selectable_phases(phase, launch_kind):
        try:
            listed.append(f"{candidate_phase}={_atk_config.config_resolution.stage_model_candidates(candidate_phase)[0]}")
        except KeyError, OSError, ValueError:
            continue
    if not listed:
        return ""
    return (
        "設定済みの候補から選ぶ時は、次のいずれか1つの工程の候補列から求める候補を設定の順のまま`step`へ渡す: "
        + "; ".join(listed)
        + "。"
    )


class WeeklyLimits(Protocol):
    async def has_weekly_limit_for_all(self, phase: str, launch_kind: LaunchKind, launch: manager_types.Launch) -> bool: ...


async def check_model_override(
    manager: WeeklyLimits,
    model_type: str | None,
    *,
    default_type: str | None = None,
    reason: str | None = None,
    evidence: str | None = None,
    launch: manager_types.Launch,
    launch_kind: LaunchKind = "delegate",
    fallback_phase: str | None = None,
    allow_configured_selection: bool = True,
) -> list[dict[str, str]]:
    if (
        model_type is None
        or model_type == "write"
        or (model_type in _atk_config.MODEL_TYPES and (default_type is None or model_type == default_type))
    ):
        return []
    if (
        allow_configured_selection
        and reason in {None, "observation"}
        and await run_file_operation(_selects_configured_candidates, model_type, default_type, launch_kind)
    ):
        return []
    next_action = "該当する工程名で起動し直す。タスクではmodel_typeを省略できる。"
    if reason == "user_instruction":
        if len(model_type.splitlines()) != 1 or "\r" in model_type or "\n" in model_type:
            raise ActionableError(
                Check.MISTAKE.explain("モデルの指定は1行で渡す。委譲先は起動していない。"), next_action=next_action
            )
    elif reason == "fallback_failure":
        known_phase = default_type or fallback_phase
        phase = evidence.removeprefix("phase:") if evidence and evidence.startswith("phase:") else None
        if (
            phase is None
            or phase not in _atk_config.MODEL_TYPES
            or (known_phase is not None and phase != known_phase)
            or (known_phase is None and phase == "write")
            or not await manager.has_weekly_limit_for_all(phase, launch_kind, launch)
        ):
            raise ActionableError(
                Check.AUTHORITY.explain(
                    "工程設定の全候補に、今回の起動区分に対応する週間上限を確認できない。委譲先は起動していない。"
                ),
                next_action=next_action + "設定内の継続手段を使う。",
            )
    else:
        hint = await run_file_operation(_configured_selection_hint, default_type, launch_kind)
        raise ActionableError(
            Check.AUTHORITY.explain(
                "候補外の起動には、ユーザー指定または全候補の週間上限を示すmodel_overrideが必要です。委譲先は起動していない。"
            ),
            next_action=next_action + hint + "ユーザーが明示した場合だけmodel_override=user_instructionを渡す。",
        )
    return [
        {
            "scope": "model-override",
            "message": (f"モデル設定の上書き: 工程={default_type or '候補列直接指定'}; 指定値={model_type}; 区分={reason}。"),
        }
    ]


def recorded_exclusions(
    model_type: str, launch_kind: LaunchKind, candidates: list[ModelCandidate], *, ignore_rejected: bool
) -> dict[ModelCandidate, str]:
    recorded = candidate_exclusions.current_reasons(model_type, launch_kind, now=datetime.datetime.now(datetime.UTC))
    return {
        candidate: recorded[candidate]
        for candidate in candidates
        if candidate in recorded
        and not (ignore_rejected and recorded[candidate] == engine_availability.ENGINE_MODEL_REJECTED_REASON)
        and candidate_exclusions.excludes_recorded(candidate[0], recorded[candidate])
        and not _config_resolution.agy_credits_replace_exhausted(*candidate, recorded[candidate])
    }


def effective_recorded_exclusions(
    model_type: str, launch_kind: LaunchKind, candidates: list[ModelCandidate], *, ignore_rejected: bool
) -> dict[ModelCandidate, str]:
    excluded = recorded_exclusions(model_type, launch_kind, candidates, ignore_rejected=ignore_rejected)
    return {} if all(item in excluded for item in candidates) else excluded


class ManagerStartLifecycle(manager_resume.ManagerResume):
    async def _start_conversation(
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
        raise NotImplementedError

    def _seat(self) -> str | None:
        return None

    async def _peers(self) -> list[peer_sessions.Peer]:
        launcher = await run_file_operation(self.launcher_session_id)
        agents = await run_file_operation(peer_sessions.of_agents, launcher, excluded=self._seat())
        return [*peer_sessions.of_sessions(self.sessions.values()), *agents]

    def _worker_ids(self, replaces: str | None) -> tuple[str, ...]:
        return () if replaces is None else (replaces,)

    @contextlib.asynccontextmanager
    async def _lane_worker(
        self, prompt: str, cwd: str, launch_kind: LaunchKind, *, replaces: str | None = None, resumed: bool = False
    ) -> AsyncGenerator[None]:
        scopes = contextlib.ExitStack()
        reserved = False

        def reserve() -> None:
            nonlocal reserved
            launcher = self.launcher_session_id()
            if resumed and replaces is not None:
                held = self.sessions.get(replaces)
                launcher = held.launcher_session_id if held is not None else session_launchers.launcher_of(replaces)
            lane = lane_workers.lane_of(lane_workers.Launch(prompt, cwd, launch_kind, launcher))
            if lane is not None:
                scopes.enter_context(lane_workers.reserve(lane, excluded=self._worker_ids(replaces)))
                reserved = True

        try:
            with confirm_before_creation("lane_worker"):
                await run_file_operation(reserve)
            yield
        finally:
            if reserved:
                await run_file_operation(scopes.close)

    @contextlib.asynccontextmanager
    async def _resumed_lane_worker(
        self, session_id: str, prompt: str, cwd: str, launch_kind: LaunchKind
    ) -> AsyncGenerator[None]:
        """同じ会話への並行する追送は1つの予約を共有する。別々に取ると、自分の会話の予約と衝突するか、先行の終了から次の再開までの間に別の担当が起動する。
        pyfltr: allow-comment(判断の理由)
        """
        shared = self._lane_reservations.setdefault(session_id, SharedReservation())
        shared.users += 1

        async def leave() -> None:
            async with shared.lock:
                shared.users -= 1
                if shared.users:
                    return
                if self._lane_reservations.get(session_id) is shared:
                    del self._lane_reservations[session_id]
                if shared.held is not None:
                    await shared.held.aclose()

        try:
            async with shared.lock:
                if shared.held is None:
                    stack = contextlib.AsyncExitStack[bool | None]()
                    await stack.enter_async_context(
                        self._lane_worker(prompt, cwd, launch_kind, replaces=session_id, resumed=True)
                    )
                    shared.held = stack
            yield
        finally:
            await finish_task(asyncio.create_task(leave()))

    async def has_weekly_limit_for_all(self, phase: str, launch_kind: LaunchKind, launch: manager_types.Launch) -> bool:
        try:
            candidates, excluded, _ = await self._resolve_start_candidates(phase, launch_kind=launch_kind)
        except ActionableError:
            return False
        needed = set(candidates) | excluded.keys()
        cwd = pathlib.Path(launch["cwd"])
        wall_now = datetime.datetime.now(datetime.UTC).timestamp()
        for session in reversed(await self._peers()):
            if session.model_type != phase or session.launch_kind != launch_kind or pathlib.Path(session.cwd) != cwd:
                continue
            if session.candidate is not None and session.candidate in needed:
                if session.weekly_limit_reset is None or session.weekly_limit_reset <= wall_now:
                    return False
                needed.remove(session.candidate)
        return not needed and bool(candidates)

    async def _resolve_start_candidates(
        self,
        model_type: str,
        *,
        launch_kind: LaunchKind,
        excluded_candidates: Mapping[ModelCandidate, str] | None = None,
        models: launch_models.LaunchModels | None = None,
    ) -> tuple[list[ModelCandidate], dict[ModelCandidate, str], ModelCandidate]:
        await self._drain_candidate_records()
        try:
            candidates = await run_file_operation(
                _atk_config.parse_unresolved_model_candidates,
                model_type,
                launch_kind=launch_kind,
            )
        except ValueError as error:
            raise ActionableError(
                Check.MISTAKE.explain(str(error)), next_action=for_error(error, known=MODEL_TYPE_NEXT_ACTION)
            ) from error
        if models is not None:
            await run_file_operation(models.inspect_candidates, candidates, launch_kind)
        if limit := connection_limit.current():
            candidates = [candidate for candidate in candidates if candidate[0] == limit.engine]
            if not candidates:
                raise ActionableError(
                    Check.AUTHORITY.explain(f"起点で指定した {limit.to_environment()} に一致する起動候補がありません。"),
                    next_action=_WRITE_NEXT_ACTION if model_type == "write" else f"{limit.engine} のモデル候補を指定する",
                )
            if limit.kind == "subscription":
                covered = await run_file_operation(_covered_by_subscription, candidates)
                if not covered:
                    raise ActionableError(
                        Check.AUTHORITY.explain("サブスクリプションの枠で使えると確認できたモデルの候補がありません。"),
                        next_action=_WRITE_NEXT_ACTION
                        if model_type == "write"
                        else "`atk config usage --refresh`で枠を取り直すか、枠に含まれるモデルの候補を指定する",
                    )
                candidates = covered
        preferred = candidates[0] if candidates else None
        unsupported = dict(excluded_candidates or {})
        candidates = [candidate for candidate in candidates if candidate not in unsupported]
        if (models is None or not models.configured) and codex_models.needs_catalog(candidates):
            catalog_error = None
            try:
                catalog = await backends.model_catalog(self._backend(backends.CODEX_ENGINE)).list_models()
            except (AppServerError, SessionInitializationTimeoutError, codex_models.CatalogResponseError) as error:
                catalog_error = str(error)
                catalog = []
            resolved, excluded = codex_models.resolve_available(candidates, catalog, catalog_error=catalog_error)
            unsupported.update(excluded)
            for original, resolved_candidate in resolved:
                if original == preferred:
                    preferred = resolved_candidate
            candidates = [candidate for _original, candidate in resolved if candidate not in unsupported]
        if not candidates:
            raise NoResolvedCandidates(unsupported)
        assert preferred is not None
        excluded = await run_file_operation(
            effective_recorded_exclusions, model_type, launch_kind, candidates, ignore_rejected=models is not None
        )
        return candidates, excluded | unsupported, preferred

    async def start_handoff(
        self,
        session_id: str,
        *,
        model_type: str | None = None,
        model_override: str | None = None,
        model_override_evidence: str | None = None,
        record_only: bool = False,
        cwd: str | None = None,
        instruction: str | None = None,
    ) -> manager_types.HandoffStarted:
        if instruction is not None:
            validate_prompt(instruction)
        await run_file_operation(connection_limit.require_session_scope, session_id)
        current = self.expired_sessions.get(session_id) or await self._get_session(session_id)
        if session_id in self._pending_resumes or isinstance(current, SessionState) and not current.result_available:
            raise ActionableError(
                Check.OWNER.explain(f"前任は実行中です: {session_id}"),
                next_action=(
                    f"前任`{session_id}`の終了を`atk agents wait`で待つか、"
                    f"同じ前任へ`atk agents kill`で中断を要求して終了後に引き継ぐ"
                ),
            )
        predecessor = SessionResumeState.from_session(current) if isinstance(current, SessionState) else current
        assert predecessor.model_type is not None
        if instruction is not None and predecessor.launch_kind == "shell":
            raise StartInputError(
                Check.MISTAKE.explain(
                    "コマンド実行の前任の引き継ぎには追加の指示を渡せません。後任の起動の本文は前任のコマンドです。"
                ),
                next_action="本文を省いて引き継ぐか、別のコマンドは`role=shell`の新規起動で実行する",
            )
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
            launch_requests.validate_model_type_for_mode(predecessor.launch_kind, successor_type, label=predecessor.label)
        override = model_override
        if model_type is None:
            override = "user_instruction" if _model_override.user_instruction_was_recorded(predecessor) else None
        warnings = await check_model_override(
            self,
            successor_type,
            default_type=role_type or previous_phase,
            reason=override,
            evidence=model_override_evidence,
            launch_kind=predecessor.launch_kind,
            allow_configured_selection=model_type is not None or role_type is not None or previous_phase is not None,
            launch={
                "mode": "handoff",
                "cwd": cwd,
                "handoff_from": predecessor.session_id,
                "label": predecessor.label or None,
                **({"subagent_md_path": str(document)} if document is not None else {}),
            },
        )
        predecessor_error = session_handoff.predecessor_error(predecessor)
        last_candidate = (
            state.selected_candidate(predecessor)
            if isinstance(predecessor_error, dict) and predecessor_error.get("configuredModelChanged") is True
            else None
        )
        reason = session_handoff.availability_reason(predecessor)
        candidate = state.selected_candidate(predecessor)
        excluded = (
            {candidate: reason}
            if candidate is not None
            and candidate != last_candidate
            and reason is not None
            and not candidate_exclusions.recovers_by_record(predecessor.engine, reason)
            and not gemini.credits_depleted(predecessor.gemini_connection, reason)
            and not engine_availability.is_unstarted_connection_failure(
                engine=predecessor.engine,
                status=predecessor.status,
                error=predecessor_error,
                turn_seq=predecessor.turn_seq,
                model_output_observed=predecessor.model_output_observed,
            )
            else {}
        )
        prepare = (
            functools.partial(session_handoff.prepare_prompt, record_only=True)
            if record_only
            else session_handoff.prepare_prompt
        )
        prompt = await run_file_operation(prepare, predecessor)
        if instruction is not None:
            prompt = launch_requests.append_handoff_instruction(prompt, instruction)
        if predecessor.launch_kind != "shell":
            prompt = await subagent_contract.prepare_handoff(prompt, predecessor.prompt, warnings)
        if isinstance(current, SessionState):
            await self._backend(current.engine).release_session(current)
        label = await run_file_operation(session_handoff.successor_label, cwd, predecessor.label or None)
        with (
            startup_features.selection(predecessor.startup_profile),
            state.MODEL_OVERRIDE_RECORD.set(warnings[0]["message"] if warnings else None),
            FINISHING_LAUNCH.set(True),
        ):
            started = await self._start_conversation(
                successor_type,
                prompt,
                cwd,
                launch_kind=predecessor.launch_kind,
                label=label,
                excluded_candidates=excluded,
                last_candidate=last_candidate,
                explicit_role_model=model_type is not None or launch_requests.role_model_was_explicit(predecessor),
                task_role=predecessor.task_role,
                replaces=predecessor.session_id,
            )
        response: manager_types.HandoffStarted = {**started, "cwd": cwd}
        if warnings:
            response.setdefault("warnings", []).extend(warnings)
        return response

    async def _save_started_session(self, session: SessionState) -> list[dict[str, str]]:
        session.touch()
        if session.announced:
            try:
                await self._drain_candidate_records()
            except OSError as error:
                return [{"scope": "shared-state", "message": str(error)}]
        return []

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
        last_timeout: SessionInitializationTimeoutError | None = None
        timeout_diagnostics: list[str] = []
        all_uncreated = True
        for attempt in range(1, state.SESSION_INITIALIZATION_ATTEMPTS + 1):
            _LOG.info(
                "セッション初期化を開始します: engine=%s attempt=%d/%d model_type=%s launch_kind=%s",
                engine,
                attempt,
                state.SESSION_INITIALIZATION_ATTEMPTS,
                model_type,
                launch_kind,
            )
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
                    "セッション初期化が完了しました: engine=%s attempt=%d/%d session_id=%s",
                    engine,
                    attempt,
                    state.SESSION_INITIALIZATION_ATTEMPTS,
                    session.session_id,
                )
                return session
            except backends.StartCandidateUnavailable as exc:
                if last_timeout is None:
                    mark_start_not_created(exc, "backend_candidate_preflight")
                raise
            except ImportError as exc:
                reason = backends.start_dependency_failure(engine, exc)
                if reason is None:
                    raise
                raise backends.StartCandidateUnavailable(reason) from exc
            except SessionInitializationTimeoutError as exc:
                last_timeout = exc
                all_uncreated = all_uncreated and exc.uncreated
                timeout_diagnostics.append(f"attempt={attempt}: {exc}")
                _LOG.warning(
                    "セッション初期化タイムアウト: engine=%s attempt=%d/%d exception_type=%s exception=%s",
                    engine,
                    attempt,
                    state.SESSION_INITIALIZATION_ATTEMPTS,
                    type(exc).__name__,
                    exc,
                )
                if attempt < state.SESSION_INITIALIZATION_ATTEMPTS:
                    _LOG.warning("セッション初期化の失敗を同じ候補で再試行します: engine=%s, 試行=%d", engine, attempt)
                    if isinstance(exc, OrganizationSettingsUnavailable):
                        await asyncio.sleep(state.SESSION_INITIALIZATION_RETRY_INTERVAL)
        assert last_timeout is not None
        if isinstance(last_timeout, OrganizationSettingsUnavailable):
            last_timeout.uncreated = all_uncreated
            raise last_timeout
        failure = SessionInitializationTimeoutError(
            f"{engine} session initialization timed out on every attempt: "
            f"attempts={state.SESSION_INITIALIZATION_ATTEMPTS}, cwd={cwd}, "
            f"model_type={model_type}, launch_kind={launch_kind}, "
            f"diagnostics=[{'; '.join(timeout_diagnostics)}]"
        )
        failure.uncreated = all_uncreated
        raise failure from last_timeout

    async def _abandon_unavailable_session(self, session: SessionState) -> None:
        await self._backend(session.engine).release_session(session)
        self.sessions.pop(session.session_id, None)

    async def _await_start_outcome(self, session: SessionState, timeout: float = state.START_AVAILABILITY_TIMEOUT) -> None:
        """エンジンの可用性失敗は最初のモデル出力より前に生じるため、モデル出力を観測した時点で待機を打ち切る。
        pyfltr: allow-comment(外部制約)
        """
        if self._start_outcome_observed(session):
            return
        now = asyncio.get_running_loop().time()
        if session.start_outcome_deadline is None:
            session.start_outcome_deadline = now + timeout
        with contextlib.suppress(TimeoutError):
            async with self._condition:
                await asyncio.wait_for(
                    self._condition.wait_for(lambda: self._start_outcome_observed(session)),
                    timeout=max(0.0, session.start_outcome_deadline - now),
                )

    @staticmethod
    def _start_outcome_observed(session: SessionState) -> bool:
        return (
            session.result_available
            or session.current_turn_output_observed
            or session.usage_limit_resume_at is not None
            or session.claude_api_resume_pending
        )
