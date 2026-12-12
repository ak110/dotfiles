from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import json
import logging
import math
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable, Generator, Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from agent_toolkit._atk import claude_connection, config_usage
from agent_toolkit._common import (
    antigravity_cli,
    claude_usage_limit,
    codex_models,
    codex_weekly,
    host_homes,
    json_lines,
    process_tree,
    storage_locations,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common import claude_connection as claude_settings
from agent_toolkit._common.async_operations import finish_task
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.file_lock import acquire_lock, acquire_with_deadline, release_lock
lazy from agent_toolkit._atk import config_accounts

_ACTIVE: dict[str, tuple[str, str]] = {}
_SECONDS: dict[str, float] = {}
_CLAUDE_PROXY_ENV = ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY")
_CLAUDE_TRANSPORT_ENV = ("CLAUDE_CODE_CERT_STORE", "NODE_TLS_REJECT_UNAUTHORIZED")
_CLAUDE_PRIVATE_TRANSPORT_ENV = (
    "NODE_EXTRA_CA_CERTS",
    "CLAUDE_CODE_CLIENT_CERT",
    "CLAUDE_CODE_CLIENT_KEY",
    "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE",
)


@dataclass
class _ActivityClock:
    tick: float = field(default_factory=time.monotonic)
    finishing: dict[str, str] = field(default_factory=dict)


_CLOCK = _ActivityClock()
_LOG = logging.getLogger("agent-toolkit.usage")
DISPLAY_REFRESH_INTERVAL_SEC = 300
_ANTIGRAVITY_DURATIONS = {"weekly": 604_800.0, "5h": 18_000.0}
_CLAUDE_MAX_SHARED_AGE_SECONDS = 30
_CLAUDE_USAGE_TIMEOUT_SECONDS = 30
DISABLE_USAGE_REFRESH_ENV = "AGENT_TOOLKIT_DISABLE_USAGE_REFRESH"


def refresh_disabled() -> bool:
    return os.environ.get(DISABLE_USAGE_REFRESH_ENV) == "1"


# 起動の判定が古い観測を取り直す処理。Claude・Codex・agyが共有し、失敗の扱いを製品ごとに変えない。  pyfltr: allow-comment
# 失敗の後は観測を新しいとみなす期間より短い間だけ取得を止める。  pyfltr: allow-comment
# 回線の弱い環境で起動のたびに取得を待たないためである。  pyfltr: allow-comment
LAUNCH_RETRY_SECONDS = 120.0
LAUNCH_REFRESH_ERRORS = (OSError, RuntimeError, ValueError, StopIteration, subprocess.TimeoutExpired)
_LAUNCH_PRODUCTS = {"claude": "Claude", "codex": "Codex", "agy": "agy"}
type _LaunchKey = tuple[str, str, str]


@dataclass
class _LaunchFlight:
    done: threading.Event = field(default_factory=threading.Event)
    refreshed: bool = False


@dataclass
class _AsyncLaunchFlight:
    task: asyncio.Task[bool]
    waiters: int = 0


_LAUNCH_GUARD = threading.Lock()
_LAUNCH_FAILED_AT: dict[_LaunchKey, float] = {}
_LAUNCH_FLIGHTS: dict[_LaunchKey, _LaunchFlight] = {}
_ASYNC_LAUNCH_FLIGHTS: dict[tuple[asyncio.AbstractEventLoop, _LaunchKey], _AsyncLaunchFlight] = {}


def _launch_key(product: str) -> _LaunchKey | None:
    try:
        return product, str(usage_observation.state_dir()), usage_settings.context_id()
    except ValueError:
        return None


def _retrying(key: _LaunchKey) -> bool:
    failed_at = _LAUNCH_FAILED_AT.get(key)
    return failed_at is not None and time.monotonic() - failed_at < LAUNCH_RETRY_SECONDS


def _skip_retry(product: str) -> bool:
    _LOG.info(
        "%sの利用枠の取得に%g秒以内に失敗したため取り直さず、直近の観測で判定する",
        _LAUNCH_PRODUCTS.get(product, product),
        LAUNCH_RETRY_SECONDS,
    )
    return False


def _finish_launch_refresh(product: str, key: _LaunchKey | None, error: BaseException | None) -> bool:
    with _LAUNCH_GUARD:
        if key is not None:
            if error is None:
                _LAUNCH_FAILED_AT.pop(key, None)
            else:
                _LAUNCH_FAILED_AT[key] = time.monotonic()
    if error is not None:
        _LOG.warning(
            "%sの利用枠を取り直せないため、直近の観測で判定する（%g秒は取り直さない）: %s",
            _LAUNCH_PRODUCTS.get(product, product),
            LAUNCH_RETRY_SECONDS,
            error,
        )
    return error is None


def _fetch_for_launch(product: str, key: _LaunchKey | None, fetch: Callable[[], object]) -> bool:
    try:
        fetch()
    except LAUNCH_REFRESH_ERRORS as error:
        return _finish_launch_refresh(product, key, error)
    return _finish_launch_refresh(product, key, None)


async def _fetch_for_launch_async(product: str, key: _LaunchKey | None, fetch: Callable[[], Awaitable[object]]) -> bool:
    try:
        await fetch()
    except LAUNCH_REFRESH_ERRORS as error:
        return _finish_launch_refresh(product, key, error)
    return _finish_launch_refresh(product, key, None)


def refresh_for_launch(product: str, fetch: Callable[[], object]) -> bool:
    """起動の判定の前に古い観測を取り直し、取り直せたらTrueを返す（呼び出し側は観測を読み直す）。  pyfltr: allow-comment

    取り直せないときは呼び出し側が直近の観測で判定する。
    失敗から`LAUNCH_RETRY_SECONDS`の間は同じ製品の取得を試さず、同時の取り直しは1回の取得に合流する。
    画面でユーザーが押した再取得（`refresh_for_display`）はこの間隔を使わない。
    """
    if refresh_disabled():
        return False
    key = _launch_key(product)
    if key is None:
        return _fetch_for_launch(product, None, fetch)
    with _LAUNCH_GUARD:
        retrying = _retrying(key)
        flight = None if retrying else _LAUNCH_FLIGHTS.get(key)
        owner = not retrying and flight is None
        if owner:
            flight = _LAUNCH_FLIGHTS[key] = _LaunchFlight()
    if retrying:
        return _skip_retry(product)
    assert flight is not None
    if not owner:
        flight.done.wait()
        return flight.refreshed
    try:
        flight.refreshed = _fetch_for_launch(product, key, fetch)
    finally:
        with _LAUNCH_GUARD:
            _LAUNCH_FLIGHTS.pop(key, None)
        flight.done.set()
    return flight.refreshed


async def refresh_for_launch_async(product: str, fetch: Callable[[], Awaitable[object]]) -> bool:
    """`refresh_for_launch`のイベントループ版。同じループの同時の取り直しを1つのtaskに合流させる。  pyfltr: allow-comment

    待つ側は個別に中断でき、最後に待つ側が中断したときだけ取得を止める。
    """
    if refresh_disabled():
        return False
    key = _launch_key(product)
    if key is None:
        return await _fetch_for_launch_async(product, None, fetch)
    with _LAUNCH_GUARD:
        retrying = _retrying(key)
    if retrying:
        return _skip_retry(product)
    flight_key = (asyncio.get_running_loop(), key)
    flight = _ASYNC_LAUNCH_FLIGHTS.get(flight_key)
    if flight is None or flight.task.done():
        flight = _AsyncLaunchFlight(asyncio.create_task(_fetch_for_launch_async(product, key, fetch)))
        _ASYNC_LAUNCH_FLIGHTS[flight_key] = flight
    flight.waiters += 1
    try:
        return await asyncio.shield(flight.task)
    finally:
        flight.waiters -= 1
        if not flight.waiters:
            if _ASYNC_LAUNCH_FLIGHTS.get(flight_key) is flight:
                del _ASYNC_LAUNCH_FLIGHTS[flight_key]
            if not flight.task.done():
                flight.task.cancel()
                await finish_task(asyncio.gather(flight.task, return_exceptions=True))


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


def _number(value: Any, maximum: float = float("inf")) -> float | None:
    return (
        float(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= maximum
        else None
    )


def _timestamp(value: Any) -> float | None:
    if isinstance(value, str):
        try:
            parsed = datetime.datetime.fromisoformat(value)
            return parsed.timestamp() if parsed.tzinfo is not None else None
        except ValueError:
            return None
    return _number(value)


def _store(windows: list[usage_observation.QuotaWindow], signature: str = "unattributed") -> None:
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
    contract = contract or _text(default_bucket.get("planType")) or ""
    if not contract and previous.get("account") == account:
        contract = previous.get("contract", "")
    contract = contract if contract and not contract.startswith("unknown") else f"unknown:{now}"
    _store(_codex_windows(buckets, account=account, contract=contract, observed_at=now))
    inventory = raw.get("rateLimitResetCredits")
    additional_usage = default_bucket.get("credits", raw.get("credits"))
    details = inventory.get("credits") if isinstance(inventory, dict) else None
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
            "billing_account": authenticated
            if authenticated == identified == quota_account and routed in (None, authenticated)
            else None,
            "billing_observed_at": now,
            "weekly_window": weekly_window,
            "ordinaryUsageAllowed": _boolean(raw.get("ordinaryUsageAllowed")),
            "spendControlReached": _boolean(default_bucket.get("spendControlReached", raw.get("spendControlReached"))),
            "rateLimitReachedType": _text(default_bucket.get("rateLimitReachedType", raw.get("rateLimitReachedType"))),
            "credits": {
                "hasCredits": _boolean(additional_usage.get("hasCredits")),
                "unlimited": _boolean(additional_usage.get("unlimited")),
                "balance": _text(additional_usage.get("balance")),
            }
            if isinstance(additional_usage, dict)
            else None,
            "reset_available_count": _number(inventory.get("availableCount")) if isinstance(inventory, dict) else None,
            "reset_credit_details": [
                {"resetType": _text(item.get("resetType")), "status": _text(item.get("status"))}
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
    _store(_codex_windows({limit_id or "codex": bucket}, account=account, contract=contract, observed_at=observed_at))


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
                    _number(window.get("usedPercent"), 100),
                    _timestamp(window.get("resetsAt")),
                    observed_at,
                    scope="all" if name == "codex" else str(bucket.get("limitName") or name),
                    contract=contract,
                    limit_name=_text(bucket.get("limitName")) or _text(bucket.get("limitId")) or str(name),
                    duration_seconds=minutes * 60
                    if (minutes := _number(window.get("windowDurationMins"))) is not None
                    else None,
                )
            )
    return windows


def _text(value: object) -> str | None:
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
            _number(row.get("percent"), 100),
            _timestamp(row.get("resets_at")),
            now,
            scope=json.dumps(row["scope"], sort_keys=True) if row.get("scope") else "all",
            contract=contract,
            group=_text(row.get("group")),
            severity=_text(row.get("severity")),
            is_active=_boolean(row.get("is_active")),
        )
        for index, row in enumerate(rows)
        if isinstance(row, dict)
    ]
    _store(windows)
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
                "extra_usage_spend": _number(extra.get("used_credits")),
                "extra_usage_utilization": _number(extra.get("utilization")),
                "extra_usage_limit": _number(extra.get("monthly_limit")),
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
    utilization = _number(values.get("utilization"), 1)
    kind = values.get("rateLimitType", values.get("rate_limit_type"))
    if not isinstance(kind, str) or kind == "overage":
        return
    _report_kind, scope = claude_usage_limit.REPORT_WINDOWS.get(kind, (kind, "all"))
    profile = usage_settings.read_metadata("claude")
    contract = str(profile.get("contract", ""))
    if not contract or contract.startswith("unknown"):
        contract = f"unknown:{time.time()}"
    _store(
        [
            usage_observation.QuotaWindow(
                "claude",
                profile.get("account", "local-claude"),
                kind,
                utilization * 100 if utilization is not None else None,
                _timestamp(values.get("resetsAt", values.get("resets_at"))),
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


def _claude_identity(
    selected: claude_connection.Connection,
    environment: Mapping[str, str] | None,
) -> tuple[str, str, str, Mapping[str, str], str]:
    environment = claude_connection.connection_environment(os.environ if environment is None else environment, selected)
    settings = claude_settings.merge_settings(
        None, {}, None, isolate_auth=selected.kind != "inherit", isolation_keys=claude_connection.isolation_keys(selected)
    )
    auth = process_tree.run_with_timeout(
        ["claude", "--settings", settings, "auth", "status"],
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if auth.returncode != 0:
        raise ValueError(
            f"auth statusが終了{auth.returncode}で失敗した。"
            "claude auth statusで認証状態を確認し、atk config usage --refreshで再取得してください"
        )
    profile = json.loads(auth.stdout)
    if not isinstance(profile, dict) or not profile.get("email") or profile.get("loggedIn") is False:
        raise ValueError(
            "auth statusから認証済みアカウントを確認できない。"
            "claude auth statusで認証状態を確認し、atk config usage --refreshで再取得してください"
        )
    identity = hashlib.sha256(
        json.dumps([profile.get("email"), profile.get("organization"), environment.get("CLAUDE_CONFIG_DIR")]).encode()
    ).hexdigest()
    contract = str(profile.get("subscriptionType") or f"unknown:{time.time()}")
    return identity, contract, settings, environment, claude_account_key(profile)


def claude_account_key(profile: Mapping[str, Any]) -> str:
    # pyfltr: allow-comment 設定ディレクトリを含めず、別のホストの同じアカウントと同じ鍵にする。
    return hashlib.sha256(
        json.dumps(["claude-account", profile.get("email"), profile.get("organization")]).encode()
    ).hexdigest()


def claude_account_matches(selected: claude_connection.Connection, environment: Mapping[str, str] | None) -> bool:
    identity, contract, _settings, _environment, _key = _claude_identity(selected, environment)
    profile = usage_settings.read_metadata("claude")
    previous_contract = str(profile.get("contract") or "")
    same_contract = previous_contract == contract or (
        previous_contract.startswith("unknown") and contract.startswith("unknown")
    )
    return profile.get("account") == identity and same_contract


def refresh_claude(
    selected: claude_connection.Connection,
    environment: Mapping[str, str] | None,
    *,
    force: bool = False,
) -> list[usage_observation.QuotaWindow]:
    if refresh_disabled():
        return []
    requested_at = time.time()
    identity, contract, settings, environment, account_key = _claude_identity(selected, environment)
    usage_settings.record_metadata("claude", {"account": identity, "contract": contract, "account_key": account_key})
    proxy = [environment.get(name, "") for name in _CLAUDE_PROXY_ENV]
    if (
        selected.kind not in {"inherit", "subscription"}
        or contract.startswith("unknown:")
        or any(
            environment.get(name)
            for name in claude_settings.AUTH_ENV | {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN"}
        )
        or any("@" in value for value in proxy)
        or any(environment.get(name) for name in _CLAUDE_PRIVATE_TRANSPORT_ENV)
    ):
        return _request_claude_usage(settings, environment, identity, contract)
    context = [
        identity,
        contract,
        str(host_homes.claude_config_dir(environment)),
        storage_locations.environment_directory("HOME", environment),
        storage_locations.environment_directory("USERPROFILE", environment),
        shutil.which("claude", path=environment.get("PATH")),
        settings,
        proxy,
        [environment.get(name) for name in _CLAUDE_TRANSPORT_ENV],
    ]
    key = "claude-refresh:" + hashlib.sha256(json.dumps(context).encode()).hexdigest()
    return _share_claude_usage(
        key,
        identity,
        contract,
        requested_at if force else None,
        lambda: _request_claude_usage(settings, environment, identity, contract),
    )


def _share_claude_usage(
    key: str,
    identity: str,
    contract: str,
    requested_at: float | None,
    request: Callable[[], list[usage_observation.QuotaWindow]],
) -> list[usage_observation.QuotaWindow]:
    path = usage_settings.settings_path().with_suffix(".claude-refresh.lock")
    with contextlib.ExitStack() as resources:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock = resources.enter_context(path.open("a+b"))
            acquire_with_deadline(
                lambda: acquire_lock(lock, blocking=False),
                timeout=_CLAUDE_USAGE_TIMEOUT_SECONDS,
                poll_interval=0.1,
                target=str(path),
            )
        except OSError:
            return request()
        resources.callback(release_lock, lock)
        now = time.time()
        cached = _shared_claude_windows(key, identity, contract, now)
        if cached and (requested_at is None or all(window.observed_at > requested_at for window in cached)):
            return cached
        windows = request()
        if windows:
            usage_settings.record_metadata(key, {"windows": [asdict(window) for window in windows]})
        return windows


def _shared_claude_windows(key: str, identity: str, contract: str, now: float) -> list[usage_observation.QuotaWindow]:
    try:
        windows = [usage_observation.QuotaWindow(**row) for row in usage_settings.read_metadata(key).get("windows", ())]
        if all(
            window.engine == "claude"
            and window.account == identity
            and window.contract == contract
            and now - _CLAUDE_MAX_SHARED_AGE_SECONDS <= window.observed_at <= now
            and (window.resets_at is None or window.resets_at > now)
            for window in windows
        ):
            return windows
    except OSError, TypeError, ValueError:
        pass
    return []


def _request_claude_usage(
    settings: str, environment: Mapping[str, str], identity: str, contract: str
) -> list[usage_observation.QuotaWindow]:
    result = process_tree.run_with_timeout(
        [
            "claude",
            "--settings",
            settings,
            "-p",
            "--safe-mode",
            "--tools",
            "",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--output-format",
            "stream-json",
            "--verbose",
            "--",
            "/usage",
        ],
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=_CLAUDE_USAGE_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(f"/usageが終了{result.returncode}で失敗した")
    windows = None
    for line in json_lines.split_lines(result.stdout):
        with contextlib.suppress(json.JSONDecodeError):
            event = json.loads(line)
            report = event.get("usage_report") if isinstance(event, dict) else None
            if report is None and isinstance(event, dict) and isinstance(event.get("message"), dict):
                report = event["message"].get("usage_report")
            if isinstance(report, dict):
                windows = record_claude_report(report, account=identity, contract=contract)
    if windows is None:
        raise ValueError("/usageから構造化した利用枠を取得できない")
    return windows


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
        refresh_antigravity()
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        errors.append(f"agy: {type(error).__name__}: {error}")
    try:
        selected = claude_connection.observation_connection()
        refresh_claude(selected, environment, force=force)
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


def _antigravity_buckets() -> list[dict[str, Any]] | None:
    """`agy -p /usage`の系統ごとの枠を返す。agyがない時と取得を止めた環境ではNoneを返す。  pyfltr: allow-comment

    実測（agy 1.5.27、2026-12-10）では1回4〜5秒で、ターンを起動せず利用枠を消費しない。  pyfltr: allow-comment
    """
    if refresh_disabled():
        return None
    executable = shutil.which("agy")
    if executable is None:
        return None
    result = process_tree.run_with_timeout(
        [executable, "-p", "/usage", "--output-format=json"],
        env=antigravity_cli.launch_environment(os.environ),
        creationflags=antigravity_cli.CAPTURED_CREATIONFLAGS,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    if result.returncode:
        raise ValueError(f"Antigravityの利用枠を取得できません（終了{result.returncode}）")
    report = json.loads(result.stdout)
    command = report.get("command") if isinstance(report, dict) and report.get("status") == "SUCCESS" else None
    data = command.get("data") if isinstance(command, dict) and command.get("name") == "usage" else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        raise ValueError("Antigravityの構造化利用枠を取得できません")
    buckets = []
    for group in groups:
        name = _text(group.get("name")) if isinstance(group, dict) else None
        items = group.get("buckets") if name else None
        if not isinstance(items, list):
            continue
        models = antigravity_cli.group_models(_text(group.get("description")) or "")
        for item in items:
            if (
                not isinstance(item, dict)
                or not (bucket_id := _text(item.get("id")))
                or not (window := _text(item.get("window")))
                or not (label := _text(item.get("name")))
            ):
                continue
            fraction = item.get("remaining_fraction")
            remaining = _number(fraction, 1) if isinstance(fraction, (int, float)) and 0 <= fraction <= 1 else None
            reset = item.get("reset_time")
            try:
                resets_at = _timestamp(reset) if isinstance(reset, str) else None
            except OverflowError, OSError:
                resets_at = None
            buckets.append(
                {
                    "id": bucket_id,
                    "window": window,
                    "group": name,
                    "models": models,
                    "name": label,
                    "disabled": item.get("disabled") is True,
                    "remaining_fraction": remaining,
                    "resets_at": resets_at if resets_at and resets_at > 0 else None,
                }
            )
    if groups and not buckets:
        raise ValueError("Antigravityの利用枠に表示できる項目がありません")
    return buckets


def read_antigravity_usage() -> list[dict[str, Any]]:
    buckets = _antigravity_buckets()
    return [{key: bucket[key] for key in ("group", "name", "remaining_fraction", "resets_at")} for bucket in buckets or ()]


def refresh_antigravity() -> list[usage_observation.QuotaWindow]:
    """agyの利用枠を取得し、engine`agy`の観測として保存する。agyがなければ何もしない。  pyfltr: allow-comment

    系統名を`limit_name`、系統に属するモデル名を`group`（`,`区切り）、枠の識別子を`window_id`に置く。
    """
    buckets = _antigravity_buckets()
    if not buckets:
        return []
    now = time.time()
    windows = [
        usage_observation.QuotaWindow(
            "agy",
            antigravity_cli.USAGE_ACCOUNT,
            bucket["id"],
            None
            if bucket["disabled"] or bucket["remaining_fraction"] is None
            else _number((1 - bucket["remaining_fraction"]) * 100, 100),
            bucket["resets_at"],
            now,
            duration_seconds=_ANTIGRAVITY_DURATIONS.get(bucket["window"]),
            group=",".join(bucket["models"]) or None,
            limit_name=bucket["group"],
        )
        for bucket in buckets
    ]
    _store(windows)
    return windows


def antigravity_exhausted_until(model: str | None, *, now: float) -> float | None:
    """`model`の系統に残量0%で解除が未来の枠があれば、その解除時刻（複数なら最も遅いもの）を返す。  pyfltr: allow-comment

    観測のないモデルと系統の分からないモデルはNoneを返し、起動を試させる。
    該当する観測が`usage_observation.FRESH_SECONDS`より古ければ、早い回復を見落とさないよう`refresh_for_launch`で取り直してから判定する。
    """
    if not model:
        return None

    def exhausted() -> list[dict[str, Any]]:
        return [
            window
            for window in usage_observation.latest_windows("agy", antigravity_cli.USAGE_ACCOUNT)
            if model in str(window.get("group") or "").split(",")
            and isinstance(window.get("used_percent"), (int, float))
            and window["used_percent"] >= 100
            and isinstance(window.get("resets_at"), (int, float))
            and window["resets_at"] > now
        ]

    windows = exhausted()
    if (
        windows
        and min(float(window.get("observed_at") or 0.0) for window in windows) < now - usage_observation.FRESH_SECONDS
        and refresh_for_launch("agy", refresh_antigravity)
    ):
        windows = exhausted()
    return max((float(window["resets_at"]) for window in windows), default=None)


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
