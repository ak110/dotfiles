"""利用枠の配分を判断する材料（設定・残量・上限・需要・モデル一覧）を集める。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import dataclasses
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast

from agent_toolkit._atk import (
    config_resolution,
    config_settings,
    config_stage_models,
    payg_remote,
    usage_refresh,
)
from agent_toolkit._atk.usage_store import digest, local_store
from agent_toolkit._common import (
    antigravity_cli,
    model_catalog,
    payg_budget,
    payg_spending,
    payg_wallet,
    private_notes,
    unavailable_candidates,
    usage_demand,
    usage_forecast,
    usage_observation,
    usage_settings,
)
from agent_toolkit._common import usage_allocation as allocation
from agent_toolkit._common import usage_permissions as permissions
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk.serve import entry_index
lazy from agent_toolkit._atk.wi import constants as wi_constants

_REPUTATION = Path(__file__).resolve().parents[2] / "skills/delegate/references/model-reputation.md"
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


_DEPLETED_CREDITS_SECONDS = 6 * 3600
"""残高不足（402）を観測した特典を外す時間。

残高不足は入金まで直らないため、期間配分の見直しの時刻とは切り離して長く外す。
入金してから使えるようになるまでの遅れの上限でもある。  pyfltr: allow-comment
"""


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
        if not store.update_permissions(
            snapshot.revisions.permission, lambda current: (cutover, rows) if current.revisions == snapshot.revisions else None
        ):
            raise ValueError(Check.AUTHORITY.explain("利用許可または観測が変わりました。最新の状態からやり直してください"))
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
            rejected = unavailable_candidates.rejected_models(scope)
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


def review_basis(
    snapshot: allocation.Snapshot,
    inputs: tuple[dict[str, model_catalog.Catalog | None], list[allocation.ModelObservation]] | None = None,
) -> str:
    """点検の契機になる照合値。前半は、変わると配分を保存できないアカウント・支払い・上限を表す。  pyfltr: allow-comment

    使用率は通常の利用で動き続けるため、どちらにも含めない。最新の利用枠と予算は保存と起動の時に確かめる。
    """
    catalogs, rows = inputs if inputs is not None else model_inputs(snapshot)
    models = [row.model_dump(exclude={"observed_at"}) for row in rows]
    windows = [row for rows in quota_windows().values() for row in rows]
    boundaries = [window.resets_at for row in snapshot.observations for window in row.windows or ()]
    boundaries.extend(right.expires_at for row in snapshot.observations for right in row.reset_rights or ())
    boundaries.extend(window["resets_at"] for window in windows)
    if snapshot.cutover:
        boundaries.append(snapshot.cutover.temporary_until)
    now = time.time()
    elapsed = [usage_forecast.reset_mark(stamp) for stamp in boundaries if stamp is not None and stamp <= now]
    reputation = _REPUTATION.read_text(encoding="utf-8")
    config = config_settings.load_config()
    gemini = [
        credits_available(config.get("gemini_credits_api_key", ""), snapshot),
        bool(config.get("gemini_payg_api_key")),
        config_settings.raw_mutable_setting("gemini_payg_weekly_budget_usd", local=setting_sources(), shared={}),
        config.get("gemini_payg_account"),
    ]
    limits = [
        [
            row["window_id"],
            row["scope"],
            row["rejected"],
            row["contract"],
            usage_forecast.window_mark(row["resets_at"], row["used_percent"], rejected=row["rejected"]),
        ]
        for row in windows
    ]
    accounts = [snapshot.revisions.permission, snapshot.work_revision, [row.limits() for row in snapshot.observations]]
    return ".".join(
        (
            digest([accounts, limits, elapsed, gemini]),
            digest([catalogs, models, usage_demand.activity(), reputation]),
        )
    )


def limits_changed(claimed: str | None, current: str) -> bool:
    return claimed is None or claimed.partition(".")[0] != current.partition(".")[0]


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


def quota_windows() -> dict[str, list[DemandWindow]]:
    account = usage_settings.read_metadata("claude").get("account")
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
            for row in usage_observation.latest_windows(engine, identity)
        ]
        for engine, identity in (
            ("claude", account),
            ("codex", usage_settings.read_metadata("codex").get("billing_account")),
            ("agy", antigravity_cli.USAGE_ACCOUNT),
        )
        if identity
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


def account_groups(statuses: dict[str, payg_budget.PaygBudgetStatus]) -> tuple[payg_wallet.Topology, ...]:
    try:
        return tuple(
            payg_remote.review_group(status) for _, status in sorted(statuses.items()) if status.requires_shared_authority
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(Check.AUTHORITY.explain("共有財布の構成を確認できない")) from exc


def shared_resources(groups: tuple[payg_wallet.Topology, ...], statuses: dict[str, payg_budget.PaygBudgetStatus]) -> str | None:
    facts = []
    for group in groups:
        status = statuses[group.wallet.engine]
        facts.append(
            (
                group.model_dump(mode="json"),
                status.week_start.isoformat(),
                status.budget_usd,
                status.used_usd,
                status.reserved_usd,
            )
        )
    return digest(facts) if facts else None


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
    shared_decisions: NotRequired[dict[allocation.Engine, dict[str, Any]]]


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


def refresh_review_inputs() -> None:
    """再試行の前に利用枠の観測とモデル一覧を再取得する。片側の失敗でも取得できた入力は保つ。  pyfltr: allow-comment"""
    if not usage_refresh.refresh_disabled():
        for action in (lambda: usage_refresh.ensure_fresh(force=True), config_stage_models.refresh_model_catalogs):
            with contextlib.suppress(OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                action()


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
