"""記録済みの除外理由から起動候補を除外するかを判定する。起動候補の選定で使う。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime

from agent_toolkit._common import (
    antigravity_cli,
    claude_quota_guard,
    codex_reserve,
    stop_reasons,
    usage_forecast,
    usage_observation,
)

# 利用枠別に記録する前のClaudeの429。週次と5時間の上限も含むため除外の根拠にせず、起動して判定し直す。 pyfltr: allow-comment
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
    # 診断文そのものが候補除外として保存された記録にも対応する。pyfltr: allow-comment
    return reason == "usageLimitExceeded" or (
        reason.startswith("Codexの接続を開始していない（provider=") and "ordinaryUsageAllowed=false" in reason
    )


MODEL_SCOPED_QUOTA_ENGINES = frozenset({"agy"})
"""利用上限がモデルの系統ごとに分かれるengine。  pyfltr: allow-comment

agyはClaude・GPTの枠とGeminiの枠が別で、片方の上限でも他方のモデルは使える。
上限に当たった候補はagents_serverが候補ごとの記録で外すため、engine全体を外したり解除まで待ったりしない。
"""


def quota_exclusion(engine: str, reason: str) -> bool:
    """除外理由が利用枠によるかを返す。

    利用上限、Codexの上限到達と取り置き、Claudeの週次枠の保護、agyの利用上限が当たる。  pyfltr: allow-comment
    """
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
    """前任の失敗理由が、除外記録の期限で回復を決める利用上限かを返す。

    Codexの利用上限と、`retain_until`付きで記録するagyの利用上限が当たる。
    Claudeの429は記録を除外の根拠にしない（`excludes_recorded`）ため当たらない。  pyfltr: allow-comment
    """
    if engine == "codex":
        return codex_quota_exclusion(reason)
    return engine == "agy" and quota_exclusion(engine, reason)


def excludes_recorded(engine: str, reason: str) -> bool:
    """記録済みの理由が、そのengineの候補を次の起動で除外する根拠になるかを返す。

    Codexの利用上限の記録も除外の根拠にする。起動は記録のない候補を先に試し、
    利用枠による記録（`quota_exclusion`）の候補は他が尽きたときの回で試し直す。  pyfltr: allow-comment
    """
    if engine == "claude":
        return reason != LEGACY_CLAUDE_RATE_LIMIT_REASON
    if engine == "codex":
        return reason.partition(":")[0] not in _CODEX_EXPLORE_SANDBOX_REASONS
    return True


def current_stops(
    model_type: str, launch_kind: str, *, now: datetime.datetime, include_scoped: bool = True
) -> dict[stop_reasons.Candidate, stop_reasons.Stop]:
    """今も候補を止める記録を返す。起動・引き継ぎ・表示の判定が使う。  pyfltr: allow-comment

    上限到達の記録は、後の観測が枠の回復を示せば除く。リセットの予定より早く戻っても使えるようにするためである。
    """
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
    recorded_at = stop.recorded_at.timestamp()
    if engine == "codex":
        return codex_reserve.recovered_since(recorded_at, now=now.timestamp())
    try:
        observed = usage_observation.latest_windows(engine, antigravity_cli.USAGE_ACCOUNT)
    except OSError, ValueError:
        return False
    windows = [window for window in observed if model in str(window.get("group") or "").split(",")]
    return bool(windows) and all(
        window["observed_at"] > recorded_at
        and (
            (used := usage_forecast.finite_number(window["used_percent"])) is not None
            and used < 100
            or (end := usage_forecast.finite_number(window["resets_at"])) is not None
            and end <= now.timestamp()
        )
        for window in windows
    )
