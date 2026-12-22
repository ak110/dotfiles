from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, cast, overload

import pydantic

from agent_toolkit._atk import (
    codex_global_resets,
    config_resolution,
    config_settings,
    config_stage_models,
    managed_temp,
    payg_remote,
    usage_refresh,
)
from agent_toolkit._common import (
    antigravity_cli,
    delegated_session,
    display_time,
    effort,
    model_catalog,
    payg_budget,
    payg_spending,
    payg_wallet,
    private_notes,
    unavailable_candidates,
    usage_demand,
    usage_forecast,
    usage_observation,
    usage_pacing,
    usage_settings,
)
from agent_toolkit._common import usage_allocation as allocation
from agent_toolkit._common import usage_permissions as permissions
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk.serve import entry_index
lazy from agent_toolkit._atk.wi import constants as wi_constants

_REPUTATION = Path(__file__).resolve().parents[2] / "skills/delegate/references/model-reputation.md"
_CREDITS_KEYS = config_resolution.CREDITS_CONNECTION_KEYS
_PAYG_KEYS = {"claude": "claude_payg_env", "codex": "codex_payg_provider"}

_DEPLETED_CREDITS_SECONDS = 6 * 3600
"""残高不足（402）を観測した特典を外す時間。

残高不足は入金まで直らないため、期間配分の見直しの時刻とは切り離して長く外す。
入金してから使えるようになるまでの遅れの上限でもある。  pyfltr: allow-comment
"""


def local_store() -> allocation.Store:
    return allocation.Store(usage_observation.state_dir(), f"local:{usage_settings.context_id()}", clock=time.time)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _sources() -> dict[str, str]:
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
    account = "gemini:" + _digest(key)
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
    account = "gemini:" + _digest(key)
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
                credits=bool(values.get(_CREDITS_KEYS[product])),
                payg=permissions.PaygPermission(wallet, budget),
            ),
            "connection_refs": tuple(
                kind
                for kind, present in (
                    ("subscription", True),
                    ("credits", values.get(_CREDITS_KEYS[product])),
                    ("payg", values.get(_PAYG_KEYS[product])),
                )
                if present
            ),
            "codex_auto_reset": product == "codex" and row_settings.get("codex_auto_reset") == "true",
        }
    )


