from __future__ import annotations

import datetime
import functools
import logging
import shutil
import time
from collections.abc import Callable, Mapping
from typing import Any, Literal, NotRequired, TypedDict, TypeGuard

from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import ModelCandidate, SessionState
from agent_toolkit._atk import (
    candidate_exclusions,
    claude_connection,
    claude_usage_refresh,
    codex_connection,
    config,
    config_resolution,
    config_settings,
    launch_refresh,
    payg_launch,
)
from agent_toolkit._common import claude_quota_guard, codex_models, connection_limit, usage_forecast, usage_settings

_LOG = logging.getLogger("agent-toolkit.agents-server.configured-model")


class ChangedModelError(TypedDict):
    message: str
    apiErrorStatus: Literal[429]
    configuredModelChanged: Literal[True]
    codexErrorInfo: NotRequired[object]
    usageLimit: NotRequired[object]


class ConfiguredModelChanged(Exception):
    def __init__(self, error: ChangedModelError) -> None:
        super().__init__(error["message"])
        self.error = error


def is_handoff_error(error: object) -> TypeGuard[ChangedModelError]:
    return isinstance(error, dict) and error.get("configuredModelChanged") is True


async def changed_model_error(session: SessionState, cause: Mapping[str, Any] | None = None) -> ChangedModelError | None:
    if (
        session.engine == "claude"
        and session.usage_limit is not None
        and session.usage_limit.is_wait_target
        and session.has_started_work
    ):
        return None
    model_type = session.model_type
    if (
        session.model is None
        or model_type is None
        or model_type == "cli"
        or f"{model_type}_model" not in config_settings.MODEL_DEFAULTS
    ):
        return None
    try:
        candidates = await run_file_operation(
            config.parse_unresolved_model_candidates, model_type, launch_kind=session.launch_kind
        )
        if limit := connection_limit.current():
            candidates = [candidate for candidate in candidates if candidate[0] == limit.engine]
        excluded: dict[tuple[str, str, str], str] = {}
        if codex_models.needs_catalog(candidates):
            catalog: list[dict[str, Any]] = []
            catalog_error = None
            try:
                catalog = await codex_models.list_models_from_app_server()
            except (OSError, ValueError) as error:
                catalog_error = str(error)
            resolved, excluded = codex_models.resolve_available(candidates, catalog, catalog_error=catalog_error)
            for candidate, reason in excluded.items():
                _LOG.info("利用上限時のモデル設定の判定から候補を外した: %s（理由: %s）", candidate, reason)
            resolved_by_original = dict(resolved)
            candidates = [resolved_by_original.get(candidate, candidate) for candidate in candidates]
        recorded = await run_file_operation(
            candidate_exclusions.current_reasons,
            model_type,
            session.launch_kind,
            now=datetime.datetime.now(datetime.UTC),
        )
    except (OSError, ValueError) as error:
        _LOG.warning(
            "利用上限時の工程%sの候補を解決できない: %s。"
            "`atk config usage`で工程別の候補を確認し、診断が示す環境変数またはモデル一覧の照会先を修正してください。",
            model_type,
            error,
        )
        return None
    for candidate in candidates:
        engine = candidate[0]
        if candidate in excluded:
            if engine == session.engine:
                return None
            continue
        if candidate[:2] == (session.engine, session.model):
            return None
        if candidate in recorded and not await run_file_operation(_usable_despite_record, candidate, recorded[candidate]):
            continue
        if engine != session.engine and not await run_file_operation(
            functools.partial(_engine_pass1_available, candidate, model_type, new_work=session_new_work(session))
        ):
            continue
        error_result: ChangedModelError = {
            "message": "利用上限で拒否され、工程設定のモデルが変更されているため、前任の記録を後任へ引き継ぐ",
            "apiErrorStatus": 429,
            "configuredModelChanged": True,
        }
        if cause is not None:
            if "codexErrorInfo" in cause:
                error_result["codexErrorInfo"] = cause["codexErrorInfo"]
            if "usageLimit" in cause:
                error_result["usageLimit"] = cause["usageLimit"]
        return error_result
    return None


