from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime
import functools
import logging
import pathlib
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from typing import cast

from agent_toolkit._agents_server import (
    backends,
    engine_availability,
    launch_models,
    launch_requests,
    manager_mode_start,
    manager_types,
    session_handoff,
    state,
    status_file,
    subagent_contract,
    wait_targets,
)
from agent_toolkit._agents_server import model_override as _model_override
from agent_toolkit._agents_server.codex_protocol import AppServerError
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.input_validation import validate_cwd, validate_prompt
from agent_toolkit._agents_server.launch_requests import MODEL_TYPE_NEXT_ACTION
from agent_toolkit._agents_server.launch_requests_preflight import require_working_directory
from agent_toolkit._agents_server.responses import excluded_candidate_payload
from agent_toolkit._agents_server.session_errors import (
    SessionInitializationTimeoutError,
    StartInputError,
    attach_start_failure,
    confirm_before_creation,
    mark_start_not_created,
    start_not_created_evidence,
)
from agent_toolkit._agents_server.state import LaunchKind, ModelCandidate, SessionResumeState, SessionState
from agent_toolkit._atk import candidate_exclusions, lane_workers
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk import config_resolution as _config_resolution
from agent_toolkit._common import (
    codex_models,
    connection_limit,
    session_launchers,
    session_registry,
    startup_features,
    task_documents,
    unavailable_candidates,
    usage_settings,
)
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")

START_RESOURCE_GUARD: contextvars.ContextVar[Callable[[SessionState | None], Awaitable[None]] | None] = contextvars.ContextVar(
    "START_RESOURCE_GUARD", default=None
)
HANDOFF_RESERVE: contextvars.ContextVar[Callable[[str], Awaitable[None]] | None] = contextvars.ContextVar(
    "HANDOFF_RESERVE", default=None
)
HANDOFF_FINISH: contextvars.ContextVar[Callable[[manager_types.HandoffOutcome], Awaitable[None]] | None] = (
    contextvars.ContextVar("HANDOFF_FINISH", default=None)
)
HANDOFF_CANDIDATE: contextvars.ContextVar[Callable[[SessionState | None], Awaitable[None]] | None] = contextvars.ContextVar(
    "HANDOFF_CANDIDATE", default=None
)
CLAUDE_QUOTA_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar("CLAUDE_QUOTA_OVERRIDE", default=None)
FINISHING_LAUNCH: contextvars.ContextVar[bool] = contextvars.ContextVar("FINISHING_LAUNCH", default=False)
"""着手済みの作業を仕上げる起動（後任、未開始の候補の切り替え、レーンの続きの工程）の間だけ真にする。  pyfltr: allow-comment

起動元の会話の有無では決めない。新しい作業も起動中の会話から起動されるためである。

Claude週次枠が次回リセットより前に尽きる見込みでも、この起動は止めない（`configured_model.claude_quota_block`）。
"""
CLAUDE_QUOTA_NEW_WORK: contextvars.ContextVar[bool | None] = contextvars.ContextVar("CLAUDE_QUOTA_NEW_WORK", default=None)
"""この起動をprocess-loopの新しい作業として扱うかを、起動元から決めずに指定する。  pyfltr: allow-comment

最初の応答より前の候補の切り替えが、起動の時に決めて会話に残した値（`SessionState.claude_quota_new_work`）を渡す。
"""
PAYG_ONLY_ENGINES: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar("PAYG_ONLY_ENGINES", default=frozenset())
"""この起動で、サブスクリプションとAPIクレジットを試さず、従量課金の接続だけを試すengine。  pyfltr: allow-comment"""


class NoResolvedCandidates(ActionableError):
    def __init__(self, excluded: Mapping[ModelCandidate, str]) -> None:
        super().__init__("no model candidates remain: " + "; ".join(excluded.values()), next_action=MODEL_TYPE_NEXT_ACTION)
        self.excluded = excluded
        attach_start_failure(self, "no_candidates", excluded_candidate_payload(excluded))