def synchronize(store: allocation.Store) -> allocation.Snapshot:
    snapshot = store.snapshot()
    sources = _sources()
    products = _products(snapshot)
    temporary = usage_settings.temporary_settings()
    values = sources | {
        key: config_resolution.resolve_mutable_setting(key, local=sources, shared={}, temporary=temporary)
        for key in config_settings.PAYG_BUDGET_KEYS
        | config_settings.PAYG_ACCOUNT_KEYS
        | frozenset(_CREDITS_KEYS.values())
        | frozenset(_PAYG_KEYS.values())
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
            source_revision=_digest(models),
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


class PermissionView(TypedDict):
    engine: str
    account_key: str
    subscription: bool | None
    credits: bool | None
    codex_auto_reset: bool
    weekly_budget_usd: float | Literal["unlimited"] | None


class AutomaticReview(TypedDict):
    started_at: float | None
    retry_after: float | None
    failures: int
    failure_reason: str | None
    stopped: bool


class PaceView(usage_pacing.Pace):
    engine: str
    account: NotRequired[str]
    account_key: NotRequired[str]


class LimitView(TypedDict):
    engine: Literal["claude", "codex"]
    wait: Literal["never", "five-hour", "always"]
    reserve_percent: int | None
    origin: str
    auto_reset_disables_reserve: NotRequired[bool]


class Projection(TypedDict):
    schema_version: Literal[1] | None
    permission_revision: int
    observation_revision: int
    permissions: list[PermissionView]
    pacing: list[PaceView]
    automatic_review: AutomaticReview
    plan_revision: int | None
    current: bool
    reason: str | None
    observed_at: float | None
    updated_at: float | None
    next_check_at: float | None
    stage_candidates: list[dict[str, Any]]
    limits: list[LimitView]


def projection(snapshot: allocation.Snapshot | None = None) -> Projection:
    snapshot = snapshot or local_store().snapshot()
    saved = snapshot.last_decision
    return {
        "schema_version": snapshot.cutover.schema_version if snapshot.cutover else None,
        "permission_revision": snapshot.revisions.permission,
        "observation_revision": snapshot.revisions.observation,
        "permissions": [
            {
                "engine": row.account.account.product,
                "account_key": _digest(dataclasses.asdict(row.account.account)),
                "subscription": row.account.subscription,
                "credits": row.account.credits,
                "codex_auto_reset": row.codex_auto_reset,
                "weekly_budget_usd": None
                if row.account.payg is None
                else ("unlimited" if row.account.payg.weekly_budget_usd is None else row.account.payg.weekly_budget_usd),
            }
            for row in snapshot.permissions
        ],
        "pacing": _pacing(redact=True),
        "automatic_review": _automatic(snapshot),
        "plan_revision": saved.revision if saved else None,
        "current": bool(
            snapshot.current
            and snapshot.current.decision.next_review_at > time.time()
            and saved
            and saved.decision.basis == _basis(snapshot)
        ),
        "reason": saved.decision.reason if saved else None,
        "observed_at": max((row.observed_at for row in snapshot.observations), default=None),
        "updated_at": saved.updated_at if saved else None,
        "next_check_at": saved.check_at if saved else None,
        "stage_candidates": [candidate.model_dump(mode="json", exclude={"account"}) for candidate in saved.decision.candidates]
        if saved
        else [],
        "limits": [_limit_view(snapshot, engine) for engine in config_resolution.INITIAL_LIMIT_POLICIES],
    }


def _limit_view(snapshot: allocation.Snapshot, engine: str) -> LimitView:
    policy, origin = config_resolution.limit_policy_in(snapshot, engine)
    view: LimitView = {
        "engine": policy.engine,
        "wait": policy.wait,
        "reserve_percent": policy.reserve_percent,
        "origin": origin,
    }
    if engine == "codex":
        reserving = policy.reserve_percent is not None
        view["auto_reset_disables_reserve"] = reserving and config_resolution.codex_auto_reset_enabled()
    return view


def review_inputs(snapshot: allocation.Snapshot) -> str:
    keys = (
        config_settings.PAYG_BUDGET_KEYS
        | config_settings.PAYG_ACCOUNT_KEYS
        | {
            "account_settings",
            "gemini_credits_api_key",
            "gemini_payg_api_key",
            *_CREDITS_KEYS.values(),
            *_PAYG_KEYS.values(),
        }
    )
    try:
        sources = _sources() | usage_settings.temporary_settings()
    except ValueError, OSError:
        sources = {}
    catalogs, models = _model_inputs(snapshot)
    return _digest(
        [
            snapshot.revisions.permission,
            [
                row.model_dump(mode="json", exclude={"observed_at": True, "windows": {"__all__": {"observed_at"}}})
                for row in snapshot.observations
            ],
            _windows(),
            catalogs,
            [model.model_dump(exclude={"observed_at"}) for model in models],
            {key: sources.get(key) for key in keys},
        ]
    )


def _automatic(snapshot: allocation.Snapshot) -> AutomaticReview:
    review = local_store().automatic_review()
    review = review.resolved(snapshot, review_inputs(snapshot) if review.stopped_on else "")
    return {
        "started_at": review.started_at,
        "retry_after": review.retry_after,
        "failures": review.failures,
        # 旧版は理由の原文を保存していた。通知と`atk config usage`・画面の全てがこの値を使う。  pyfltr: allow-comment
        "failure_reason": allocation.failure_excerpt(review.failure_reason) if review.failure_reason else None,
        "stopped": bool(review.stopped_on),
    }


def review_notice(*, before_stop: bool = False) -> str | None:
    """期間配分の見直しの連続失敗と、各回の理由を伝える文面を返す。  pyfltr: allow-comment

    `before_stop`では、3回で止まる前の失敗も伝える。
    """
    try:
        store = local_store()
        if not store.automatic_review().failures:
            return None
        review = _automatic(store.snapshot())
        count = review["failures"]
        if not count or not (review["stopped"] or before_stop):
            return None
        rows = store.review_failures()[-count:]
    except ValueError, OSError:
        return None
    if review["stopped"]:
        head = f"期間配分の見直しが{count}回続けて失敗して止まっている。原因を調べて直すAWIを起こす"
        resume = "見直しの入力（許可・利用枠の観測・モデル・設定）が変わるか、判断の保存か確認期限の更新があれば再開する"
    else:
        head = f"期間配分の見直しが{count}回続けて失敗している。3回で止まる前に原因を確かめる"
        after = review["retry_after"]
        resume = (
            f"次は{display_time.format_display_time(after)}以降に再試行する"
            if after is not None
            else "実行中の見直しか次の委譲で再試行する"
        )
    causes = "、".join(
        f"{display_time.format_display_time(row.at)}「{row.reason}」"
        + (f"（会話 {row.session_id}）" if row.session_id else "（会話の記録なし）")
        for row in rows
    )
    logs = "。会話はatk agents logs <会話ID>で読む" if any(row.session_id for row in rows) else ""
    return f"{head}。各回の理由: {causes or review['failure_reason'] or '記録なし'}{logs}。{resume}"


def _pacing(*, redact: bool) -> list[PaceView]:
    return [
        {
            "engine": engine,
            **({"account_key": _digest({"product": engine, "identity": account})} if redact else {"account": account}),
            **values,
        }
        for (engine, account), values in usage_pacing.by_account(time.time()).items()
    ]


class ReviewSnapshot(TypedDict):
    work_revision: str | None
    cutover: dict[str, Any] | None
    revisions: dict[str, int]
    permissions: list[dict[str, Any]]
    observations: list[dict[str, Any]]
    last_decision: dict[str, Any] | None
    pacing: list[PaceView]


def _snapshot(snapshot: allocation.Snapshot) -> ReviewSnapshot:
    data = snapshot.model_dump(mode="json")
    return {
        "work_revision": data["work_revision"],
        "cutover": data["cutover"],
        "revisions": data["revisions"],
        "permissions": data["permissions"],
        "observations": data["observations"],
        "last_decision": data["last_decision"],
        "pacing": _pacing(redact=False),
    }


def reset_held(account: str, window_end: float | None) -> bool:
    """最後に保存した判断が、このアカウントのこの週窓でリセット権の温存を選んでいるかを返す。  pyfltr: allow-comment

    判断全体の有効性（観測の版の一致と次回見直し時刻）とは切り離す。
    週の使用率が上限へ変わると観測の版が進み、温存が最も要る時点で判断が無効になるためである。
    週窓の解除予定が変われば（定期回復・全体リセット・手動のリセット）、同じ窓ではないため温存しない。
    解除予定の観測ごとの揺れは同じ窓として扱う（`usage_forecast.same_window`）。
    """
    saved = local_store().snapshot().last_decision
    hold = saved.decision.reset_hold if saved is not None else None
    if hold is None or hold.account != account or window_end is None:
        return False
    return usage_forecast.same_window(hold.window_end, window_end)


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


def review_due() -> bool:
    store = local_store()
    return store.due(basis=_basis(store.snapshot()))


def _model_inputs(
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


def _basis(
    snapshot: allocation.Snapshot,
    inputs: tuple[dict[str, model_catalog.Catalog | None], list[allocation.ModelObservation]] | None = None,
) -> str:
    catalogs, rows = inputs if inputs is not None else _model_inputs(snapshot)
    models = [row.model_dump(exclude={"observed_at"}) for row in rows]
    windows = _windows()
    boundaries = [window.resets_at for row in snapshot.observations for window in row.windows or ()]
    boundaries.extend(right.expires_at for row in snapshot.observations for right in row.reset_rights or ())
    boundaries.extend(window.get("resets_at") for rows in windows.values() for window in rows)
    if snapshot.cutover:
        boundaries.append(snapshot.cutover.temporary_until)
    now = time.time()
    elapsed = [stamp for stamp in boundaries if stamp is not None and stamp <= now]
    reputation = _REPUTATION.read_text(encoding="utf-8")
    config = config_settings.load_config()
    gemini = [
        credits_available(config.get("gemini_credits_api_key", ""), snapshot),
        bool(config.get("gemini_payg_api_key")),
        config_settings.raw_mutable_setting("gemini_payg_weekly_budget_usd", local=_sources(), shared={}),
        config.get("gemini_payg_account"),
    ]
    return _digest(
        [snapshot.revisions.model_dump(), catalogs, models, usage_demand.activity(), windows, elapsed, reputation, gemini]
    )


class DemandWindow(TypedDict):
    window_id: str
    scope: str
    used_percent: float | None
    rejected: bool
    resets_at: float | None
    contract: str


def _windows() -> dict[str, list[DemandWindow]]:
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


def _wallets(snapshot: allocation.Snapshot) -> dict[str, payg_budget.PaygBudgetStatus]:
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


def _groups(statuses: dict[str, payg_budget.PaygBudgetStatus]) -> tuple[payg_wallet.Topology, ...]:
    try:
        return tuple(
            payg_remote.review_group(status) for _, status in sorted(statuses.items()) if status.requires_shared_authority
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(Check.AUTHORITY.explain("共有財布の構成を確認できない")) from exc


def _resources(groups: tuple[payg_wallet.Topology, ...], statuses: dict[str, payg_budget.PaygBudgetStatus]) -> str | None:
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
    return _digest(facts) if facts else None


def _allocation_engine(group: payg_wallet.Topology) -> allocation.Engine:
    engine = group.wallet.engine
    return "agy" if engine == "gemini" else engine


def _release(groups: tuple[payg_wallet.Topology, ...], claim: allocation.Claim) -> None:
    reused = dict(claim.reused)
    for group in groups:
        if _allocation_engine(group) not in reused:
            with contextlib.suppress(ValueError):
                payg_remote.review(group, payg_wallet.Review(action="release", owner=claim.token))


def _acquire(
    groups: tuple[payg_wallet.Topology, ...], claim: allocation.Claim
) -> dict[allocation.Engine, payg_wallet.SharedDecision] | None:
    acquired = []
    reused: dict[allocation.Engine, payg_wallet.SharedDecision] = {}
    try:
        for group in groups:
            result = payg_remote.review(group, payg_wallet.Review(action="claim", owner=claim.token))
            if isinstance(result, payg_wallet.SharedDecision):
                reused[_allocation_engine(group)] = result
            elif result:
                acquired.append(group)
            else:
                return None
        return reused
    finally:
        if len(acquired) + len(reused) != len(groups):
            _release(tuple(acquired), claim)


def _commit_shared(
    groups: tuple[payg_wallet.Topology, ...], claim: allocation.Claim, decision: allocation.Decision
) -> allocation.Decision:
    assert claim.basis is not None
    reused = dict(claim.reused)
    for group in groups:
        engine = _allocation_engine(group)
        if engine in reused:
            current = payg_remote.review(group, payg_wallet.Review(action="confirm", owner=claim.token))
            if (
                not isinstance(current, payg_wallet.SharedDecision)
                or _digest(current.model_dump(mode="json")) != reused[engine]
            ):
                raise ValueError(Check.AUTHORITY.explain("共有財布の見直しを取り直してください"))
            limits = tuple(policy for policy in decision.limits if policy.engine != engine)
            if current.limit:
                limits += (current.limit,)
            elif engine != "agy":
                raise ValueError(Check.AUTHORITY.explain("共有財布の待機方針がありません"))
            decision = decision.model_copy(
                update={"limits": limits, "next_review_at": min(decision.next_review_at, current.next_review_at)}
            )
    for group in groups:
        if _allocation_engine(group) in reused:
            continue
        limit = next((policy for policy in decision.limits if policy.engine == group.wallet.engine), None)
        request = payg_wallet.Review(
            action="commit",
            owner=claim.token,
            decision=payg_wallet.SharedDecision(basis=claim.basis, limit=limit, next_review_at=decision.next_review_at),
        )
        if not payg_remote.review(group, request):
            raise ValueError(Check.AUTHORITY.explain("共有財布の見直しを取り直してください"))
    return decision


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


def _demand(statuses: dict[str, payg_budget.PaygBudgetStatus]) -> DemandView:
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
    return {"claude": forecast, "wallets": wallets, "windows": _windows()}


class ReviewDecision(allocation.Decision):
    concurrency: pydantic.PositiveInt = pydantic.Field(description="工程を並行する担当数")
    limits: tuple[allocation.LimitPolicy, ...] = pydantic.Field(
        min_length=2, max_length=2, description="ClaudeとCodexを1件ずつ指定する"
    )


class Submission(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    claim: allocation.Claim
    decision: ReviewDecision


def _validate(snapshot: allocation.Snapshot, decision: allocation.Decision) -> None:
    hold = decision.reset_hold
    if hold is not None:
        if not any(
            row.codex_auto_reset and row.account.account == permissions.Account("codex", hold.account)
            for row in snapshot.permissions
        ):
            raise ValueError(Check.AUTHORITY.explain("reset_holdはリセット権の自動使用を許可したCodexのアカウントに限る"))
        observed = codex_weekly_end(hold.account)
        if observed is None or not usage_forecast.same_window(hold.window_end, observed):
            raise ValueError(
                Check.AUTHORITY.explain(
                    "reset_holdのwindow_endには、今のCodexアカウントで観測した週の枠の次回リセット時刻"
                    "（snapshotの観測のresets_at）を指定する"
                )
            )
    for candidate in decision.candidates:
        defaults = config_settings.MODEL_DEFAULTS[f"{candidate.stage}_model"]
        allowed = {
            config_resolution.model_family(*config_stage_models.parse_stage_model(raw)[:2]) for raw in defaults.split(",")
        }
        if config_resolution.model_family(candidate.engine, candidate.model) not in allowed:
            raise ValueError(
                Check.AUTHORITY.explain(
                    f"{candidate.stage}では{candidate.engine}:{candidate.model}は対象外です。既定の系列から選ぶ: {defaults}"
                )
            )
        account = permissions.Account(candidate.engine, candidate.account)
        row = next((p for p in snapshot.permissions if p.account.account == account), None)
        if row is None or candidate.fast and candidate.engine != "codex":
            raise ValueError(Check.AUTHORITY.explain("配分の対象アカウントまたは速度が不正です"))
        if candidate.payment == permissions.Payment.SUBSCRIPTION:
            if not config_resolution.subscription_covers_model(candidate.engine, candidate.model):
                raise ValueError(Check.AUTHORITY.explain("最新の利用枠からFableの同梱分を確認できません"))
            enabled = row.account.subscription
        elif candidate.payment == permissions.Payment.CREDITS:
            enabled = row.account.credits
        else:
            enabled = row.account.payg is not None and row.account.payg.weekly_budget_usd != 0 and "payg" in row.connection_refs
        if candidate.engine == "agy" and candidate.payment != permissions.Payment.SUBSCRIPTION:
            enabled = enabled and candidate.model.startswith("gemini-")
            if candidate.payment == permissions.Payment.PAYG:
                enabled = enabled and candidate.model in payg_budget.gemini_models()[0]
        if not enabled:
            raise ValueError(Check.AUTHORITY.explain("許可されていない支払い区分です"))
        if (
            candidate.engine != "agy"
            and config_resolution.current_account(candidate.engine) != f"{candidate.engine}:{candidate.account}"
        ):
            raise ValueError(Check.AUTHORITY.explain("現在のアカウントと配分の対象が異なります"))
        config_settings.validate_stage_model_candidates(
            f"{candidate.engine}:{candidate.model}" + (f"/{candidate.effort}" if candidate.effort else "")
        )
        if candidate.engine == "claude":
            levels = effort.cli_levels("claude", candidate.model)
        else:
            catalog = config_stage_models.connection_catalog(candidate.engine, candidate.payment.value, fetch=False) or {}
            if candidate.model not in catalog:
                raise ValueError("モデル一覧を再取得してください")
            levels = tuple(catalog[candidate.model] or ())
        if candidate.effort is not None and candidate.effort not in levels:
            raise ValueError(Check.MISTAKE.explain("指定モデルが受理しないeffortです"))


def save_claim(*, work_revision: str | None, reset_check: bool) -> dict[str, str | None]:
    session = delegated_session.current_conversation_session_id(os.environ)
    if not session:
        raise ValueError("所有の保存には会話の識別子が必要")
    directory = managed_temp.resolve_session_temp(session)
    response = review("claim", None, work_revision=work_revision, reset_check=reset_check)
    if response["claim"] is None:
        return {"claim": None}
    with (
        tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False, suffix=".json") as submission,
        tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False, suffix=".json") as materials,
    ):
        json.dump({"claim": response["claim"]}, submission, ensure_ascii=False)
        json.dump({k: v for k, v in response.items() if k != "claim"}, materials, ensure_ascii=False, indent=2)
        return {"materials": materials.name, "submission": submission.name}


def _active_wis() -> list[dict[str, str | None]] | None:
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


class Claimed(TypedDict):
    claim: dict[str, Any]
    snapshot: ReviewSnapshot
    demand: DemandView
    catalogs: dict[str, model_catalog.Catalog | None]
    model_observations: list[dict[str, Any]]
    gemini_payg_models: list[str]
    codex_global_resets: Mapping[str, Any] | None
    active_wis: list[dict[str, str | None]] | None
    submission_schema: dict[str, Any]
    next_action: str


class Skipped(TypedDict):
    claim: None
    snapshot: None
    concurrency: int | None


@overload
def review(
    action: Literal["snapshot"], source: Path | None, *, work_revision: str | None = None, reset_check: bool = False
) -> ReviewSnapshot: ...


@overload
def review(
    action: Literal["claim"], source: Path | None, *, work_revision: str | None = None, reset_check: bool = False
) -> Claimed | Skipped: ...


@overload
def review(
    action: Literal["commit"], source: Path | None, *, work_revision: str | None = None, reset_check: bool = False
) -> Projection: ...


def review(
    action: Literal["snapshot", "claim", "commit"],
    source: Path | None,
    *,
    work_revision: str | None = None,
    reset_check: bool = False,
) -> ReviewSnapshot | Claimed | Skipped | Projection:
    store = local_store()
    if action == "snapshot":
        return _snapshot(store.snapshot())
    if action == "claim":
        if reset_check and store.snapshot().last_decision is None:
            return {"claim": None, "snapshot": None, "concurrency": None}
        if work_revision:
            store.record_work(_digest(work_revision))
        snapshot = synchronize(store)
        catalogs, models = _model_inputs(snapshot)
        basis = _basis(snapshot, (catalogs, models))
        saved = snapshot.current
        statuses = {} if saved and not saved.resources and saved.decision.basis == basis else _wallets(snapshot)
        groups = _groups(statuses)
        claim = store.claim(
            ttl=300,
            basis=basis,
            expected=snapshot.revisions,
            resources=_resources(groups, statuses),
            # pyfltr: allow-comment リセット権の判断の確認は、保存直後の有効な判断を確かめるため点検時刻を待たない。
            earlier_check_at=time.time() if reset_check else None,
        )
        if claim is None:
            saved = store.snapshot().current
            active = saved and saved.decision.basis == basis and saved.check_at > time.time()
            return {
                "claim": None,
                "snapshot": None,
                "concurrency": saved.decision.concurrency if saved and active else None,
            }
        try:
            demand = _demand(statuses)
            reused = _acquire(groups, claim)
            if reused is None:
                store.release(claim)
                return {"claim": None, "snapshot": None, "concurrency": None}
            if reused:
                decisions = {engine: item.model_dump(mode="json") for engine, item in reused.items()}
                claim = store.bind_reused(claim, tuple((engine, _digest(data)) for engine, data in decisions.items()))
                demand["shared_decisions"] = decisions
        except OSError, ValueError:
            store.release(claim)
            raise
        return {
            "claim": claim.model_dump(mode="json"),
            "snapshot": _snapshot(snapshot),
            "demand": demand,
            "catalogs": catalogs,
            "model_observations": [row.model_dump(mode="json", exclude_none=True) for row in models],
            "gemini_payg_models": sorted(payg_budget.gemini_models()[0]) if "gemini" in statuses else [],
            "codex_global_resets": (
                codex_global_resets.read() if any(row.codex_auto_reset for row in snapshot.permissions) else None
            ),
            "active_wis": _active_wis(),
            "submission_schema": Submission.model_json_schema(),
            "next_action": "delegateの「利用枠の配分」で、active_wis（進行中のWI）・予定とdemand（需要）を照合し、"
            "精度・手戻り・費用・失効・締切から工程別に選び、資源上限内の並行数をconcurrencyに記す。"
            "demand.shared_decisionsにある製品は代表のlimitを使い、工程別候補はこの環境で選ぶ。"
            "model_observationsで接続別の不受理を除き、catalogs（通常は製品名、APIは製品名:接続）で版とeffortを確かめる。未取得なら"
            "atk config snapshot --read-only --observe-model-catalogで取得し、版の変更時は再度claimする。"
            "別仕事の先行や回復待ちとの得失をreasonに記し、snapshot.pacingを見て両製品のlimitsを決め、Claudeの待機はalwaysとする。"
            "agyのGemini系はconnection_refsの範囲で、枠切れや並列化の価値、付与から1年で失効する特典の使い残しを比べる。"
            "Codexのリセット権の在庫があり自動使用を許可したアカウントは、allocation-reviewの手順4の前提とcodex_global_resetsから"
            "上限で使うか温存するかを決め、温存ならreset_holdに記す。"
            "creditsは同時1担当、paygはgemini_payg_modelsに限る。次の回復・期限か30分以内を指定し、"
            "claimとdecisionをJSONにしてatk config allocation commit --decision-file <ファイル>で保存する",
        }
    if action != "commit" or source is None:
        raise ValueError(Check.MISTAKE.explain("配分の保存にはclaimとdecisionを含むJSONファイルが必要です"))
    try:
        submission = Submission.model_validate_json(source.read_bytes())
    except (OSError, ValueError) as error:
        detail = "配分のJSONを読めません。claimとdecisionの内容を確認してください"
        if isinstance(error, ValueError):
            detail = Check.MISTAKE.explain(detail)
        raise ValueError(detail) from error
    snapshot = synchronize(store)
    basis = _basis(snapshot)
    if submission.claim.basis != basis:
        store.release(submission.claim)
        raise ValueError(Check.AUTHORITY.explain("判断材料が変わりました。配分を取り直してください"))
    _validate(snapshot, submission.decision)
    if submission.decision.next_review_at > time.time() + 1800:
        raise ValueError(Check.MISTAKE.explain("次回の見直しは30分以内に指定してください"))
    decision = submission.decision.model_copy(update={"basis": basis})
    claim = submission.claim
    if not store.owns(claim):
        raise ValueError(Check.AUTHORITY.explain("見直しの所有者か期限が変わりました。配分を取り直してください"))
    statuses = _wallets(snapshot)
    groups = _groups(statuses)
    try:
        if claim.resources != _resources(groups, statuses):
            raise ValueError(Check.AUTHORITY.explain("共有財布の状態が変わりました。配分を取り直してください"))
        decision = _commit_shared(groups, claim, decision)
    except ValueError:
        _release(groups, claim)
        store.release(claim)
        raise
    if not store.commit(submission.claim, decision):
        raise ValueError(Check.AUTHORITY.explain("見直しの所有者か期限が変わりました。配分を取り直してください"))
    return projection(store.snapshot())
