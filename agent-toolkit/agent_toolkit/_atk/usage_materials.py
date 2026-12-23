"""利用枠の配分を判断する材料（設定・残量・上限・需要・モデル一覧）を集める。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import time
from collections.abc import Mapping
from typing import NotRequired, TypedDict, cast

from agent_toolkit._atk import (
    config_resolution,
    config_settings,
    config_stage_models,
    usage_refresh,
)
from agent_toolkit._atk.usage_store import digest, local_store
from agent_toolkit._common import (
    antigravity_cli,
    claude_usage_limit,
    model_catalog,
    payg_budget,
    payg_spending,
    private_notes,
    stop_reasons,
    usage_demand,
    usage_forecast,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common import usage_allocation as allocation
from agent_toolkit._common import usage_permissions as permissions
lazy from agent_toolkit._atk.serve import entry_index
lazy from agent_toolkit._atk.wi import constants as wi_constants

CREDITS_KEYS = config_resolution.CREDITS_CONNECTION_KEYS
PAYG_KEYS = {"claude": "claude_payg_env", "codex": "codex_payg_provider"}

_DEPLETED_CREDITS_SECONDS = 6 * 3600
"""残高不足（402）を観測した特典を外す時間。

残高不足は入金まで直らないため、期間配分の見直しの時刻とは切り離して長く外す。
入金してから使えるようになるまでの遅れの上限でもある。  pyfltr: allow-comment
"""


def setting_sources() -> dict[str, str]:
    local = config_settings.local_setting_strings(config_settings.load_config_strict())
    shared = config_settings.shared_settings_path()
    if shared is not None:
        local.update(
            {
                key: value
                for key, value in config_settings.load_shared_settings(shared).items()
                if key in config_settings.SHARED_SETTING_KEYS
            }
        )
    return local


def _products(snapshot: allocation.Snapshot) -> dict[str, str]:
    current = {}
    for engine in ("codex", "claude", "agy"):
        if engine == "agy":
            identity = antigravity_cli.USAGE_ACCOUNT
        else:
            account = config_resolution.current_account(engine)
            if not account:
                continue
            identity = account.partition(":")[2]
        if engine == "codex":
            if not any(row.engine == engine and row.account == identity and row.windows for row in snapshot.observations):
                profile = usage_settings.read_metadata(engine)
                if (
                    profile.get("billing_account") != identity
                    or profile.get("account") != identity
                    or not usage_observation.latest_windows(engine, identity)
                ):
                    continue
        elif not usage_observation.latest_windows(
            engine, usage_settings.read_metadata("claude").get("account", "") if engine == "claude" else identity
        ):
            continue
        current[engine] = identity
    return current


def credits_available(key: str, snapshot: allocation.Snapshot | None = None) -> bool:
    if not key:
        return False
    account = "gemini:" + digest(key)
    now = time.time()
    return not any(
        window.rejected and window.resets_at is not None and window.resets_at > now
        for row in (snapshot or local_store().snapshot()).observations
        if row.engine == "agy" and row.account == account
        for window in row.windows or ()
    )


def observe_gemini_rejection(key: str) -> None:
    store = local_store()
    now = time.time()
    account = "gemini:" + digest(key)
    window = usage_observation.QuotaWindow("agy", account, "credits", None, now + _DEPLETED_CREDITS_SECONDS, now, rejected=True)
    store.record_observation(
        allocation.Observation(engine="agy", account=account, observed_at=now, windows=(window,)),
        commit_guard=lambda: contextlib.nullcontext(True),
    )


def _live(row: allocation.Permission, values: Mapping[str, str]) -> allocation.Permission:
    product = row.account.account.product
    if product == "agy":
        credits = credits_available(values.get("gemini_credits_api_key", ""))
        wallet = payg_budget.parse_account(values.get("gemini_payg_account", ""))
        budget = payg_budget.parse_budget(values.get("gemini_payg_weekly_budget_usd", "0"))
        refs = ["subscription"]
        if credits:
            refs.append("credits")
        if values.get("gemini_payg_api_key") and budget != 0 and config_resolution.payg_budget_status("gemini").allowed:
            refs.append("payg")
        return row.model_copy(
            update={
                "account": dataclasses.replace(row.account, credits=credits, payg=permissions.PaygPermission(wallet, budget)),
                "connection_refs": tuple(refs),
            }
        )
    if product not in payg_budget.ENGINES:
        return row
    wallet = payg_budget.parse_account(values.get(payg_budget.account_setting_key(product), ""))
    budget = payg_budget.parse_budget(values.get(payg_budget.budget_setting_key(product), "0"))
    table = config_settings.parse_account_settings(values.get("account_settings", "{}"), keep_unknown=True)
    row_settings = table.get(f"{product}:{row.account.account.identity}", {})

    return row.model_copy(
        update={
            "account": dataclasses.replace(
                row.account,
                subscription=True,
                credits=bool(values.get(CREDITS_KEYS[product])),
                payg=permissions.PaygPermission(wallet, budget),
            ),
            "connection_refs": tuple(
                kind
                for kind, present in (
                    ("subscription", True),
                    ("credits", values.get(CREDITS_KEYS[product])),
                    ("payg", values.get(PAYG_KEYS[product])),
                )
                if present
            ),
            "codex_auto_reset": product == "codex" and row_settings.get("codex_auto_reset") == "true",
        }
    )


def synchronize(store: allocation.Store) -> allocation.Snapshot:
    snapshot = store.snapshot()
    sources = setting_sources()
    products = _products(snapshot)
    temporary = usage_settings.temporary_settings()
    values = sources | {
        key: config_resolution.resolve_mutable_setting(key, local=sources, shared={}, temporary=temporary)
        for key in config_settings.PAYG_BUDGET_KEYS
        | config_settings.PAYG_ACCOUNT_KEYS
        | frozenset(CREDITS_KEYS.values())
        | frozenset(PAYG_KEYS.values())
    }
    if any(values.get(key) for key in ("gemini_credits_api_key", "gemini_payg_api_key")):
        products["agy"] = antigravity_cli.USAGE_ACCOUNT
    existing = {row.account.account: row for row in snapshot.permissions}
    for product, identity in products.items():
        account = permissions.Account(product, identity)
        if account not in existing:
            existing[account] = allocation.Permission(
                account=permissions.Permissions(account, subscription=True, credits=False),
                connection_refs=("subscription",),
            )
    cutover = snapshot.cutover
    rows = tuple(_live(row, values) for row in existing.values())
    if cutover is None:
        models = []
        for key, default in config_settings.MODEL_DEFAULTS.items():
            value = sources.get(key, default)
            try:
                config_settings.validate_stage_model_candidates(value)
            except ValueError:
                value = default
            models.append((cast("allocation.Stage", key.removesuffix("_model")), value))
        cutover = allocation.Cutover(
            source_revision=digest(models),
            generation=1,
            members=("local",),
            initial_models=tuple(models),
            baseline_permissions=rows,
        )
    if snapshot.cutover != cutover or snapshot.permissions != rows:
        if not store.update_permissions(snapshot.revisions.permission, lambda _: (cutover, rows)):
            return synchronize(store)
        snapshot = store.snapshot()
    return snapshot


def model_inputs(
    snapshot: allocation.Snapshot,
) -> tuple[dict[str, model_catalog.Catalog | None], list[allocation.ModelObservation]]:
    catalogs = {engine: model_catalog.cached(engine) for engine in ("codex", "agy")}
    rows = []
    for row in snapshot.permissions:
        account = row.account.account
        engine = account.product
        if not account.identity or engine not in {"codex", "claude", "agy"}:
            continue
        current = f"agy:{antigravity_cli.USAGE_ACCOUNT}" if engine == "agy" else config_resolution.current_account(engine)
        if current != f"{engine}:{account.identity}":
            continue
        for kind in row.connection_refs:
            scope = config_stage_models.connection_scope(engine, kind)
            rejected = stop_reasons.rejected_models(scope)
            key = engine if kind == "subscription" else f"{engine}:{kind}"
            if kind != "subscription" and engine != "claude":
                catalogs[key] = config_stage_models.connection_catalog(engine, kind, fetch=False)
            catalog = catalogs.get(key)
            rows.append(
                allocation.ModelObservation(
                    engine=engine,
                    account=account.identity,
                    connection=kind,
                    observed_at=time.time(),
                    models=tuple(sorted(set(catalog) - rejected)) if catalog is not None else None,
                    rejected_models=tuple(sorted(rejected)),
                )
            )
    return catalogs, rows


def review_materials(
    snapshot: allocation.Snapshot,
    inputs: tuple[dict[str, model_catalog.Catalog | None], list[allocation.ModelObservation]] | None = None,
) -> allocation.Materials:
    """見直しの契機になる値を集める。  pyfltr: allow-comment

    手動の利用の履歴、全体のモデル一覧、5時間枠の切り替わりは、通常の利用で動き続けるため含めない。
    """
    now = time.time()
    facts: dict[str, str | None] = {
        "permissions": _fact([_steady_permission(row) for row in snapshot.permissions]),
        "payg gemini": _fact(_gemini_payg_left()),
        "work": _fact(snapshot.work_revision or ""),
    }
    if snapshot.cutover is not None and snapshot.cutover.temporary_until is not None:
        facts["temporary"] = _fact(snapshot.cutover.temporary_until <= now)
    for engine in ("claude", "codex"):
        facts[f"account {engine}"] = config_resolution.current_account(engine)
    for row in snapshot.observations:
        name = f"{row.engine} {row.account}"
        facts[f"contract {name}"] = row.contract
        facts[f"seat {name}"] = row.seat
        rights = [right for right in row.reset_rights or () if right.expires_at is None or right.expires_at > now]
        if row.reset_count is not None or row.reset_rights is not None:
            facts[f"reset rights {name}"] = _fact([row.reset_count, len(rights)])
    for engine, account in _window_accounts():
        if engine == "claude" and (seen := usage_observation.latest_windows(engine, account)):
            facts[f"contract {engine}"] = max(seen, key=lambda row: row["observed_at"])["contract"] or None
    catalogs, rows = inputs if inputs is not None else model_inputs(snapshot)
    for row in rows:
        catalog = catalogs.get(row.engine if row.connection == "subscription" else f"{row.engine}:{row.connection}")
        facts[f"models {row.engine}:{row.connection}"] = _usable_models(row, catalog)
    return allocation.Materials(at=now, facts=facts, windows=_window_materials(now) | _wallet_materials(snapshot, now))


def _steady_permission(row: allocation.Permission) -> dict[str, object]:
    """仮計上で変わるGeminiの従量課金の接続を除いて、許可を表す。  pyfltr: allow-comment"""
    fields = row.model_dump(mode="json")
    if row.account.account.product == "agy":
        fields["connection_refs"] = [kind for kind in row.connection_refs if kind != "payg"]
    return fields


def _gemini_payg_left() -> bool:
    """起動と終了のたびに増減する仮計上を除いて、Geminiの従量課金を使えるかを返す。  pyfltr: allow-comment"""
    if not config_resolution.resolve_mutable_setting("gemini_payg_api_key"):
        return False
    status = config_resolution.payg_budget_status("gemini")
    # 仮計上は、それを除けば許可される時だけ状態に入る。  # pyfltr: allow-comment
    return (status.allowed or status.reserved_usd > 0) and not payg_spending.default().exhausted(status)


def _fact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _usable_models(row: allocation.ModelObservation, catalog: model_catalog.Catalog | None) -> str | None:
    """工程の既定の系列のうち、この接続で使えるモデルを返す。一覧を取得できていなければ`None`。  pyfltr: allow-comment"""
    defaults = {
        (engine, model)
        for value in config_settings.MODEL_DEFAULTS.values()
        for engine, model, _ in map(config_stage_models.parse_stage_model, value.split(","))
        if engine == row.engine
    }
    if row.engine == "claude":
        names = {model for _, model in defaults}
    elif catalog is None:
        return None
    else:
        families = {config_resolution.model_family(*default) for default in defaults}
        names = {name for name in catalog if config_resolution.model_family(row.engine, name) in families}
    return _fact(sorted(names - set(row.rejected_models)))


def _window_materials(now: float) -> dict[str, allocation.WindowMaterial]:
    latest: dict[str, usage_observation.StoredWindow] = {}
    for engine, account in _window_accounts():
        for row in usage_observation.latest_windows(engine, account):
            if row["used_percent"] is None and not row["rejected"]:
                continue
            kind = claude_usage_limit.REPORT_WINDOWS.get(row["window_id"], (row["window_id"],))[0]
            name = f"window {engine} {account} {kind} {row['scope']}"
            if name not in latest or latest[name]["observed_at"] < row["observed_at"]:
                latest[name] = row
    return {name: _window_material(row, now) for name, row in latest.items()}


def _wallet_materials(snapshot: allocation.Snapshot, now: float) -> dict[str, allocation.WindowMaterial]:
    """上限のある従量課金の週予算を、週の枠と同じ形にする。  pyfltr: allow-comment"""
    found = {}
    for engine, status in wallet_rows(snapshot).items():
        if status.unlimited or not status.budget_usd:
            continue
        used = 100 * status.used_usd / status.budget_usd
        start = status.week_start.timestamp()
        exhausted = payg_spending.default().exhausted(status)
        found[f"budget {engine}"] = allocation.WindowMaterial(
            resets_at=start + usage_forecast.WEEK_SECONDS,
            exhausted=exhausted,
            pace=None if exhausted else used - 100 * (now - start) / usage_forecast.WEEK_SECONDS,
        )
    return found


def _window_material(row: usage_observation.StoredWindow, now: float) -> allocation.WindowMaterial:
    used, resets_at = row["used_percent"], row["resets_at"]
    live = resets_at is None or resets_at > now
    exhausted = live and (bool(row["rejected"]) or (used is not None and used >= 100))
    duration = row.get("duration_seconds") or usage_forecast.window_duration_seconds(row["window_id"])
    long = duration is not None and duration >= usage_forecast.WEEK_SECONDS
    if not long or resets_at is None or not live or (used == 0 and not exhausted):
        return allocation.WindowMaterial(exhausted=exhausted)
    pace = None
    if used is not None and not exhausted:
        pace = used - 100 * (1 - (resets_at - row["observed_at"]) / duration)
    return allocation.WindowMaterial(resets_at=resets_at, exhausted=exhausted, pace=pace)


def load_model_catalogs() -> None:
    if not usage_refresh.refresh_disabled():
        config_stage_models.refresh_model_catalogs()


class DemandWindow(TypedDict):
    window_id: str
    scope: str
    used_percent: float | None
    rejected: bool
    resets_at: float | None
    contract: str


def _window_accounts() -> list[tuple[allocation.Engine, str]]:
    accounts: tuple[tuple[allocation.Engine, str | None], ...] = (
        ("claude", usage_settings.read_metadata("claude").get("account")),
        ("codex", usage_settings.read_metadata("codex").get("billing_account")),
        ("agy", antigravity_cli.USAGE_ACCOUNT),
    )
    return [(engine, account) for engine, account in accounts if account]


def quota_windows() -> dict[str, list[DemandWindow]]:
    return {
        engine: [
            {
                "window_id": row.get("window_id"),
                "scope": row.get("scope"),
                "used_percent": row.get("used_percent"),
                "rejected": row.get("rejected"),
                "resets_at": row.get("resets_at"),
                "contract": row.get("contract"),
            }
            for row in usage_observation.latest_windows(engine, account)
        ]
        for engine, account in _window_accounts()
    }


def wallet_rows(snapshot: allocation.Snapshot) -> dict[str, payg_budget.PaygBudgetStatus]:
    result = {}
    for row in snapshot.permissions:
        engine = row.account.account.product
        if engine == "agy" and "payg" in row.connection_refs:
            result["gemini"] = config_resolution.payg_budget_status("gemini")
            continue
        if engine not in payg_budget.ENGINES or "payg" not in row.connection_refs:
            continue
        if not row.account.payg or row.account.payg.weekly_budget_usd == 0:
            continue
        if config_resolution.current_account(engine) != f"{engine}:{row.account.account.identity}":
            continue
        result[engine] = config_resolution.payg_budget_status(engine)
    return result


class _DemandForecast(usage_demand.Demand):
    manual_estimate_with_buffer_usd: NotRequired[float | None]
    payg_covers_history: NotRequired[bool]


class WalletView(TypedDict):
    used_usd: float
    reserved_usd: float
    margin_usd: float
    shared: bool
    remaining_after_margin_usd: float | None


class DemandView(TypedDict):
    claude: _DemandForecast
    wallets: dict[str, WalletView]
    windows: dict[str, list[DemandWindow]]


def demand_view(statuses: dict[str, payg_budget.PaygBudgetStatus]) -> DemandView:
    forecast: _DemandForecast = {**usage_demand.forecast()}
    wallets: dict[str, WalletView] = {}
    for engine, status in statuses.items():
        available = status.allowed and not status.requires_shared_authority
        remaining = status.remaining_usd
        wallets[engine] = {
            "used_usd": status.used_usd,
            "reserved_usd": status.reserved_usd,
            "margin_usd": status.margin_usd,
            "shared": status.requires_shared_authority,
            "remaining_after_margin_usd": (
                max(0.0, remaining - status.margin_usd - status.reserved_usd) if remaining is not None else None
            ),
        }
        if engine == "claude":
            estimate = payg_spending.default().estimate_usd("claude", None, "cli")
            slots = forecast["matching_half_hours"]
            cost = estimate * (max(slots, forecast["manual_half_hours_last_day"]) + 1) if estimate and slots else None
            forecast["manual_estimate_with_buffer_usd"] = cost
            forecast["payg_covers_history"] = bool(
                available
                and cost is not None
                and (
                    status.unlimited or (remaining is not None and remaining >= cost + status.reserved_usd + status.margin_usd)
                )
            )
    forecast.setdefault("payg_covers_history", False)
    return {"claude": forecast, "wallets": wallets, "windows": quota_windows()}


def active_wi_rows() -> list[dict[str, str | None]] | None:
    try:
        notes = private_notes.default_private_notes()
        if not notes.is_dir():
            return []
        entries, _ = entry_index.EntryIndex(notes).scan((wi_constants.WI_STATE_PROCESSING,))
    except OSError, ValueError:
        return None
    return [
        {
            "filename": entry.path.name,
            "target_repo": str(repo) if isinstance(repo := entry.metadata.get("target_repo"), str) and repo else None,
            "type": entry.kind,
            "summary": next((line.strip() for line in entry.body.splitlines() if line.strip()), "")[:200],
        }
        for entry in sorted(entries, key=lambda item: item.path.name)
    ]


def codex_weekly_end(account: str, now: float | None = None) -> float | None:
    """今のCodexアカウントで観測した週の窓の解除予定を返す。  pyfltr: allow-comment

    別のアカウントか未観測、解除予定が過去なら`None`。
    """
    current = time.time() if now is None else now
    if config_resolution.current_account("codex") != f"codex:{account}":
        return None
    window = usage_forecast.codex_weekly_window(usage_observation.snapshot(), usage_settings.read_metadata("codex"))
    end = window.get("resets_at") if window is not None else None
    if not isinstance(end, int | float) or isinstance(end, bool) or end <= current:
        return None
    return float(end)
