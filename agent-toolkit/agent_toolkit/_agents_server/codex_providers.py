"""Codex接続先の実効設定・認証境界と有限な代替候補を解釈する。

Codex CLI 0.162.0のconfig/read・account/read・account/rateLimits/readの
公開schemaを入力契約とする。資格情報を複製せず、Codexが持つprovider定義を使う。
種別とprovider IDの対応は`agent_toolkit._atk.codex_connection`が設定から解決する。
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import logging
import math
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from agent_toolkit._agents_server import api_credits, codex_quota, engine_availability
from agent_toolkit._agents_server.codex_protocol import StartCandidateUnavailable, redact_diagnostic
from agent_toolkit._agents_server.file_operations import run_file_operation
from agent_toolkit._atk import codex_connection, config_resolution, usage_refresh
from agent_toolkit._common import (
    codex_fast_mode,
    codex_usage_limit,
    codex_weekly,
    connection_limit,
    quota_failure,
    runtime_environment,
)
from agent_toolkit._common.rejection import Check

if TYPE_CHECKING:
    from agent_toolkit._common.usage_allocation import ResetRight

CONTINUE_PROMPT = "以前の会話と実行結果を確認し、完了済みの操作を繰り返さず、未完了の作業を続けて所定の返却形式を返せ。"
_LOG = logging.getLogger("agent-toolkit.agents-server.codex")


def recovered_window(used: object, resets_at: object, observed_at: float) -> bool:
    return (
        isinstance(used, (int, float))
        and not isinstance(used, bool)
        and 0 <= used < 100
        and isinstance(resets_at, (int, float))
        and not isinstance(resets_at, bool)
        and observed_at < resets_at < float("inf")
    )


def same_or_next_window(previous_reset: int | float, current_reset: int | float, observed_at: float) -> bool:
    return observed_at < current_reset and (
        current_reset == previous_reset or (current_reset > previous_reset and observed_at >= previous_reset)
    )


def recovered_subscription_windows(bucket: dict[str, Any], weekly_id: str, observed_at: float) -> bool:
    weekly_name, short_name = ("primary", "secondary") if weekly_id == "codex:primary" else ("secondary", "primary")
    weekly, short = bucket.get(weekly_name), bucket.get(short_name)
    return (
        isinstance(weekly, dict)
        and weekly.get("windowDurationMins") == 10080
        and recovered_window(codex_usage_limit.used_percent(weekly), weekly.get("resetsAt"), observed_at)
        and isinstance(short, dict)
        and short.get("windowDurationMins") == 300
        and recovered_window(codex_usage_limit.used_percent(short), short.get("resetsAt"), observed_at)
    )


@dataclasses.dataclass(frozen=True)
class ProviderSelection:
    """実効接続先と、通常接続がChatGPT認証を使うかの判定。

    `candidates`は使用順で`primary`より後ろにある利用可能なprovider ID、`diagnostics`は候補から除いた理由である。
    `usage_limit_resets_at`は枯渇した利用枠の解除予定（UNIX秒）で、取得できない場合は`None`である。
    """

    primary: str
    subscription: bool
    candidates: tuple[str, ...]
    ordinary_usage_allowed: bool | None = None
    usage_limit_type: str | None = None
    diagnostics: tuple[str, ...] = ()
    usage_limit_resets_at: int | None = None
    auth: dict[str, Any] | None = dataclasses.field(default=None, repr=False, compare=False)
    quota_workspace: str | None = dataclasses.field(default=None, repr=False, compare=False)
    auth_observed_at: datetime.datetime | None = dataclasses.field(default=None, repr=False, compare=False)
    weekly_resets_at: int | None = None
    ordinary_windows_clear: bool = False
    short_resets_at: int | None = None


def has_provider_configuration() -> bool:
    return connection_limit.current() is not None or codex_connection.managed()


def independent_api_auth(provider: dict[str, Any]) -> bool:
    """ChatGPT認証を要求せず、接続先自身のAPI認証が与えられているかを返す。

    認証の内容は呼び出し元へ返さず、環境変数をCodexの子プロセスが解決する既存方式を保つ。
    """
    return codex_connection.independent_api_auth(provider, runtime_environment.environment())


def _entry_kind(entry: tuple[connection_limit.ConnectionKind, str]) -> connection_limit.ConnectionKind:
    return entry[0]


class NoAvailableProvider(ValueError):
    pass


def unavailable_message(diagnostics: list[str]) -> str:
    kinds, reason = config_resolution.allocation_with_reason("codex")
    if kinds != {"payg", "subscription", "credits"}:
        diagnostics.append(config_resolution.ALLOCATION_DENIAL)
    if reason is not None:
        detail = {
            "continuation_unknown": "サブスクリプション枯渇後の課金先が不明",
            "forbidden": "支払い区分の利用が許可されていない",
        }.get(reason.value, "サブスクリプションの利用条件を確認できない")
        diagnostics.append(f"{detail}（{reason.value}）")
    return (
        "Codexの利用可能な接続がありません。"
        + "".join(f"{message}。" for message in diagnostics)
        + "`codex_credits_provider`・`codex_payg_provider`・`codex_payg_weekly_budget_usd`と認証を確認する"
    )


async def select(
    request: Callable[..., Awaitable[dict[str, Any]]],
    cwd: str,
    *,
    primary: str | None = None,
    role: config_resolution.ConnectionRole = "delegate",
    client: Any = None,
    recovery_windows: bool = False,
    project_allocation: bool = False,
) -> ProviderSelection:
    """cwdを含むCodex設定と現在の認証種別から、役割の使用順に沿って接続先を選ぶ。

    `primary`を渡す継続の会話はそのproviderを使い続け、後続候補だけを使用順から求める。
    委譲先では、APIクレジットの残高不足を観測してから1時間は`credits`を使用順の後ろへ回す。
    `recovery_windows`は、利用上限の回復の確認に使う週次・短期の窓の解除時刻を求める。 pyfltr: allow-comment
    """
    # 課金先の観測の取り直しはapp-serverを起動しうるため、同期の許可判定より先にループの外で行う。  pyfltr: allow-comment
    await run_file_operation(config_resolution.allocation_kinds, "codex")
    response = await codex_fast_mode.read_with_retry(request, "config/read", {"cwd": cwd, "includeLayers": False})
    effective = response.get("config")
    if not isinstance(effective, dict):
        raise ValueError("Codexの実効接続先設定を取得できません")
    providers = effective.get("model_providers", {})
    providers = providers if isinstance(providers, dict) else {}
    quota_workspace = None
    usage = None
    auth_error = None
    account_read: codex_quota.Read | None = None
    tracked = getattr(client, "request_quota", None)

    async def read_account(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal account_read
        account_read = await tracked(method, params) if tracked is not None else None
        result = account_read.result if account_read is not None else await request(method, params)
        value = result.get("account")
        if "account" not in result or (value is not None and not isinstance(value, dict)):
            raise ValueError("Codexの認証応答にアカウントがありません")
        return result

    try:
        auth = await codex_fast_mode.read_with_retry(read_account, "account/read", {"refreshToken": False})
    except (OSError, RuntimeError, ValueError) as error:
        usage = await codex_fast_mode.read_workspace_quota(request)
        quota_workspace = codex_fast_mode.quota_workspace_id(usage)
        auth_error = error
        auth = {}
    auth_observed_at = datetime.datetime.now(datetime.UTC)
    account = auth.get("account")
    account_type = "chatgpt" if quota_workspace is not None else account.get("type") if isinstance(account, dict) else None
    limit = connection_limit.current()
    if limit is None:
        entries = codex_connection.provider_entries(role)
        if role == "delegate":
            entries = api_credits.order(entries, _entry_kind, engine="codex")
    else:
        limit.require_match("codex", limit.kind)
        provider = codex_connection.configured_provider(limit.kind)
        if primary is not None and provider != primary:
            raise ValueError(Check.AUTHORITY.explain("保存済みのCodex接続先が起点の接続指定と一致しません。"))
        entries = ((limit.kind, provider),)
    diagnostics: list[str] = []

    def requires_subscription(candidate: str) -> bool:
        definition = providers.get(candidate, {})
        return isinstance(definition, dict) and bool(definition.get("requires_openai_auth", candidate == "openai"))

    if auth_error is None:
        await codex_fast_mode.observe_selection_auth(
            tuple(candidate for kind, candidate in entries if kind == "subscription" and requires_subscription(candidate)),
            auth,
            auth_observed_at,
        )

    def usable(kind: connection_limit.ConnectionKind, candidate: str) -> bool | None:
        if kind == "subscription":
            if not requires_subscription(candidate):
                return False
            if auth_error is not None:
                return True if quota_workspace is not None else None
            if account_type != "chatgpt":
                if account_type is not None and codex_connection.API_KEY_SUBSCRIPTION_DIAGNOSTIC not in diagnostics:
                    diagnostics.append(codex_connection.API_KEY_SUBSCRIPTION_DIAGNOSTIC)
                    _LOG.warning(codex_connection.API_KEY_SUBSCRIPTION_DIAGNOSTIC)
                return False
            return True
        definition = providers.get(candidate)
        if isinstance(definition, dict) and independent_api_auth(definition):
            return True
        if candidate == "openai":
            return None if auth_error is not None and quota_workspace is None else account_type == "apiKey"
        _LOG.info("Codex接続先を除外しました: provider=%s reason=undefined_or_no_independent_api_auth", candidate)
        return False

    if limit is not None and usable(*entries[0]) is not True:
        raise ValueError(Check.AUTHORITY.explain(f"指定されたCodex接続 {limit.kind} の認証を確認できません。"))

    available: list[str] = []
    for kind, candidate in entries:
        if candidate == primary:
            continue
        state = usable(kind, candidate)
        if state is None:
            if primary is None and not available:
                raise StartCandidateUnavailable(
                    "現在のCodex認証を確認できないため、接続先を選べない"
                    f"（account/read: {type(auth_error).__name__}: {redact_diagnostic(str(auth_error))}）",
                    scope="launch_engine",
                    next_action="`codex login status`と`atk config usage`でCodexの認証と利用枠を確かめる",
                ) from auth_error
            break
        if state:
            available.append(candidate)
    if primary is None:
        if not available:
            if config_resolution.PAYG_MODE.get() == "exclude" and any(
                usable(kind, candidate) is True for kind, candidate in codex_connection.provider_entries(role, payg_mode="only")
            ):
                raise StartCandidateUnavailable(
                    "Codexのサブスクリプション接続が無いため1巡目では起動せず、他候補を先に試す",
                    scope="launch_engine",
                )
            raise NoAvailableProvider(unavailable_message(diagnostics))
        selected = available[0]
        remainder = available[1:]
    else:
        selected = primary
        remainder = [candidate for candidate in available if candidate != primary]
    subscription = requires_subscription(selected) and account_type == "chatgpt"
    allowed = None
    usage_limit_type = None
    usage_limit_resets_at = None
    weekly_resets_at = None
    ordinary_windows_clear = False
    short_resets_at = None
    prior_binding = client.quota_binding if tracked is not None else None
    if tracked is not None:
        client.quota_binding = None
    if subscription:
        limits_read = None
        if usage is None:
            try:
                limits_read = await tracked("account/rateLimits/read", {}) if tracked is not None else None
                usage = limits_read.result if limits_read is not None else await request("account/rateLimits/read", {})
            except RuntimeError, OSError:
                usage = {}

        completed = codex_quota.completed_pair(account_read, limits_read)
        current_pair = completed is not None and completed.generation == client.quota_generation
        binding = binding_from_reads(account_read, limits_read) if current_pair else None
        active_id = quota_workspace or codex_fast_mode.workspace_id(auth)
        snapshot_id = usage.get("accountId")
        if snapshot_id is None or active_id is not None and snapshot_id == active_id:
            if usage and quota_workspace is None and (tracked is None or (current_pair and usage_matches_account(auth, usage))):
                await run_file_operation(
                    usage_refresh.record_codex,
                    usage,
                    account=usage_refresh.codex_account(auth),
                    permission_account=usage_refresh.codex_permission_account(auth),
                    contract=str(account.get("planType") or "") if isinstance(account, dict) else "",
                    observed_at=completed.observed_at if completed is not None else None,
                )
            if binding is not None:
                if project_allocation and account_read is not None and limits_read is not None:
                    await record_allocation(client, account_read, limits_read)
                await publish_quota_binding(client, binding, prior=prior_binding)
            value = usage.get("ordinaryUsageAllowed")
            allowed = value if isinstance(value, bool) else None
            buckets = usage.get("rateLimitsByLimitId")
            bucket = buckets.get("codex") if isinstance(buckets, dict) else usage.get("rateLimits")
            limit = codex_usage_limit.from_rate_limits(bucket)
            if recovery_windows and binding is not None and isinstance(bucket, dict):
                weekly = codex_weekly.select_weekly(usage)
                if weekly.window is not None:
                    weekly_resets_at = weekly.window.resetsAt
                    observed_at = binding.completed.observed_at
                    ordinary_windows_clear = (
                        allowed is not False
                        and usage.get("spendControlReached") is not True
                        and bucket.get("spendControlReached") is not True
                        and weekly.window_id is not None
                        and recovered_subscription_windows(bucket, weekly.window_id, observed_at)
                    )
                    if ordinary_windows_clear:
                        short_name = "secondary" if weekly.window_id == "codex:primary" else "primary"
                        short_reset = bucket[short_name]["resetsAt"]
                        if isinstance(short_reset, int) and not isinstance(short_reset, bool):
                            short_resets_at = short_reset
            if allowed is None and limit.limit_type is not None:
                allowed = False
            usage_limit_type, usage_limit_resets_at = limit.limit_type, limit.resets_at
    return ProviderSelection(
        selected,
        subscription,
        tuple(remainder),
        ordinary_usage_allowed=allowed,
        usage_limit_type=usage_limit_type,
        diagnostics=tuple(diagnostics),
        usage_limit_resets_at=usage_limit_resets_at,
        auth=auth,
        quota_workspace=quota_workspace,
        auth_observed_at=auth_observed_at,
        weekly_resets_at=weekly_resets_at,
        ordinary_windows_clear=ordinary_windows_clear,
        short_resets_at=short_resets_at,
    )


def binding_from_reads(
    account_read: codex_quota.Read | None, limits_read: codex_quota.Read | None
) -> codex_quota.Binding | None:
    completed = codex_quota.completed_pair(account_read, limits_read)
    if completed is None or account_read is None or limits_read is None:
        return None
    auth, raw = account_read.result, limits_read.result
    account = auth.get("account")
    contract = account.get("planType") if isinstance(account, dict) and account.get("type") == "chatgpt" else None
    if not isinstance(contract, str) or not contract or contract.startswith("unknown"):
        return None
    workspace = codex_fast_mode.workspace_id(auth)
    identity = workspace or usage_refresh.codex_permission_account(auth)
    if not identity or not usage_matches_account(auth, raw):
        return None
    by_id = raw.get("rateLimitsByLimitId")
    bucket = by_id.get("codex") if isinstance(by_id, dict) else raw.get("rateLimits")
    if not isinstance(bucket, dict) or bucket.get("planType") not in (None, contract):
        return None
    try:
        weekly = codex_weekly.select_weekly(raw)
    except ValueError:
        return None
    return codex_quota.Binding(identity, contract, completed, weekly.window_id)


def usage_matches_account(auth: dict[str, Any], usage: dict[str, Any]) -> bool:
    identity = codex_fast_mode.workspace_id(auth) or usage_refresh.codex_permission_account(auth)
    return all(value is None or value == identity for value in (usage.get("accountId"), codex_fast_mode.workspace_id(usage)))


def reset_inventory(raw: dict[str, Any]) -> tuple[int | None, tuple[ResetRight, ...] | None]:
    """利用枠の応答から、リセット権の在庫数と使用できる権利の一覧を読む。  pyfltr: allow-comment

    応答に在庫が無い場合と形が読めない場合は、在庫0と区別して`None`を返す。
    権利ごとの対象窓はApp Serverの応答に無いため未取得（`None`）とし、期限の無い権利は期限を`None`にする。
    """
    from agent_toolkit._common import usage_allocation

    inventory = raw.get("rateLimitResetCredits")
    if not isinstance(inventory, dict):
        return None, None
    count = inventory.get("availableCount")
    counted = count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None
    items = inventory.get("credits")
    if not isinstance(items, list):
        return counted, None
    rights = []
    for item in items:
        if not isinstance(item, dict) or item.get("status") != "available":
            continue
        kind, reference, expiry = item.get("resetType"), item.get("id"), item.get("expiresAt")
        if not isinstance(kind, str) or not kind.strip():
            continue
        rights.append(
            usage_allocation.ResetRight(
                kind=kind,
                reference=reference if isinstance(reference, str) and reference.strip() else None,
                expires_at=float(expiry) if type(expiry) in (int, float) and math.isfinite(expiry) else None,
            )
        )
    return counted, tuple(rights)


async def record_allocation(client: Any, account: codex_quota.Read, limits: codex_quota.Read) -> None:
    binding = binding_from_reads(account, limits)
    if binding is None or binding.weekly_id is None or not hasattr(client, "record_allocation"):
        return
    workspace = codex_fast_mode.workspace_id(account.result)
    if (
        not workspace
        or workspace.strip() != workspace
        or workspace == "unknown"
        or workspace.startswith("unknown:")
        or limits.result.get("accountId") != workspace
        or account.result.get("accountId", workspace) != workspace
        or account.started is None
        or account.completed is None
        or limits.started is None
        or not account.started.observed_at
        <= account.completed.observed_at
        <= limits.started.observed_at
        <= binding.completed.observed_at
    ):
        return
    from agent_toolkit._common import usage_allocation

    try:
        windows = usage_refresh.codex_allocation_windows(
            limits.result, account=workspace, contract=binding.contract, observed_at=binding.completed.observed_at
        )
        reset_count, reset_rights = reset_inventory(limits.result)
        observation = usage_allocation.Observation(
            engine="codex",
            account=workspace,
            contract=binding.contract,
            observed_at=binding.completed.observed_at,
            windows=windows,
            reset_rights=reset_rights,
            reset_count=reset_count,
        )
        await client.record_allocation(binding.completed.generation, observation.model_dump_json())
    except KeyError, OSError, RuntimeError, EOFError, ValueError:
        _LOG.warning("期間配分用のCodex利用枠の観測を保存できません")


async def recover_quota(client: Any, *, timeout: float) -> None:
    async with asyncio.timeout(timeout):
        account = await client.request_quota("account/read", {"refreshToken": False})
        windows = await client.request_quota("account/rateLimits/read", {})
    binding = binding_from_reads(account, windows)
    if binding is None or binding.completed.generation != client.quota_generation:
        return
    await run_file_operation(
        usage_refresh.record_codex,
        windows.result,
        account=binding.account,
        contract=binding.contract,
        permission_account=usage_refresh.codex_permission_account(account.result),
        observed_at=binding.completed.observed_at,
    )
    await publish_quota_binding(client, binding)


async def publish_quota_binding(client: Any, binding: codex_quota.Binding, *, prior: codex_quota.Binding | None = None) -> None:
    if binding.completed.generation != client.quota_generation:
        return
    newer = client.quota_binding
    if newer is not None and newer.completed.sequence > binding.completed.sequence:
        return
    since = binding.completed.observed_at
    for earlier in (prior, newer):
        if (
            earlier is not None
            and earlier.completed.generation == binding.completed.generation
            and (earlier.account, earlier.contract, earlier.weekly_id) == (binding.account, binding.contract, binding.weekly_id)
        ):
            since = min(since, earlier.activity_since if earlier.activity_since is not None else earlier.completed.observed_at)
    binding = dataclasses.replace(binding, activity_since=since)
    client.quota_binding = binding
    pending = tuple(client.quota_pending)
    client.quota_pending.clear()
    for observation in pending:
        if binding.accepts(observation.position) and observation.position.generation == client.quota_generation:
            await accept_quota_notification(client, binding, observation)


async def accept_quota_notification(client: Any, binding: codex_quota.Binding, observation: codex_quota.Notification) -> None:
    admit = getattr(client, "admit_quota_notification", None)
    if admit is not None and not await admit(observation.position.generation):
        return
    if client.quota_binding is not binding or observation.position.generation != client.quota_generation:
        return
    await record_quota_notification(binding, observation)


async def record_quota_notification(binding: codex_quota.Binding, observation: codex_quota.Notification) -> None:
    try:
        await run_file_operation(
            usage_refresh.record_codex_notification,
            observation.params,
            account=binding.account,
            contract=binding.contract,
            observed_at=observation.position.observed_at,
        )
    except (OSError, ValueError, OverflowError) as error:
        _LOG.warning("Codexの利用枠の観測を省略する: %s", error)


def fallback_failure(error: Any, *, subscription: bool) -> bool:
    """サブスクリプションの接続先では利用上限の失敗だけを、移行済みAPIの接続先では候補が受け付けなかった失敗も、次の候補へ進む失敗と判定する。"""
    if not isinstance(error, dict):
        return False
    if subscription:
        return error.get("codexErrorInfo") == "usageLimitExceeded"
    info = error.get("codexErrorInfo")
    if isinstance(info, dict):
        return any(
            isinstance(detail, dict) and detail.get("httpStatusCode") in engine_availability.ENGINE_UNAVAILABLE_API_ERROR_STATUS
            for detail in info.values()
        )
    return (
        engine_availability.error_info_reason(error) is not None
        or engine_availability.rejected_parameter(error) == "model"
        or engine_availability.unavailable_api_status(error) is not None
        or error.get("codexErrorInfo") == quota_failure.CODEX_UNAUTHORIZED
    )
