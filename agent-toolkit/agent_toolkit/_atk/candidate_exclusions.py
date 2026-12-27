from __future__ import annotations

import contextlib
import datetime

from agent_toolkit._common import (
    antigravity_cli,
    claude_quota_guard,
    codex_reserve,
    quota_recovery,
    stop_reasons,
    usage_observation,
    usage_settings,
)

# 利用枠別に記録する前のClaudeの429。週次と5時間の上限も含むため除外の根拠にせず、起動して判定し直す。
# pyfltr: allow-comment(判断の理由)
LEGACY_CLAUDE_RATE_LIMIT_REASON = "429"

_CODEX_EXPLORE_SANDBOX_REASONS = frozenset(
    {
        "exploreSandboxNamespaceDenied",
        "exploreSandboxRpcError",
        "exploreSandboxTimeout",
        "exploreSandboxInitializationFailed",
        "exploreSandboxProbeFailed",
        "exploreSandboxInvalidResponse",
        "exploreSandboxCommandFailed",
    }
)


def codex_quota_exclusion(reason: str) -> bool:
    return reason == "usageLimitExceeded" or (
        reason.startswith("Codexの接続を開始していない（provider=") and "ordinaryUsageAllowed=false" in reason
    )


MODEL_SCOPED_QUOTA_ENGINES = frozenset({"agy"})
"""agyはClaude・GPTの枠とGeminiの枠が別で、片方の上限でも他方のモデルは使える。 pyfltr: allow-comment(外部制約)"""


def quota_exclusion(engine: str, reason: str) -> bool:
    if engine == "codex":
        return codex_quota_exclusion(reason) or reason.startswith(
            (codex_reserve.REASON_PREFIX, codex_reserve.LIMIT_REASON_PREFIX)
        )
    if engine == "claude":
        return reason.partition(":")[0] == LEGACY_CLAUDE_RATE_LIMIT_REASON or reason.startswith(
            claude_quota_guard.REASON_PREFIX
        )
    if engine == "agy":
        return reason.startswith(antigravity_cli.QUOTA_REASON_PREFIX)
    return False


def recovers_by_record(engine: str, reason: str) -> bool:
    if engine == "codex":
        return codex_quota_exclusion(reason)
    return engine == "agy" and quota_exclusion(engine, reason)


def excludes_recorded(engine: str, reason: str) -> bool:
    if engine == "claude":
        return reason != LEGACY_CLAUDE_RATE_LIMIT_REASON
    if engine == "codex":
        return reason.partition(":")[0] not in _CODEX_EXPLORE_SANDBOX_REASONS
    return True


def current_stops(
    model_type: str, launch_kind: str, *, now: datetime.datetime, include_scoped: bool = True
) -> dict[stop_reasons.Candidate, stop_reasons.Stop]:
    stops = stop_reasons.load_stops(model_type, launch_kind, now=now, include_scoped=include_scoped)
    return {candidate: stop for candidate, stop in stops.items() if not _recovered(candidate, stop, now)}


def current_reasons(
    model_type: str, launch_kind: str, *, now: datetime.datetime, include_scoped: bool = True
) -> dict[stop_reasons.Candidate, str]:
    stops = current_stops(model_type, launch_kind, now=now, include_scoped=include_scoped)
    return {candidate: stop.reason for candidate, stop in stops.items()}


def _recovered(candidate: stop_reasons.Candidate, stop: stop_reasons.Stop, now: datetime.datetime) -> bool:
    engine, model, _ = candidate
    if not recovers_by_record(engine, stop.reason):
        return False
    return observed_recovery(engine, model, stop.recorded_at.timestamp(), now.timestamp()).recovered


def _limit_observed(engine: str, model: str | None, recorded_at: float) -> bool:
    history = usage_observation.recent_history(engine, recorded_at - usage_observation.HISTORY_SLOT_SECONDS)
    if engine == "codex":
        profile = usage_settings.read_metadata(engine)
        account, contract = profile.get("account"), str(profile.get("contract") or "unknown")
        history = [
            window
            for window in history
            if (not account or window["account"] == account)
            and (contract.startswith("unknown") or window["contract"] == contract)
        ]
    else:
        history = [window for window in history if antigravity_cli.in_group(model, window)]
    at_refusal: dict[tuple[str, str], usage_observation.StoredWindow] = {}
    later: list[usage_observation.StoredWindow] = []
    for window in sorted(history, key=lambda item: item["observed_at"]):
        if window["observed_at"] > recorded_at:
            later.append(window)
        else:
            at_refusal[window["window_id"], window["scope"]] = window
    return any(window["rejected"] or (window["used_percent"] or 0.0) >= 100 for window in (*at_refusal.values(), *later))


def observed_recovery(
    engine: str, model: str | None, recorded_at: float, now: float, *, unseen_limit_seconds: float = 0.0
) -> quota_recovery.Verdict:
    refusal = quota_recovery.Refusal(engine, recorded_at, limit_seen=lambda: _limit_observed(engine, model, recorded_at))
    rules = quota_recovery.Rules(required_kind=None, unseen_limit_seconds=unseen_limit_seconds)
    return quota_recovery.judge(refusal, _observation(engine, model), rules, now=now)


def _observation(engine: str, model: str | None) -> quota_recovery.Observation:
    if engine == "codex":
        return codex_reserve.recovery_observation()
    rows: list[usage_observation.StoredWindow] = []
    if engine == "agy":
        with contextlib.suppress(OSError, ValueError):
            rows = usage_observation.latest_windows(engine, antigravity_cli.USAGE_ACCOUNT)
    # 起動の失敗から記録した枠は、取り直しても変わらない。 pyfltr: allow-comment(外部制約)
    expiry = quota_recovery.Expiry.RECOVERED_IF_SEEN_AFTER_REFUSAL
    windows = tuple(
        quota_recovery.window(
            quota_recovery.kind_of(row["duration_seconds"]),
            row["used_percent"],
            row["resets_at"],
            row["observed_at"],
            expiry,
            rejected=row["rejected"],
        )
        for row in rows
        if antigravity_cli.in_group(model, row)
    )
    return quota_recovery.Observation(engine, windows)
