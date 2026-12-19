from __future__ import annotations

import datetime
import logging
import shutil
from collections.abc import Callable, Mapping
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._agents_server import codex_spawn_diagnostics, codex_weekly_reserve, engine_types
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._atk import candidate_exclusions, claude_connection, codex_connection, config, config_settings
from agent_toolkit._common import claude_quota_guard, codex_models, codex_reserve, unavailable_candidates, usage_forecast

_LOG = logging.getLogger("agent-toolkit.agents-server.configured-model")


class ChangedModelError(TypedDict):
    message: str
    apiErrorStatus: Literal[429]
    configuredModelChanged: Literal[True]
    codexErrorInfo: NotRequired[object]
    usageLimit: NotRequired[object]


class ConfiguredModelChanged(Exception):
    """下位CLIの再試行を終了し、turnを`error`の失敗で確定する。

    工程設定の変更で委譲元へ引き継ぎ起動を返す時と、設定が待たない利用上限で保留しない時に使う。  pyfltr: allow-comment
    """

    def __init__(self, error: ChangedModelError) -> None:
        super().__init__(error["message"])
        self.error = error


async def changed_model_error(session: SessionState, cause: Mapping[str, Any] | None = None) -> ChangedModelError | None:
    """工程設定で自身より前に起動できる候補があれば、既存の可用性失敗へ変換する。  pyfltr: allow-comment

    呼出側が利用上限の拒否を確定してから呼ぶ。effortだけの変更と候補列の直接指定は切替の契機にしない。
    `cause`（元の失敗）の利用上限の印（`codexErrorInfo`・`usageLimit`）は置き換えた内容へ残し、
    除外の理由と解除時刻までの保持を元の失敗と同じに判定させる。
    別engineの候補は、paygへ移るかの判定（`has_other_pass1_candidate`）と同じ1巡目の可否で数える。
    同じengineの別モデルは、1巡目の可否によらず工程設定の変更として扱う。
    自身の候補は1巡目に起動できなくても選び、待機とpaygへの移行を`resume_waits.begin_usage_limit_wait`へ任せる。
    """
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
        candidates = await run_file_operation(config.parse_unresolved_model_candidates, model_type)
        excluded: dict[tuple[str, str, str], str] = {}
        if codex_models.needs_catalog(candidates):
            catalog: list[dict[str, Any]] = []
            catalog_error = None
            try:
                catalog = await codex_models.list_models_from_app_server(
                    on_spawn=codex_spawn_diagnostics.observe("limit_model_catalog")
                )
            except (OSError, ValueError) as error:
                catalog_error = str(error)
            resolved, excluded = codex_models.resolve_available(candidates, catalog, catalog_error=catalog_error)
            for candidate, reason in excluded.items():
                _LOG.info("利用上限時のモデル設定の判定から候補を外した: %s（理由: %s）", candidate, reason)
            resolved_by_original = dict(resolved)
            candidates = [resolved_by_original.get(candidate, candidate) for candidate in candidates]
        recorded = await run_file_operation(
            unavailable_candidates.load_unavailable_candidates,
            model_type,
            session.launch_kind,
            now=datetime.datetime.now(datetime.UTC),
        )
    except (OSError, ValueError) as error:
        # 不正な設定や照会失敗をモデル変更の指示と推測せず、元の上限対応を維持する。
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
                # pyfltr: allow-comment 解決できない同じengineの候補は自身の可能性があり、後ろの候補への交代を判定しない。
                return None
            continue
        if candidate[:2] == (session.engine, session.model):
            return None
        if candidate in recorded and not (
            engine == "claude" and recorded[candidate] == candidate_exclusions.LEGACY_CLAUDE_RATE_LIMIT_REASON
        ):
            continue
        if engine != session.engine and not await run_file_operation(_engine_pass1_available, engine, model_type):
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
    *, model_type: str = "delegate", refresh: Callable[[], bool] | None = None, finishing: bool = False
) -> tuple[usage_forecast.MatchedWindow, usage_forecast.ForecastResult, claude_quota_guard.GuardDecision] | None:
    """サブスクリプションの週次枠で起動を止める根拠を返す。止めなければNone。  pyfltr: allow-comment

    古い観測を取り直すのは起動時だけ。

    上限到達ではいつも止める。次回リセットより前に尽きる見込みの時は、5時間の枠のある契約ではなく、
    尽きた後に続ける手段もなく、着手済みの作業を仕上げる起動でもない時だけ止める。サブスクリプションの週次枠は取り置かない。
    `finishing`・`manager_start_lifecycle.FINISHING_LAUNCH`・`claude_quota_override`のどれかが、
    着手済みの作業を仕上げる起動を表す。
    """
    from agent_toolkit._agents_server.manager_start_lifecycle import CLAUDE_QUOTA_OVERRIDE, FINISHING_LAUNCH

    if config.claude_reserve_threshold() is None:
        return None
    window, prediction = claude_quota_guard.observed()
    if refresh is not None and claude_quota_guard.stale(window) and refresh():
        window, prediction = claude_quota_guard.observed()
    decision = claude_quota_guard.evaluate(prediction, window=window)
    if window is None or not decision.blocked:
        return None
    if decision.reason == "pace":
        finishing = finishing or FINISHING_LAUNCH.get() or bool((CLAUDE_QUOTA_OVERRIDE.get() or "").strip())
        five_hour = claude_quota_guard.has_five_hour_window()
        if finishing or five_hour or continuation_available(model_type):
            _LOG.info(
                "claude_quota_pace_pass 尽きる見込みでも起動を止めない used=%s finishing=%s five_hour=%s forecast=%s",
                window.get("used_percent"),
                finishing,
                five_hour,
                prediction.kind,
            )
            return None
    return window, prediction, decision