def claude_quota_block(
    *, new_work: bool, model_type: str = "delegate", refresh: Callable[[], bool] | None = None
) -> tuple[usage_forecast.MatchedWindow, usage_forecast.ForecastResult, claude_quota_guard.GuardDecision] | None:
    if not config.claude_weekly_guard_enabled():
        return None
    window, prediction = claude_quota_guard.observed()
    decision = claude_quota_guard.evaluate(prediction, window=window)
    if refresh is not None and claude_quota_guard.stale(window):
        if window is not None and not decision.blocked and _usable_without_waiting(window):
            claude_usage_refresh.refresh_claude_later()
        elif refresh():
            window, prediction = claude_quota_guard.observed()
            decision = claude_quota_guard.evaluate(prediction, window=window)
    if window is None or not decision.blocked:
        return None
    if decision.reason == "pace" and (
        not new_work
        or not claude_quota_guard.blocks_new_work(decision, payg_available=payg_launch.available("claude", model_type))
    ):
        _LOG.info(
            "claude_quota_pace_pass 尽きる見込みでも起動を止めない used=%s new_work=%s forecast=%s",
            window.get("used_percent"),
            new_work,
            prediction.kind,
        )
        return None
    return window, prediction, decision


def _usable_without_waiting(window: Mapping[str, Any]) -> bool:
    resets_at = usage_forecast.finite_number(window.get("resets_at"))
    return (
        resets_at is not None
        and resets_at > time.time()
        and launch_refresh.usable_without_waiting(window.get("observed_at"))
        and claude_usage_refresh.same_login(usage_settings.read_metadata("claude"))
    )


def session_new_work(session: SessionState) -> bool:
    return session.claude_quota_new_work and not session.has_started_work


def _usable_despite_record(candidate: ModelCandidate, reason: str) -> bool:
    return (
        candidate[0] == "claude" and reason == candidate_exclusions.LEGACY_CLAUDE_RATE_LIMIT_REASON
    ) or config_resolution.agy_credits_replace_exhausted(*candidate, reason)


def _engine_pass1_available(candidate: ModelCandidate, model_type: str, *, new_work: bool = False) -> bool:
    engine = candidate[0]
    if engine == "codex" and codex_connection.managed():
        entries = codex_connection.provider_entries(codex_connection.role_of(model_type), payg_mode="exclude")
        if not any(kind == "subscription" for kind, _ in entries):
            return False
    if engine == "claude":
        role = "orchestrate" if model_type == "orchestrate" else "delegate"
        if not claude_connection.candidates(role, payg_mode="exclude").connections:
            return False
    if engine == "agy" and shutil.which("agy") is None:
        return False
    from agent_toolkit._agents_server import launch_admission  # noqa: PLC0415  # 判定の側がこのモジュールを読み込むため

    with config_resolution.payg_mode_scope("exclude"):
        return launch_admission.judge(candidate, model_type, new_work=new_work).blocked is None


def has_other_pass1_candidate(session: SessionState) -> bool:
    """別エンジンが1巡目で起動できるかを返す。

    Claudeの`credits`が失敗して次が`payg`だけ残る時に呼び、使えれば`payg`へ移らない。
    最初から次が`payg`の場合は呼ばない。 pyfltr: allow-comment(判断の理由)
    """
    model_type = session.model_type
    if model_type is None or model_type == "cli":
        return False
    try:
        candidates = config.parse_unresolved_model_candidates(model_type, launch_kind=session.launch_kind)
        recorded = candidate_exclusions.current_reasons(
            model_type,
            session.launch_kind,
            now=datetime.datetime.now(datetime.UTC),
        )
        for candidate in candidates:
            engine = candidate[0]
            if engine == session.engine:
                continue
            if candidate in recorded and not (
                _usable_despite_record(candidate, recorded[candidate])
                or (engine == "codex" and candidate_exclusions.codex_quota_exclusion(recorded[candidate]))
            ):
                continue
            if _engine_pass1_available(candidate, model_type, new_work=session_new_work(session)):
                return True
    except OSError, ValueError:
        # 観測を読めない間は、動いている会話を失敗させず、別の候補がないものとして扱う。 pyfltr: allow-comment(判断の理由)
        return False
    return False
