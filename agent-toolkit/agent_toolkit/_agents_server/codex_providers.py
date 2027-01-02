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
    quota_recovery,
    runtime_environment,
)
from agent_toolkit._common.rejection import Check

if TYPE_CHECKING:
    from agent_toolkit._common.usage_allocation import ResetRight

_LOG = logging.getLogger("agent-toolkit.agents-server.codex")


@dataclasses.dataclass(frozen=True)
class ProviderSelection:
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
    quota: quota_recovery.Observation | None = None


def has_provider_configuration() -> bool:
    return connection_limit.current() is not None or codex_connection.managed()


def independent_api_auth(provider: dict[str, Any]) -> bool:
    return codex_connection.independent_api_auth(provider, runtime_environment.environment())


def ordered_entries(role: str) -> tuple[tuple[connection_limit.ConnectionKind, str], ...]:
    return api_credits.order(codex_connection.provider_entries(role), lambda item: item[0], engine="codex")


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


def _auth_failure(auth_error: Exception | None) -> StartCandidateUnavailable:
    detail = redact_diagnostic(str(auth_error)) or "利用枠からも作業領域を確認できません"
    return StartCandidateUnavailable(
        "Codex認証の照会が一時的に失敗しました。同じ接続指定で再試行できます。"
        f"（account/read: {type(auth_error).__name__}: {detail}）",
        scope="launch_engine",
        next_action="同じ接続指定で再試行し、続く場合は`codex login status`と`atk config usage`で認証と利用枠を確かめる",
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
        if isinstance(value, dict) and not isinstance(value.get("type"), str):
            raise ValueError("Codexの認証応答から認証の種類を判別できません")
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
        entries = ordered_entries(role)
    elif limit.prepaid:
        limit.require_match("codex", "subscription")
        entries = tuple(entry for entry in ordered_entries(role) if entry[0] != "payg")
        if primary is not None:
            matched = tuple(entry for entry in entries if entry[1] == primary)
            if not matched:
                raise ValueError(Check.AUTHORITY.explain("保存済みのCodex接続先が起点の接続指定と一致しません。"))
            entries = matched
        if auth_error is not None and quota_workspace is None and not any(kind == "credits" for kind, _ in entries):
            raise _auth_failure(auth_error) from None
    else:
        limit.require_match("codex", limit.kind)
        if limit.kind == "subscription" and auth_error is not None and quota_workspace is None:
            raise _auth_failure(auth_error) from None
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

    strict = limit is not None and (not limit.prepaid or primary is not None)
    available: list[str] = []
    for kind, candidate in entries:
        if candidate == primary and limit is None:
            continue
        state = usable(kind, candidate)
        if state is None:
            if strict or (primary is None and not available):
                raise _auth_failure(auth_error) from None
            break
        if not state and strict:
            raise ValueError(Check.AUTHORITY.explain(f"指定されたCodex接続 {kind} の認証を確認できません。"))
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
    quota = None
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
            if recovery_windows and binding is not None:
                weekly = codex_weekly.select_weekly(usage)
                if weekly.window is not None:
                    weekly_resets_at = weekly.window.resetsAt
                quota = codex_weekly.quota_observation(
                    usage,
                    binding.completed.observed_at,
                    connection=selected,
                    account=binding.account,
                    contract=binding.contract,
                )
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
        quota=quota,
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
    """権利ごとの対象窓はApp Serverの応答に無いため未取得（`None`）とし、期限の無い権利は期限を`None`にする。
    pyfltr: allow-comment(外部制約)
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


def connection_rejected(error: Any) -> bool:
    if not isinstance(error, dict):
        return False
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