def continuation_available(model_type: str) -> bool:
    """Claudeのサブスクリプションの週次枠が尽きた後も、工程`model_type`を続ける手段があるか。  pyfltr: allow-comment

    手段は、同じエンジンの従量課金（週予算の残り）かAPIクレジットの接続と、工程の候補にある他のエンジンである。
    """
    role = engine_types.claude_connection_role(model_type)
    connections = claude_connection.candidates(role, cli=role == "cli", payg_mode="all").connections
    if any(connection.kind in claude_connection.API_KINDS for connection in connections):
        return True
    if model_type == "cli":
        return False
    try:
        candidates = config.parse_unresolved_model_candidates(model_type)
    except OSError, ValueError:
        return False
    return any(candidate[0] != "claude" and _engine_pass1_available(candidate[0], model_type) for candidate in candidates)


def _engine_pass1_available(engine: str, model_type: str) -> bool:
    if engine == "codex":
        margin = config.codex_reserve_margin()
        reserve = None if margin is None else codex_reserve.observed(margin_percent=margin)
        if reserve is not None and reserve.reached:
            return False
        # 起動前の検査が止めるCodexを「起動できる他候補」に数えると、従量課金へ移れずに止まる。  # pyfltr: allow-comment
        if (
            codex_weekly_reserve.subscription_first(codex_connection.role_of(model_type))
            and codex_weekly_reserve.blocking_limit() is not None
        ):
            return False
        if codex_connection.managed():
            return any(
                kind == "subscription"
                for kind, _ in codex_connection.provider_entries(codex_connection.role_of(model_type), payg_mode="exclude")
            )
        return True
    if engine == "claude":
        role: Literal["orchestrate", "delegate"] = "orchestrate" if model_type == "orchestrate" else "delegate"
        choices = claude_connection.candidates(role, payg_mode="exclude").connections
        if not choices:
            return False
        if choices[0].kind == "credits":
            return True
        return claude_quota_block(model_type=model_type) is None
    if engine == "agy":
        return shutil.which("agy") is not None
    return True


def has_other_pass1_candidate(session: SessionState) -> bool:
    model_type = session.model_type
    if model_type is None or model_type == "cli":
        return False
    try:
        candidates = config.parse_unresolved_model_candidates(model_type)
        recorded = unavailable_candidates.load_unavailable_candidates(
            model_type,
            session.launch_kind,
            now=datetime.datetime.now(datetime.UTC),
        )
    except OSError, ValueError:
        return False
    for candidate in candidates:
        engine = candidate[0]
        if engine == session.engine:
            continue
        if candidate in recorded and not (
            (engine == "claude" and recorded[candidate] == candidate_exclusions.LEGACY_CLAUDE_RATE_LIMIT_REASON)
            or (engine == "codex" and candidate_exclusions.codex_quota_exclusion(recorded[candidate]))
        ):
            continue
        if _engine_pass1_available(engine, model_type):
            return True
    return False