async def _finish_unstarted_handoff(
    excluded: list[manager_types.ExcludedCandidate] | None = None, *, error: Exception | None = None
) -> None:
    if finish := HANDOFF_FINISH.get():
        failure: manager_types.HandoffFailed = {"status": "failed", "excluded_candidates": excluded or []}
        if error is not None:
            stage, name = start_not_created_evidence(error) or ("handoff_preparation", type(error).__name__)
            reason = error.message if isinstance(error, ActionableError) else str(error)
            failure["reason"] = redact_secrets(f"stage={stage} ({name}): {reason}")
        await finish(failure)


@contextlib.asynccontextmanager
async def _confirm_prelaunch_failure(*, confirmed: bool = True) -> AsyncGenerator[None]:
    try:
        yield
    except Exception as error:
        if confirmed:
            excluded = (
                cast(list[manager_types.ExcludedCandidate], excluded_candidate_payload(error.excluded))
                if isinstance(error, NoResolvedCandidates)
                else None
            )
            await _finish_unstarted_handoff(excluded, error=error)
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
    """直接指定できる設定済みの候補列を示し、委譲元が設定にない値を推測して渡し直さないようにする。  pyfltr: allow-comment"""
    listed = []
    for candidate_phase in _selectable_phases(phase, launch_kind):
        try:
            listed.append(f"{candidate_phase}={_atk_config.config_resolution.stage_model_candidates(candidate_phase)[0]}")
        except KeyError, OSError, ValueError:
            continue
    if not listed:
        return ""
    return (
        "設定済みの候補から選ぶ時は、次のいずれか1つの工程の候補列から求める候補を設定の順のまま`model_type`へ渡す: "
        + "; ".join(listed)
        + "。"
    )


