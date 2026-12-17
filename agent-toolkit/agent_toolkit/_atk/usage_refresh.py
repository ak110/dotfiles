from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import json
import logging
import math
import os
import subprocess
import time
from collections.abc import Awaitable, Callable, Generator, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from agent_toolkit._atk import antigravity_usage, claude_connection, claude_usage_refresh, config_usage
from agent_toolkit._common import (
    claude_usage_limit,
    codex_models,
    codex_weekly,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, release_lock
lazy from agent_toolkit._atk import config_accounts

_ACTIVE: dict[str, tuple[str, str]] = {}
_SECONDS: dict[str, float] = {}


@dataclass
class _ActivityClock:
    tick: float = field(default_factory=time.monotonic)
    finishing: dict[str, str] = field(default_factory=dict)


_CLOCK = _ActivityClock()
_LOG = logging.getLogger("agent-toolkit.usage")
DISPLAY_REFRESH_INTERVAL_SEC = 300
DISABLE_USAGE_REFRESH_ENV = "AGENT_TOOLKIT_DISABLE_USAGE_REFRESH"


def refresh_disabled() -> bool:
    return os.environ.get(DISABLE_USAGE_REFRESH_ENV) == "1"


def _tick() -> None:
    now = time.monotonic()
    for engine in {value[0] for value in _ACTIVE.values()}:
        _SECONDS[engine] = _SECONDS.get(engine, 0.0) + now - _CLOCK.tick
    _CLOCK.tick = now


def track_session(session: Any) -> None:
    """稼働区間をengineごとの和集合で数え、終了・上限待機・背景待機を除く。"""
    _tick()
    active = (
        session.status == "running"
        and session.cli_turn_state not in {"idle", "requires_action"}
        and session.usage_limit_first_at is None
        and not session.awaiting_auto_resume
    )
    if active:
        signature = session_signature(session)
        _ACTIVE[session.session_id] = (session.engine, signature)
    else:
        _ACTIVE.pop(session.session_id, None)


def session_signature(session: Any) -> str:
    return json.dumps(
        [
            session.engine,
            session.model,
            session.effort,
            session.fast_mode,
            session.claude_connection,
            session.codex_model_provider,
        ]
    )


@contextlib.contextmanager
def cli_activity(
    engine: str,
    model: str | None,
    effort: str | None,
    connection: str | None = None,
    *,
    service_tier: str | None = None,
) -> Generator[None]:
    if engine not in {"claude", "codex"}:
        yield
        return
    identifier = f"cli:{os.getpid()}"
    # CLIが速度を送っていない場合は、設定値から実効速度を推定しない。  # pyfltr: allow-comment
    fast = (service_tier == "priority" if service_tier is not None else None) if engine == "codex" else False
    signature = json.dumps(
        [engine, model, effort, fast, connection if engine == "claude" else None, connection if engine == "codex" else None]
    )
    _tick()
    _ACTIVE[identifier] = (engine, signature)
    try:
        yield
    finally:
        _tick()
        _ACTIVE.pop(identifier, None)
        _CLOCK.finishing[engine] = signature
        try:
            ensure_fresh()
        except (OSError, ValueError, RuntimeError) as error:
            _LOG.warning("CLI終了時の利用枠を取得できません。config usage --refreshで再取得してください: %s", error)
        finally:
            _CLOCK.finishing.pop(engine, None)


def bounded_number(value: Any, maximum: float = float("inf")) -> float | None:
    return (
        float(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= maximum
        else None
    )


def timestamp_value(value: Any) -> float | None:
    if isinstance(value, str):
        try:
            parsed = datetime.datetime.fromisoformat(value)
            return parsed.timestamp() if parsed.tzinfo is not None else None
        except ValueError:
            return None
    return bounded_number(value)


def store_windows(windows: list[usage_observation.QuotaWindow], signature: str = "unattributed") -> None:
    if not windows:
        return
    _tick()
    engine = windows[0].engine
    seconds = _SECONDS.get(engine, 0.0)
    signatures = {value[1] for value in _ACTIVE.values() if value[0] == engine}
    if len(signatures) == 1:
        signature = next(iter(signatures))
    elif not signatures:
        signature = _CLOCK.finishing.get(engine, signature)

    try:
        usage_observation.observe(windows, setting_signature=signature, active_seconds=seconds, mixed=True)
    except (OSError, ValueError, KeyError, TypeError) as error:
        _LOG.warning("利用枠の観測を保存できません。config usageで取得状態を確認してください: %s", error)


def record_codex(
    raw: dict[str, Any],
    *,
    account: str = "unknown",
    contract: str = "",
    permission_account: str = "",
    observed_at: float | None = None,
) -> None:
    now = time.time() if observed_at is None else observed_at
    previous = usage_settings.read_metadata("codex")
    routing = raw.get("workspaceRouting")
    routed = routing.get("chatgptAccountId") if isinstance(routing, dict) else None
    authenticated = account
    quota_account = raw.get("accountId") or routed
    supplied = quota_account or account
    identified = supplied if isinstance(supplied, str) and supplied != "unknown" and not supplied.startswith("unknown:") else ""
    account = str(supplied if supplied != "unknown" else previous.get("account", "unknown"))
    by_id = raw.get("rateLimitsByLimitId")
    buckets = by_id if isinstance(by_id, dict) else {"codex": raw.get("rateLimits")}
    default_bucket = buckets.get("codex")
    if not isinstance(default_bucket, dict):
        default_bucket = {}
    contract = contract or text_value(default_bucket.get("planType")) or ""
    if not contract and previous.get("account") == account:
        contract = previous.get("contract", "")
    contract = contract if contract and not contract.startswith("unknown") else f"unknown:{now}"
    store_windows(_codex_windows(buckets, account=account, contract=contract, observed_at=now))
    inventory = raw.get("rateLimitResetCredits")
    additional_usage = default_bucket.get("credits", raw.get("credits"))
    details = inventory.get("credits") if isinstance(inventory, dict) else None
    credits = (
        {
            "hasCredits": _boolean(additional_usage.get("hasCredits")),
            "unlimited": _boolean(additional_usage.get("unlimited")),
            "balance": text_value(additional_usage.get("balance")),
        }
        if isinstance(additional_usage, dict)
        else None
    )
    billing_account = (
        authenticated if authenticated == identified == quota_account and routed in (None, authenticated) else None
    )
    # 応答は同じアカウントでも残高を欠くことがあるため、課金の状態が変わらない間は確かめた残高を保つ。  pyfltr: allow-comment
    confirmed: object = None
    confirmed_at: object = None
    if credits is not None and credits["balance"] is not None:
        confirmed, confirmed_at = credits["balance"], now
    elif (
        credits == {"hasCredits": False, "unlimited": False, "balance": None}
        and billing_account
        and previous.get("account") == account
        and previous.get("billing_account") == billing_account
        and isinstance(previous_credits := previous.get("credits"), dict)
        and previous_credits.get("hasCredits") is False
        and previous_credits.get("unlimited") is False
    ):
        confirmed, confirmed_at = previous.get("balance_confirmed"), previous.get("balance_confirmed_at")
    weekly_window = None
    with contextlib.suppress(ValueError):
        weekly = codex_weekly.select_weekly(raw)
        if weekly.window is not None:
            weekly_window = {"window_id": weekly.window_id, "resets_at": weekly.window.resetsAt}
    usage_settings.record_metadata(
        "codex",
        {
            "account": account,
            "contract": contract,
            "permission_account": permission_account,
            "individual_limit": default_bucket.get("individualLimit"),
            "billing_account": billing_account,
            "billing_observed_at": now,
            "weekly_window": weekly_window,
            "ordinaryUsageAllowed": _boolean(raw.get("ordinaryUsageAllowed")),
            "spendControlReached": _boolean(default_bucket.get("spendControlReached", raw.get("spendControlReached"))),
            "rateLimitReachedType": text_value(default_bucket.get("rateLimitReachedType", raw.get("rateLimitReachedType"))),
            "credits": credits,
            "balance_confirmed": confirmed,
            "balance_confirmed_at": confirmed_at,
            "reset_available_count": bounded_number(inventory.get("availableCount")) if isinstance(inventory, dict) else None,
            "reset_credit_details": [
                {"resetType": text_value(item.get("resetType")), "status": text_value(item.get("status"))}
                for item in details
                if isinstance(item, dict)
            ]
            if isinstance(details, list)
            else None,
        },
        identified_account=identified,
        observed_at=now,
    )


def codex_allocation_windows(
    raw: dict[str, Any], *, account: str, contract: str, observed_at: float
) -> tuple[usage_observation.QuotaWindow, ...]:
    by_id = raw.get("rateLimitsByLimitId")
    bucket = by_id.get("codex") if isinstance(by_id, dict) else raw.get("rateLimits")
    windows = _codex_windows({"codex": bucket}, account=account, contract=contract, observed_at=observed_at)
    return tuple(
        replace(window, limit_name=None) for window in windows if window.window_id in {"codex:primary", "codex:secondary"}
    )


def record_codex_notification(params: dict[str, Any], *, account: str, contract: str, observed_at: float) -> None:
    bucket = params.get("rateLimits")
    if not isinstance(bucket, dict):
        return
    limit_id = bucket.get("limitId")
    if limit_id is not None and (not isinstance(limit_id, str) or not limit_id):
        return
    routing = params.get("workspaceRouting")
    routed = routing.get("chatgptAccountId") if isinstance(routing, dict) else None
    if (
        params.get("accountId") not in (None, account)
        or routed not in (None, account)
        or bucket.get("planType") not in (None, contract)
    ):
        return
    store_windows(_codex_windows({limit_id or "codex": bucket}, account=account, contract=contract, observed_at=observed_at))


def _codex_windows(
    buckets: dict[str, Any], *, account: str, contract: str, observed_at: float
) -> list[usage_observation.QuotaWindow]:
    windows: list[usage_observation.QuotaWindow] = []
    for name, bucket in buckets.items():
        if not isinstance(bucket, dict):
            continue
        for label, window in bucket.items():
            if not isinstance(window, dict) or "usedPercent" not in window:
                continue
            windows.append(
                usage_observation.QuotaWindow(
                    "codex",
                    account,
                    f"{name}:{label}",
                    bounded_number(window.get("usedPercent"), 100),
                    timestamp_value(window.get("resetsAt")),
                    observed_at,
                    scope="all" if name == "codex" else str(bucket.get("limitName") or name),
                    contract=contract,
                    limit_name=text_value(bucket.get("limitName")) or text_value(bucket.get("limitId")) or str(name),
                    duration_seconds=minutes * 60
                    if (minutes := bounded_number(window.get("windowDurationMins"))) is not None
                    else None,
                )
            )
    return windows


def text_value(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _boolean(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def record_claude_report(
    report: dict[str, Any], *, account: str | None = None, contract: str | None = None
) -> list[usage_observation.QuotaWindow]:
    authenticated = account
    limits = report.get("rate_limits")
    rows = limits.get("limits") if isinstance(limits, dict) else None
    if not isinstance(rows, list):
        return []
    now = time.time()
    profile = usage_settings.read_metadata("claude")
    account = str(account or profile.get("account") or "local-claude")
    contract = contract or profile.get("contract", "")
    contract = contract if contract and not contract.startswith("unknown") else f"unknown:{now}"
    windows = [
        usage_observation.QuotaWindow(
            "claude",
            account,
            str(row.get("kind", index)),
            bounded_number(row.get("percent"), 100),
            timestamp_value(row.get("resets_at")),
            now,
            scope=json.dumps(row["scope"], sort_keys=True) if row.get("scope") else "all",
            contract=contract,
            group=text_value(row.get("group")),
            severity=text_value(row.get("severity")),
            is_active=_boolean(row.get("is_active")),
        )
        for index, row in enumerate(rows)
        if isinstance(row, dict)
    ]
    store_windows(windows)
    if rows and all(isinstance(row, dict) and "kind" in row for row in rows):
        usage_settings.record_claude_report_fetch(account, now, config_usage.report_window_keys(windows))
    assert isinstance(limits, dict)
    extra = limits.get("extra_usage")
    if authenticated is not None or isinstance(extra, dict):
        extra = extra if isinstance(extra, dict) else {}
        usage_settings.record_metadata(
            "claude",
            {
                "billing_account": authenticated,
                "billing_observed_at": now,
                "extra_usage_enabled": _boolean(extra.get("is_enabled")),
                "extra_usage_spend": bounded_number(extra.get("used_credits")),
                "extra_usage_utilization": bounded_number(extra.get("utilization")),
                "extra_usage_limit": bounded_number(extra.get("monthly_limit")),
                "currency": str(extra.get("currency", "unknown"))[:16],
                "amount_unit": "通貨の最小単位。USDはセント",
                "note": "追加支出の表示。サブスクリプション残量やトークンのAPI換算額とは別の値",
            },
        )

    return windows


def record_claude_event(info: Any) -> None:
    if info is None:
        return
    values = (
        info
        if isinstance(info, dict)
        else {key: getattr(info, key, None) for key in ("utilization", "rate_limit_type", "resets_at")}
    )
    limit = claude_usage_limit.from_info(info)
    utilization = bounded_number(values.get("utilization"), 1)
    kind = values.get("rateLimitType", values.get("rate_limit_type"))
    if not isinstance(kind, str) or kind == "overage":
        return
    _report_kind, scope = claude_usage_limit.REPORT_WINDOWS.get(kind, (kind, "all"))
    profile = usage_settings.read_metadata("claude")
    contract = str(profile.get("contract", ""))
    if not contract or contract.startswith("unknown"):
        contract = f"unknown:{time.time()}"
    store_windows(
        [
            usage_observation.QuotaWindow(
                "claude",
                profile.get("account", "local-claude"),
                kind,
                utilization * 100 if utilization is not None else None,
                timestamp_value(values.get("resetsAt", values.get("resets_at"))),
                time.time(),
                scope=scope,
                contract=contract,
                rejected=limit is not None and limit.is_wait_target,
            )
        ]
    )


def codex_account(auth: dict[str, Any]) -> str:
    """読取と通知の補完に同じ認証済みアカウント識別子を使う。"""
    routing = auth.get("workspaceRouting")
    if isinstance(routing, dict) and routing.get("chatgptAccountId"):
        return str(routing["chatgptAccountId"])
    return codex_permission_account(auth) or f"unknown:{time.time()}"


def codex_permission_account(auth: dict[str, Any]) -> str:
    account = auth.get("account")
    email = account.get("email") if isinstance(account, dict) else None
    return hashlib.sha256(email.encode("utf-8")).hexdigest() if isinstance(email, str) and email.strip() else ""


async def read_codex_usage(request: Callable[..., Awaitable[dict[str, Any]]]) -> dict[str, Any]:
    auth = await request("account/read", {"refreshToken": False})
    account = auth.get("account")
    if not isinstance(account, dict) or account.get("type") != "chatgpt":
        raise ValueError("Codexのサブスクリプションアカウントを確認できない")
    raw = await request("account/rateLimits/read", {})
    record_codex(
        raw,
        account=codex_account(auth),
        contract=str(account.get("planType", "")),
        permission_account=codex_permission_account(auth),
    )
    return raw


def refresh(*, quiet: bool = False, environment: Mapping[str, str] | None = None, force: bool = False) -> list[str]:
    """turnを起動しない読取だけを行い、片側の失敗でも取得できた側を保持する。"""
    if refresh_disabled():
        return []
    errors = []
    try:
        asyncio.run(codex_models.with_app_server(read_codex_usage))
    except (OSError, RuntimeError, ValueError) as error:
        errors.append(f"Codex: {type(error).__name__}: {error}")
    try:
        antigravity_usage.refresh_antigravity()
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        errors.append(f"agy: {type(error).__name__}: {error}")
    try:
        selected = claude_connection.observation_connection()
        claude_usage_refresh.refresh_claude(selected, environment, force=force)
    except (OSError, ValueError, StopIteration, subprocess.TimeoutExpired) as error:
        errors.append(f"Claude: {type(error).__name__}: {error}")
    if not quiet:
        for error in errors:
            print(f"利用枠の取得失敗（過去の観測は保持）: {error}")
    _migrate_host_account_settings(quiet=quiet)
    return errors


def _migrate_host_account_settings(*, quiet: bool) -> None:
    """観測で分かったアカウントの行へ、廃止したホストの保存値を移す。  pyfltr: allow-comment"""
    try:
        moved = config_accounts.migrate_host_account_settings()
    except (OSError, ValueError) as error:
        logging.getLogger("agent-toolkit.usage").warning(
            "端末の保存値に残るアカウントごとの設定をアカウントの行へ移せません。"
            "atk config list で値を確かめ、atk config usage --refresh で再試行してください: %s",
            error,
        )
        return
    if moved and not quiet:
        print("端末の保存値からアカウントの設定へ移した: " + "、".join(moved))


def ensure_fresh(*, force: bool = False, environment: Mapping[str, str] | None = None) -> None:
    _refresh_locked(force=force, environment=environment)


def refresh_for_display(*, force: bool = False) -> dict[str, Any]:
    return _refresh_locked(force=force, requested_at=time.time())


def _refresh_locked(
    *, force: bool, environment: Mapping[str, str] | None = None, requested_at: float | None = None
) -> dict[str, Any]:
    if refresh_disabled():
        return usage_settings.read_settings()
    path = usage_settings.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".refresh.lock").open("a+", encoding="utf-8") as lock:
        try:
            acquire_lock(lock, blocking=requested_at is not None)
        except OSError:
            if requested_at is not None:
                raise
            return {}
        try:
            state = usage_settings.read_settings()
            previous = state.get("last_refresh_at")
            interval = 1 if requested_at is not None and state.get("refresh_failures") else DISPLAY_REFRESH_INTERVAL_SEC
            if (
                state.get("refresh_context") == usage_settings.context_id()
                and isinstance(previous, (int, float))
                and (
                    (not force and time.time() - previous < interval) or (requested_at is not None and previous >= requested_at)
                )
            ):
                return state
            errors = refresh(quiet=True, environment=environment, force=force)
            with path.with_suffix(".lock").open("a+", encoding="utf-8") as settings_lock:
                acquire_lock(settings_lock)
                try:
                    state = usage_settings.read_settings()
                    state.update(
                        last_refresh_at=time.time(),
                        refresh_failures=errors,
                        refresh_context=usage_settings.context_id(),
                    )
                    atomic_write(path, json.dumps(state, ensure_ascii=False) + "\n")
                finally:
                    release_lock(settings_lock)
            return state
        finally:
            release_lock(lock)
