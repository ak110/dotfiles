from __future__ import annotations

import datetime
import functools
import logging
import shutil
import time
from collections.abc import Callable, Mapping
from typing import Any, Literal, NotRequired, TypedDict, TypeGuard

from agent_toolkit._agents_server import codex_spawn_diagnostics, codex_weekly_reserve
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._atk import (
    antigravity_usage,
    candidate_exclusions,
    claude_connection,
    codex_connection,
    config,
    config_resolution,
    config_settings,
    payg_launch,
)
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

    工程設定の変更か、期間配分の待たない方針で、委譲元へ引き継ぎ起動を返す時に使う。  pyfltr: allow-comment
    """

    def __init__(self, error: ChangedModelError) -> None:
        super().__init__(error["message"])
        self.error = error


def is_handoff_error(error: object) -> TypeGuard[ChangedModelError]:
    """後任へ引き継いで続ける失敗かを返す。  pyfltr: allow-comment"""
    return isinstance(error, dict) and error.get("configuredModelChanged") is True


async def changed_model_error(session: SessionState, cause: Mapping[str, Any] | None = None) -> ChangedModelError | None:
    """工程設定で自身より前に起動できる候補があれば、既存の可用性失敗へ変換する。  pyfltr: allow-comment

    呼出側が利用上限の拒否を確定してから呼ぶ。effortだけの変更と候補列の直接指定は切替の契機にしない。
    `cause`（元の失敗）の利用上限の印（`codexErrorInfo`・`usageLimit`）は置き換えた内容へ残し、
    除外の理由と解除時刻までの保持を元の失敗と同じに判定させる。
    別engineの候補は、paygへ移るかの判定（`has_other_pass1_candidate`）と同じ1巡目の可否で数える。
    同じengineの別モデルは、1巡目の可否によらず工程設定の変更として扱う。
    自身の候補は1巡目に起動できなくても選び、待機・paygへの移行・方針による引き継ぎを`resume_waits.begin_usage_limit_wait`へ任せる。
    作業を始めたClaudeの会話は、工程設定の変更だけでは切り替えない。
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
        if engine != session.engine and not await run_file_operation(
            functools.partial(_engine_pass1_available, model=candidate[1], new_work=session_new_work(session)),
            engine,
            model_type,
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
    """サブスクリプションの週次枠で起動を止める根拠を返す。止めなければNone。  pyfltr: allow-comment

    古い観測を取り直すのは起動時だけ。
    上限到達ではいつも止める。使用率が前回のリセットからの経過の割合を超えている間（尽きる見込み）は、
    process-loopの新しい作業（`new_work`）で、Claudeの従量課金の接続（週予算の残りがあるもの）がない時だけ止める
    （`claude_quota_guard.blocks_new_work`。表示も同じ関数を使う）。
    一時指定`claude_weekly_reserve off`の間は止めない。
    """
    if not config.claude_weekly_guard_enabled():
        return None
    window, prediction = claude_quota_guard.observed()
    if refresh is not None and claude_quota_guard.stale(window) and refresh():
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


def session_new_work(session: SessionState) -> bool:
    """最初の応答より前のsessionを、起動の時に決めたprocess-loopの新しい作業として扱うか。  pyfltr: allow-comment"""
    return session.claude_quota_new_work and not session.has_started_work


def _engine_pass1_available(engine: str, model_type: str, *, model: str | None = None, new_work: bool = False) -> bool:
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
        return claude_quota_block(new_work=new_work, model_type=model_type) is None
    if engine == "agy":
        # 起動前の検査（`manager_start.check_antigravity_quota`）と同じく、  # pyfltr: allow-comment
        # 残量0%のサブスクリプションは特典がなければ数えない。  # pyfltr: allow-comment
        if shutil.which("agy") is None:
            return False
        if config_resolution.agy_payment(model) != "subscription":
            return True
        exhausted = antigravity_usage.antigravity_exhausted_until(model, now=time.time())
        return exhausted is None or config_resolution.agy_credits_ready(model)
    return True


def has_other_pass1_candidate(session: SessionState) -> bool:
    """別engineが1巡目で起動できるかを返す。  pyfltr: allow-comment

    期間配分の方針で利用上限の作業を別の候補へ引き継ぐ先の有無も、この判定で決める。
    Claudeの`credits`が失敗して次が`payg`だけ残る時と、Codexがサブスクリプションから代替接続へ移る時に呼び、
    使えれば`payg`や代替へ移らない。最初から次が`payg`の場合は呼ばない。
    """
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
        if _engine_pass1_available(engine, model_type, model=candidate[1], new_work=session_new_work(session)):
            return True
    return False