async def check_model_override(
    manager: ManagerStartLifecycle,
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
    next_action = "該当する工程名で起動し直す。taskではmodel_typeを省略できる。"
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
    """記録のある候補のうち、次の起動の前に外すものを理由とともに返す。  pyfltr: allow-comment

    モデル一覧で解決する起動はモデルの拒否の記録を外す根拠にしない。
    特典の経路で起動できるGemini系のagyの候補は、サブスクリプションの枯渇の記録で外さない。
    """
    recorded = unavailable_candidates.load_unavailable_candidates(
        model_type, launch_kind, now=datetime.datetime.now(datetime.UTC)
    )
    return {
        candidate: recorded[candidate]
        for candidate in candidates
        if candidate in recorded
        and not (ignore_rejected and recorded[candidate] == engine_availability.ENGINE_MODEL_REJECTED_REASON)
        and candidate_exclusions.excludes_recorded(candidate[0], recorded[candidate])
        and not _config_resolution.agy_credits_replace_exhausted(candidate[0], candidate[1], recorded[candidate])
    }


def effective_recorded_exclusions(
    model_type: str, launch_kind: LaunchKind, candidates: list[ModelCandidate], *, ignore_rejected: bool
) -> dict[ModelCandidate, str]:
    """起動の前に記録で外す候補。全候補に記録があれば、記録では外さずに全候補を試す（全滅時の解除）。  pyfltr: allow-comment"""
    excluded = recorded_exclusions(model_type, launch_kind, candidates, ignore_rejected=ignore_rejected)
    return {} if all(item in excluded for item in candidates) else excluded


class ManagerStartLifecycle(manager_mode_start.ManagerModeStart):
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
        raise NotImplementedError

    @contextlib.asynccontextmanager
    async def _lane_worker(
        self, prompt: str, cwd: str, launch_kind: LaunchKind, *, replaces: str | None = None, resumed: bool = False
    ) -> AsyncGenerator[None]:
        """レーン担当の起動か再開なら、登録簿へ載るまで同じレーンの別の担当を止める。  pyfltr: allow-comment

        `replaces`は、終了を確かめた交代元か、再開するsession自身とする。
        """
        scopes = contextlib.ExitStack()
        reserved = False

        def reserve() -> None:
            nonlocal reserved
            launcher = self.launcher_session_id()
            if resumed and replaces is not None:
                held = self.sessions.get(replaces)
                record = session_registry.registry_directory(self._state_root()) / f"{replaces}.json"
                launcher = held.launcher_session_id if held is not None else session_launchers.read_launcher(record)
            lane = lane_workers.lane_of(lane_workers.Launch(prompt, cwd, launch_kind, launcher))
            if lane is not None:
                scopes.enter_context(lane_workers.reserve(lane, excluded=() if replaces is None else (replaces,)))
                reserved = True

        try:
            async with _confirm_prelaunch_failure():
                with confirm_before_creation("lane_worker"):
                    await run_file_operation(reserve)
            yield
        finally:
            # 予約のない起動・再開で待ちを足さず、去った呼び出し元の扱いを遅らせない。  # pyfltr: allow-comment
            if reserved:
                await run_file_operation(scopes.close)

    async def has_weekly_limit_for_all(self, phase: str, launch_kind: LaunchKind, launch: manager_types.Launch) -> bool:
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
            raise ActionableError(Check.MISTAKE.explain(str(error)), next_action=MODEL_TYPE_NEXT_ACTION) from error
        if models is not None:
            await run_file_operation(models.inspect_candidates, candidates, launch_kind)
        if limit := connection_limit.current():
            candidates = [candidate for candidate in candidates if candidate[0] == limit.engine]
            if not candidates:
                raise ActionableError(
                    Check.AUTHORITY.explain(f"起点で指定した {limit.to_environment()} に一致する起動候補がありません。"),
                    next_action=f"{limit.engine} のモデル候補を指定する",
                )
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
        await run_file_operation(connection_limit.require_session_scope, session_id, self._state_root())
        current = await self.resolve_handoff_predecessor(session_id)
        predecessor = SessionResumeState.from_session(current) if isinstance(current, SessionState) else current
        assert predecessor.model_type is not None
        if instruction is not None and predecessor.launch_kind == "shell":
            raise StartInputError(
                Check.MISTAKE.explain(
                    "コマンド実行の前任の引き継ぎには追加の指示を渡せません。後任の起動本文は前任のコマンドです。"
                ),
                next_action="`prompt`を省いて引き継ぐか、別のコマンドは`mode=shell`の新規起動で実行する",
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
            else {}
        )
        prepare = (
            functools.partial(session_handoff.prepare_prompt, record_only=True)
            if record_only
            else session_handoff.prepare_prompt
        )
        if reserve := HANDOFF_RESERVE.get():
            # 所有の確認と要求IDの予約を会話抽出より先に済ませる。非同期受付は予約で応答し、  # pyfltr: allow-comment
            # 抽出の失敗は同じ要求IDの未起動の失敗として記録する。  # pyfltr: allow-comment
            await reserve(cwd)
        async with _confirm_prelaunch_failure():
            prompt = await run_file_operation(prepare, predecessor)
            if instruction is not None:
                prompt = launch_requests.append_handoff_instruction(prompt, instruction)
            if predecessor.launch_kind != "shell":
                # 作業契約の通知は本文の末尾にだけ認めるため、指示より後に足す。  # pyfltr: allow-comment
                prompt = await subagent_contract.prepare_handoff(prompt, predecessor.session_id, predecessor.prompt, warnings)
            if isinstance(current, SessionState):
                # 終了通知がCLIの後始末より先に届いても、後任と前任が同じworktreeへ同時に作用しない。
                await self._backend(current.engine).release_session(current)
            label = await run_file_operation(session_handoff.successor_label, cwd, predecessor.label or None)
        with (
            startup_features.selection(predecessor.startup_profile),
            state.MODEL_OVERRIDE_RECORD.set(warnings[0]["message"] if warnings else None),
            FINISHING_LAUNCH.set(True),
        ):
            started = await self._start_with_admission(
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
        all_uncreated = True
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
        failure = SessionInitializationTimeoutError(
            f"{engine} session initialization timed out on every attempt: "
            f"attempts={state.SESSION_INITIALIZATION_ATTEMPTS}, cwd={cwd}, "
            f"model_type={model_type}, launch_kind={launch_kind}, "
            f"diagnostics=[{'; '.join(timeout_diagnostics)}]"
        )
        failure.uncreated = all_uncreated
        raise failure from last_timeout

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
        return session.result_available or session.current_turn_output_observed or session.usage_limit_resume_at is not None
