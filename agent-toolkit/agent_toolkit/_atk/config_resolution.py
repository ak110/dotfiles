from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import datetime
import json
import math
import sqlite3
import time
from collections.abc import Generator, Mapping
from typing import TYPE_CHECKING, Literal

from agent_toolkit._atk import candidate_exclusions, config_settings, config_stage_models, payg_peers, payg_remote
from agent_toolkit._common import (
    antigravity_cli,
    codex_fast_mode,
    codex_models,
    connection_limit,
    env_values,
    payg_budget,
    payg_spending,
    runtime_environment,
    stop_reasons,
    usage_forecast,
    usage_observation,
    usage_permissions,
    usage_settings,
)
from agent_toolkit._common.next_action import ActionableError, for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.usage_settings import temporary_settings
lazy from agent_toolkit._common import usage_allocation
lazy from agent_toolkit._common.usage_allocation import INITIAL_LIMIT_POLICIES as INITIAL_LIMIT_POLICIES

if TYPE_CHECKING:
    from agent_toolkit._common.connection_limit import ConnectionKind

type PaygMode = Literal["all", "exclude", "only"]
type ConnectionRole = Literal["cli", "orchestrator", "orchestrate", "delegate"]

ORCHESTRATOR_HIGH_UTILIZATION_THRESHOLD = 90.0
_CLAUDE_USAGE_MAX_AGE = 15 * 60
_CLAUDE_CLI_NEXT_BOUNDARY = 31 * 60
PAYG_MODE: contextvars.ContextVar[PaygMode] = contextvars.ContextVar("PAYG_MODE", default="all")
_BUDGET_PREVIEW = contextvars.ContextVar("budget_preview", default=False)


@contextlib.contextmanager
def budget_preview() -> Generator[None]:
    with _BUDGET_PREVIEW.set(True):
        yield


type ModelCandidate = tuple[str, str, str]


@contextlib.contextmanager
def payg_mode_scope(mode: PaygMode) -> Generator[None]:
    token = PAYG_MODE.set(mode)
    try:
        yield
    finally:
        PAYG_MODE.reset(token)


def payg_has_sufficient_remaining(budget: payg_budget.PaygBudgetStatus) -> bool:
    if not budget.allowed:
        return False
    if budget.unlimited:
        return True
    return (
        budget.budget_usd is not None
        and budget.budget_usd > 0.0
        and budget.remaining_usd is not None
        and budget.remaining_usd >= budget.budget_usd / 2.0
    )


def payg_budget_status(
    engine: str,
    *,
    include_usage_when_disabled: bool = False,
    include_peers: bool = True,
    refresh_peers: bool = False,
    include_reservations: bool = True,
    reservations_when_spent: bool = False,
) -> payg_budget.PaygBudgetStatus:
    raw_budget = resolve_mutable_setting(payg_budget.budget_setting_key(engine))
    account = payg_budget.parse_account(resolve_mutable_setting(payg_budget.account_setting_key(engine)))
    status = payg_budget.check_payg_budget(
        engine,
        raw_budget,
        include_usage_when_disabled=include_usage_when_disabled,
        account=account,
    )
    if include_peers and account:
        hosts = config_settings.parse_remote_hosts(resolve_mutable_setting("remote_hosts"))
        status = payg_peers.shared_status(status, hosts, refresh=refresh_peers)
    if not include_reservations:
        return status
    if reservations_when_spent and not status.reason:
        status = dataclasses.replace(status, allowed=True)
    return payg_spending.default().with_reservations(status, refresh=not _BUDGET_PREVIEW.get())


def _limit_engine(engine: str) -> str:
    return "agy" if engine == "gemini" else engine


def payg_turn_fits(engine: str, *, model: str | None, role: str, refresh_peers: bool = True) -> bool:
    if (limit := connection_limit.current()) is not None and not limit.allows(_limit_engine(engine), "payg"):
        return False
    status = payg_budget_status(engine, refresh_peers=refresh_peers, include_reservations=False)
    return payg_spending.default().fits(status, model, role)


def open_payg_turn(
    engine: str, *, launch: str, turn: str, model: str | None, role: str, session_id: str | None = None, priority: bool = False
) -> payg_spending.Turn:
    if (limit := connection_limit.current()) is not None and not limit.allows(_limit_engine(engine), "payg"):
        raise payg_spending.Refused("従量課金を使わない会話のため、従量課金では起動できない")
    return payg_spending.default().open(
        payg_budget_status(engine, refresh_peers=True, include_reservations=False),
        reserve_shared=payg_remote.reserve,
        priority=priority,
        launch=launch,
        turn=turn,
        model=model,
        role=role,
        session_id=session_id,
    )


def _orchestrator_weekly_high_utilization(engine: str) -> bool:
    try:
        observed = usage_observation.snapshot(include_history=False)
        profile = usage_settings.read_metadata(engine)
    except OSError, ValueError:
        return False
    window = (
        usage_forecast.claude_weekly_window(observed, profile)
        if engine == "claude"
        else usage_forecast.codex_weekly_window(observed, profile)
    )
    return usage_forecast.is_high_utilization(window, threshold=ORCHESTRATOR_HIGH_UTILIZATION_THRESHOLD)


def claude_cli_subscription_reason() -> str:
    try:
        profile = usage_settings.read_metadata("claude")
        observed = usage_observation.snapshot(include_history=False)
    except OSError, ValueError:
        return "unknown"
    return claude_cli_subscription_pressure(observed, profile, time.time())


def claude_cli_subscription_pressure(observed: Mapping[str, object], profile: Mapping[str, object], now: float) -> str:
    account, contract = profile.get("account"), profile.get("contract")
    if not account or not isinstance(contract, str) or not contract or contract.startswith("unknown"):
        return "unknown"
    imminent = sufficient = False
    for window in (
        usage_forecast.claude_five_hour_window(observed, profile),
        usage_forecast.claude_weekly_window(observed, profile),
    ):
        if window is None or window.get("scope") != "all":
            continue
        sample = window.get("usage_observed_at", window.get("observed_at"))
        reset = window.get("resets_at")
        if (
            isinstance(sample, bool)
            or not isinstance(sample, (int, float))
            or not now - _CLAUDE_USAGE_MAX_AGE <= sample <= now
            or isinstance(reset, bool)
            or not isinstance(reset, (int, float))
            or not math.isfinite(reset)
            or reset <= now
        ):
            continue
        forecast = usage_forecast.forecast(window, now)
        if forecast.kind == "reached":
            return "reached"
        imminent |= forecast.kind == "exhausted" and forecast.at <= now + _CLAUDE_CLI_NEXT_BOUNDARY
        sufficient |= forecast.kind in {"zero", "sufficient", "exhausted"}
    return "imminent" if imminent else "sufficient" if sufficient else "unknown"


PREPAID_ORDER: tuple[ConnectionKind, ...] = ("credits", "subscription")
"""クレジットを先に使うのはユーザーの支払いの選好で、全製品の委譲先とオーケストレーターに共通（docs/development/concepts-connections.md）。
期間配分は使う量を決める判断なので、支払いの順は動かさない。
pyfltr: allow-comment(判断の理由)
"""
CREDITS_CONNECTION_KEYS = {"claude": "claude_credits_env", "codex": "codex_credits_provider"}


def _allocation_snapshot() -> usage_allocation.Snapshot | None:
    try:
        return usage_allocation.Store(usage_observation.state_dir(), f"local:{usage_settings.context_id()}").snapshot()
    except OSError, ValueError, sqlite3.Error:
        return None


def allocation_kinds(engine: str) -> frozenset[str]:
    return allocation_with_reason(engine)[0]


def allocation_with_reason(engine: str) -> tuple[frozenset[str], usage_permissions.Reason | None]:
    from agent_toolkit._atk import billing_connection

    limit = connection_limit.current()
    if limit is not None and limit.engine != engine:
        return frozenset(), usage_permissions.Reason.FORBIDDEN
    try:
        profile = billing_connection.profile_for_launch(engine)
    except OSError, ValueError:
        return frozenset(), usage_permissions.Reason.PERMISSION_UNKNOWN
    account = config_settings.account_identifier(engine, profile.get("account_key" if engine == "claude" else "account"))
    identity = account.partition(":")[2] if account else None

    try:
        kinds = frozenset({"subscription", "payg"})
        if resolve_mutable_setting(CREDITS_CONNECTION_KEYS[engine]):
            kinds |= {"credits"}
        if limit is not None:
            kinds &= limit.allowed_kinds()
        subject = usage_permissions.Account(engine, identity)
        permission = usage_permissions.Permissions(subject, subscription=True, credits="credits" in kinds)
        route = usage_permissions.Route(
            subject, usage_permissions.Payment.SUBSCRIPTION, billing_connection.continuation(engine, profile)
        )
        denial = usage_permissions.check_route(route, permission)
        if denial is not None:
            return kinds - {"subscription"}, denial.reason
        return kinds, None
    except OSError, ValueError:
        return frozenset(), usage_permissions.Reason.PERMISSION_UNKNOWN


ALLOCATION_DENIAL = (
    "利用を許可していない支払い区分は使わない。枯渇時の課金先が不明ならatk config usage --refreshで再取得する"
    "。クレジットは専用の接続を設定した場合だけ使う"
)


def connections_managed(engine: str) -> bool:
    if connections_configured(engine):
        return True
    return "subscription" not in allocation_kinds(engine)


STAGE_ORIGINS = {
    "explicit": "環境変数",
    "temporary": "一時指定",
    "user": "ユーザー設定",
    "decision": "期間配分の判断",
    "initial": "初回候補",
}


def subscription_covers_model(engine: str, model: str) -> bool:
    """同じTeamでもFableは席種で課金先が変わるため、直近の内数の観測を必要とする。 pyfltr: allow-comment(外部制約)"""
    if engine != "claude" or not model.removesuffix("[1m]").startswith(("fable", "claude-fable-")):
        return True
    from agent_toolkit._atk import claude_usage_refresh, config_usage, launch_refresh

    profile = usage_settings.read_metadata("claude")
    account = profile.get("account")
    fetch = config_usage.report_fetch(account)
    now = time.time()
    if not account or not fetch:
        return False
    if not 0 <= now - fetch["at"] <= usage_observation.FRESH_SECONDS:
        if not launch_refresh.usable_without_waiting(fetch["at"]) or not claude_usage_refresh.same_login(profile):
            return False
        claude_usage_refresh.refresh_claude_later()
    for row in usage_observation.latest_windows("claude", account):
        if row["window_id"] != "weekly_scoped" or row["observed_at"] < fetch["at"]:
            continue
        try:
            scope = json.loads(row["scope"])
        except ValueError, TypeError:
            continue
        label = scope.get("model") if isinstance(scope, dict) else None
        if isinstance(label, dict):
            label = label.get("display_name")
        if isinstance(label, str) and label.lower().split()[:1] == ["fable"]:
            used = row.get("used_percent")
            return (
                isinstance(used, (float, int)) and used < 100 and not row.get("rejected") and (row.get("resets_at") or 0) > now
            )
    return False


def _allocated_stage_candidates(snapshot: usage_allocation.Snapshot | None, stage: str) -> str | None:
    if snapshot is None or (saved := snapshot.last_decision) is None:
        return None
    candidates = []
    for candidate in saved.decision.candidates:
        if candidate.stage != stage:
            continue
        if candidate.engine != "agy" and (
            current_account(candidate.engine) != f"{candidate.engine}:{candidate.account}"
            or candidate.payment.value not in allocation_kinds(candidate.engine)
            or (
                candidate.payment == usage_permissions.Payment.SUBSCRIPTION
                and not subscription_covers_model(candidate.engine, candidate.model)
            )
        ):
            continue
        candidates.append(f"{candidate.engine}:{candidate.model}" + (f"/{candidate.effort}" if candidate.effort else ""))
    return ",".join(candidates) or None


def _matching_choices(
    saved: usage_allocation.SavedDecision, stage: str, candidate: ModelCandidate
) -> tuple[usage_allocation.Candidate, ...]:
    engine, model, effort = candidate
    account = f"agy:{antigravity_cli.USAGE_ACCOUNT}" if engine == "agy" else current_account(engine)
    return tuple(
        choice
        for choice in saved.decision.candidates
        if choice.stage == stage
        and choice.engine == engine
        and choice.account is not None
        and account == f"{engine}:{choice.account}"
        and (choice.effort or "medium") == effort
        and (choice.model == model or engine == "codex" and codex_models.same_model(choice.model, model))
    )


def prefer_metered(stage: str, candidate: ModelCandidate) -> bool:
    if candidate[0] not in {*payg_budget.ENGINES, "agy"}:
        return False
    snapshot = _allocation_snapshot()
    if snapshot is None or (saved := snapshot.last_decision) is None:
        return False
    choices = _matching_choices(saved, stage, candidate)
    return bool(choices and choices[0].payment == usage_permissions.Payment.PAYG)


def payment_passes(
    stage: str, regular: list[ModelCandidate], metered: list[ModelCandidate], allow_preference: bool
) -> list[tuple[PaygMode, list[ModelCandidate]]]:
    remaining = dict.fromkeys(metered)
    passes: list[tuple[PaygMode, list[ModelCandidate]]] = []
    for candidate in dict.fromkeys(regular):
        if allow_preference and candidate in remaining and prefer_metered(stage, candidate):
            passes.append(("only", [candidate]))
            del remaining[candidate]
        if not passes or passes[-1][0] != "exclude":
            passes.append(("exclude", []))
        passes[-1][1].append(candidate)
    if remaining:
        passes.append(("only", list(remaining)))
    return passes


def _legacy_stage_candidates(key: str) -> str | None:
    try:
        stored = config_settings.local_setting_strings(config_settings.load_config_strict())
        if (path := config_settings.shared_settings_path()) is not None:
            stored = stored | config_settings.load_shared_settings(path)
        value = stored.get(key)
        if value is None:
            return None
        config_settings.validate_mutable_setting(key, value, stored=True)
    except OSError, ValueError:
        return None
    return value


def model_family(engine: str, model: str) -> tuple[str, str]:
    if engine == "codex":
        model = codex_models.family_of(model) or model
    elif engine == "claude":
        model = model.removesuffix("[1m]")
    return engine, model


_REPLACED_MODELS = {("agy", "gemini-4-hydrogen"): "gemini-helium"}
_REPLACED_STAGES = frozenset({"review", "review_fast", "chores_fast", "write"})


def replacement_model(stage: str, engine: str, model: str) -> str:
    return _REPLACED_MODELS.get((engine, model), model) if stage in _REPLACED_STAGES else model


def _replace_retired_families(stage: str, value: str, launch_kind: str | None, *, cli: bool) -> str:
    rows: list[tuple[str, tuple[str, str], bool]] = []
    for raw in (item for item in value.split(",") if item):
        engine, model, effort = config_stage_models.parse_stage_model(raw)
        replaced = replacement_model(stage, engine, model)
        if replaced != model:
            raw = f"{engine}:{replaced}" + (f"/{effort}" if effort else "")
        rows.append((raw, model_family(engine, replaced), replaced != model))
    kept = {family for _raw, family, replaced in rows if not replaced}
    result = []
    for raw, family, replaced in rows:
        if replaced:
            if family in kept or not usable_user_candidates(stage, raw, launch_kind, cli=cli):
                continue
            kept.add(family)
        result.append(raw)
    return ",".join(result)


def with_default_families(stage: str, value: str, launch_kind: str | None = None, *, cli: bool = False) -> str:
    """期間配分の判断と初回候補が決めるのは並び順とeffortだけで、工程で使う候補の集合は狭めない。
    1つの枠が尽きた時も、同じ工程のほかの系列が回復しだい次の見直しを待たずに使われるようにするため。
    pyfltr: allow-comment(判断の理由)
    """
    candidates = [raw for raw in _replace_retired_families(stage, value, launch_kind, cli=cli).split(",") if raw]
    present = {model_family(*config_stage_models.parse_stage_model(raw)[:2]) for raw in candidates}
    missing = []
    for raw in config_settings.MODEL_DEFAULTS[f"{stage}_model"].split(","):
        family = model_family(*config_stage_models.parse_stage_model(raw)[:2])
        if family not in present:
            missing.append(raw)
            present.add(family)
    if missing:
        usable = usable_user_candidates(stage, ",".join(missing), launch_kind, cli=cli)
        candidates.extend(raw for raw in usable.split(",") if raw)
    return ",".join(candidates)


def initial_stage_candidates(snapshot: usage_allocation.Snapshot | None, stage: str) -> str:
    key = f"{stage}_model"
    if snapshot is not None and snapshot.cutover is not None:
        recorded = dict(snapshot.cutover.initial_models).get(stage)
        if recorded:
            return recorded
        return config_settings.MODEL_DEFAULTS[key]
    legacy = _legacy_stage_candidates(key)
    return legacy or config_settings.MODEL_DEFAULTS[key]


def usable_user_candidates(stage: str, value: str, launch_kind: str | None, *, cli: bool = False) -> str:
    recorded = candidate_exclusions.current_reasons(
        stage,
        launch_kind or ("write" if stage == "write" else "delegate"),
        now=datetime.datetime.now(datetime.UTC),
        include_scoped=False,
    )
    role = "orchestrate" if stage == "orchestrate" else "delegate"
    usable = []
    for raw in value.split(","):
        engine, model, effort = config_stage_models.parse_stage_model(raw)
        if engine in CREDITS_CONNECTION_KEYS:
            kinds = connection_order(engine, role, payg_mode="all")
        else:
            kinds = agy_payments(model) if engine == "agy" else ("subscription",)
        for kind in kinds:
            if cli and kind == "credits" and engine in CREDITS_CONNECTION_KEYS:
                continue
            if kind == "subscription" and engine in CREDITS_CONNECTION_KEYS and not subscription_covers_model(engine, model):
                continue
            if kind == "payg" and not config_stage_models.reference(engine, kind):
                continue
            scope = config_stage_models.connection_scope(engine, kind)
            rejected = stop_reasons.rejected_models(scope)
            catalog = config_stage_models.connection_catalog(engine, kind, fetch=False)
            resolved = model
            if catalog is not None:
                if engine == "codex" and model in codex_models.FAMILIES:
                    try:
                        resolved = codex_models.latest_model(
                            model, [{"model": name} for name in catalog if name not in rejected]
                        )
                    except ValueError:
                        continue
                levels = catalog.get(resolved)
                if resolved not in catalog or (levels and (effort or "medium") not in levels):
                    continue
            reason = recorded.get((engine, resolved, effort or "medium"))
            if resolved in rejected or (
                reason
                and candidate_exclusions.excludes_recorded(engine, reason)
                and not (engine == "agy" and kind != "subscription" and candidate_exclusions.quota_exclusion(engine, reason))
            ):
                continue
            usable.append(raw)
            break
    return ",".join(usable)


def stage_model_candidates(
    stage: str, *, launch_kind: str | None = None, filtered: list[str] | None = None, cli: bool = False
) -> tuple[str, str]:
    key = f"{stage}_model"
    if key not in config_settings.MODEL_DEFAULTS:
        raise KeyError(stage)
    env_name = config_settings.config_env_name(key)
    if explicit := runtime_environment.environment().get(env_name, ""):
        try:
            config_settings.validate_mutable_setting(key, explicit)
        except ValueError as error:
            raise ActionableError(
                Check.MISTAKE.explain(f"環境変数{env_name}の値が不正です（値: {explicit}）。{error}"),
                next_action=for_error(error, known=f"環境変数{env_name}を受理可能書式の値へ直すか解除して再実行する"),
            ) from error
        return explicit, "explicit"
    setting = f"{key}s"
    temporary = usage_settings.temporary_for_key(setting)
    if value := resolve_mutable_setting(setting, temporary=temporary):
        if runtime_environment.environment().get(config_settings.config_env_name(setting)):
            return value, "explicit"
        if setting in temporary:
            return value, "temporary"
        usable = usable_user_candidates(stage, value, launch_kind, cli=cli)
        if filtered is not None:
            included = set(usable.split(","))
            filtered.extend(raw for raw in value.split(",") if raw not in included)
        if usable:
            return usable, "user"
        if stage == "write":
            return value, "user"
    snapshot = _allocation_snapshot()
    if allocated := _allocated_stage_candidates(snapshot, stage):
        return with_default_families(stage, allocated, launch_kind, cli=cli), "decision"
    return with_default_families(stage, initial_stage_candidates(snapshot, stage), launch_kind, cli=cli), "initial"


def allocated_codex_fast(
    stage: str | None,
    model: str | None,
    payment: str | None = None,
    *,
    effort: str | None = None,
    now: datetime.datetime | None = None,
) -> codex_fast_mode.FastTier | None:
    if stage is None or model is None or payment is None:
        return None
    snapshot = _allocation_snapshot()
    if snapshot is None or (saved := snapshot.last_decision) is None:
        return None
    choices = _matching_choices(saved, stage, ("codex", model, effort or "medium"))
    metered = payment == "payg"
    fast = next(
        (choice.fast for choice in choices if (choice.payment == usage_permissions.Payment.PAYG) == metered),
        None,
    )
    if fast is None:
        return None
    instant = now or datetime.datetime.now(datetime.UTC)
    deadline = codex_fast_mode.allocation_deadline(saved.updated_at)
    if deadline is not None and instant >= deadline:
        return None
    return codex_fast_mode.FastTier(
        "priority" if fast else "default",
        f"期間配分の判断: {stage}工程の{model}を{'高速' if fast else '通常'}にする",
        "allocation",
        allowed_until=deadline,
        automatic=False,
    )


def connection_order(
    engine: str,
    role: str,
    *,
    orchestrator_prefer_payg: bool | None = None,
    payg_mode: PaygMode | None = None,
) -> tuple[ConnectionKind, ...]:
    if engine not in {"claude", "codex"}:
        raise KeyError(engine)
    selected_role: ConnectionRole = role if role in ("cli", "orchestrator", "orchestrate") else "delegate"
    order = _configured_connection_order(
        engine, selected_role, orchestrator_prefer_payg=orchestrator_prefer_payg, payg_mode=payg_mode
    )
    kinds = allocation_kinds(engine)
    return tuple(kind for kind in order if kind in kinds)


def in_connection_order(engine: str, kind: str | None, role: str) -> bool:
    """週予算が決めるのは従量課金の可否だけなので、ほかの接続では読まない。
    読むと、予算の記録を読めない間、従量課金を使わない会話の再開まで失敗する。 pyfltr: allow-comment(判断の理由)
    """
    ignores_budget = kind != "payg" and PAYG_MODE.get() != "only"
    return kind in connection_order(engine, role, payg_mode="exclude" if ignores_budget else None)


def agy_credits_ready(model: str | None) -> bool:
    limit = connection_limit.current()
    if (limit is not None and not limit.allows("agy", "credits")) or not model or not model.startswith("gemini-"):
        return False
    from agent_toolkit._atk import usage_materials

    return usage_materials.credits_available(resolve_mutable_setting("gemini_credits_api_key"))


def agy_payg_ready(model: str | None) -> bool:
    limit = connection_limit.current()
    return (
        (limit is None or limit.allows("agy", "payg"))
        and model is not None
        and bool(resolve_mutable_setting("gemini_payg_api_key"))
        and model in payg_budget.gemini_models()[0]
        and payg_budget_status("gemini").allowed
    )


def agy_payments(model: str | None) -> tuple[ConnectionKind, ...]:
    limit = connection_limit.current()
    if limit is not None:
        if limit.engine != "agy":
            return ()
        if not limit.prepaid:
            return (limit.kind,)
        return tuple(kind for kind in PREPAID_ORDER if kind != "credits" or agy_credits_ready(model))
    mode = PAYG_MODE.get()
    payg: tuple[ConnectionKind, ...] = ("payg",) if mode != "exclude" and agy_payg_ready(model) else ()
    if mode == "only":
        return payg
    return (*(kind for kind in PREPAID_ORDER if kind != "credits" or agy_credits_ready(model)), *payg)


def agy_offers(kind: ConnectionKind, model: str | None, effort: str | None) -> bool:
    if model in stop_reasons.rejected_models(config_stage_models.connection_scope("agy", kind)):
        return False
    catalog = config_stage_models.connection_catalog("agy", kind, fetch=False)
    if model is None or catalog is None:
        return True
    levels = catalog.get(model)
    return model in catalog and (not levels or (effort or "medium") in levels)


def agy_credits_replace_exhausted(engine: str, model: str, effort: str | None, reason: str) -> bool:
    return (
        engine == "agy"
        and candidate_exclusions.quota_exclusion(engine, reason)
        and agy_credits_ready(model)
        and agy_offers("credits", model, effort)
    )


def _configured_connection_order(
    engine: str,
    role: ConnectionRole,
    *,
    orchestrator_prefer_payg: bool | None,
    payg_mode: PaygMode | None,
) -> tuple[ConnectionKind, ...]:
    effective_mode = PAYG_MODE.get() if payg_mode is None else payg_mode
    if effective_mode == "exclude":
        return ("subscription",) if role in {"cli", "orchestrator"} else PREPAID_ORDER
    budget = payg_budget_status(engine)
    if effective_mode == "only":
        return ("payg",) if budget.allowed else ()
    if role in {"cli", "orchestrator"}:
        if orchestrator_prefer_payg is not None:
            prefer_payg = budget.allowed and orchestrator_prefer_payg
        else:
            prefer_payg = payg_has_sufficient_remaining(budget) or (
                budget.allowed and _orchestrator_weekly_high_utilization(engine)
            )
        if prefer_payg:
            return ("payg", "subscription")
        return ("subscription", "payg") if budget.allowed else ("subscription",)
    return (*PREPAID_ORDER, "payg") if budget.allowed else PREPAID_ORDER


def connections_configured(engine: str) -> bool:
    if engine == "claude":
        keys = ("claude_credits_env", "claude_payg_env")
    elif engine == "codex":
        keys = ("codex_credits_provider", "codex_payg_provider")
    else:
        raise KeyError(engine)
    stored = config_settings.load_config()
    return any(
        bool(runtime_environment.environment().get(config_settings.config_env_name(key), "") or stored.get(key)) for key in keys
    )


def mutable_setting_source(
    key: str,
    *,
    environment_source: str,
    temporary: Mapping[str, object],
    local: Mapping[str, object],
    shared: Mapping[str, object],
) -> str:
    if environment_source:
        return environment_source
    if key in temporary:
        return "一時指定"
    if key in config_settings.ACCOUNT_SETTING_ENGINE:
        return "アカウントの設定"
    if key in config_settings.PAYG_BUDGET_KEYS and (
        config_settings.payg_account_budget(
            key, local=config_settings.local_setting_strings(local), shared=config_settings.local_setting_strings(shared)
        )[1]
        is not None
    ):
        return "アカウントの設定"
    if key in config_settings.SHARED_SETTING_KEYS and key in shared:
        return "共有"
    if key in local:
        return "保存値"
    return "省略時の値"


def current_account(engine: str) -> str | None:
    try:
        profile = usage_settings.read_metadata(engine)
    except OSError, ValueError:
        return None
    return config_settings.account_identifier(engine, profile.get("account_key" if engine == "claude" else "account"))


def legacy_account_settings() -> dict[str, str]:
    local = config_settings.local_setting_strings(config_settings.load_config_strict())
    return {key: local[key] for key in config_settings.ACCOUNT_SETTING_ENGINE if key in local}


def resolve_for_current_account(key: str) -> str:
    engine = config_settings.ACCOUNT_SETTING_ENGINE[key]
    return resolve_mutable_setting(key, account=current_account(engine))


def codex_auto_reset_enabled() -> bool:
    return resolve_for_current_account("codex_auto_reset") == "true"


def codex_auto_reset_enabled_for(identity: str) -> bool:
    account = config_settings.account_identifier("codex", identity)
    if account is None:
        return False
    return resolve_mutable_setting("codex_auto_reset", account=account) == "true"


def limit_policy_in(snapshot: usage_allocation.Snapshot | None, engine: str) -> tuple[usage_allocation.LimitPolicy, str]:
    initial = INITIAL_LIMIT_POLICIES[engine]
    if snapshot is None or (saved := snapshot.last_decision) is None:
        return initial, "initial"
    for policy in saved.decision.limits:
        if policy.engine == engine:
            return policy, "decision"
    return initial, "initial"


def limit_policy_with_origin(engine: str) -> tuple[usage_allocation.LimitPolicy, str]:
    return limit_policy_in(_allocation_snapshot(), engine)


def limit_policy(engine: str) -> usage_allocation.LimitPolicy:
    return limit_policy_with_origin(engine)[0]


def claude_weekly_guard_enabled() -> bool:
    return temporary_settings().get("claude_weekly_reserve") != "off"


def codex_reserve_margin() -> str | None:
    reserve = limit_policy("codex").reserve_percent
    if reserve is None or codex_auto_reset_enabled():
        return None
    return str(reserve)


def resolve_mutable_setting(
    key: str,
    *,
    fallback: str | None = None,
    local: Mapping[str, str] | None = None,
    local_error: ValueError | None = None,
    shared: Mapping[str, str] | None = None,
    temporary: Mapping[str, str] | None = None,
    account: str | None = None,
) -> str:
    if key not in config_settings.MUTABLE_KEY_DEFAULTS:
        raise KeyError(key)
    env_name = config_settings.config_env_name(key)
    env_value = "" if key in config_settings.SAVED_ONLY_KEYS else runtime_environment.environment().get(env_name, "")
    value = (
        None
        if key in config_settings.SAVED_ONLY_KEYS
        else (env_value or (usage_settings.temporary_for_key(key) if temporary is None else temporary).get(key))
    )
    stored = value is None
    if value is None:
        if local_error is not None:
            raise local_error
        value = config_settings.raw_mutable_setting(key, fallback=fallback, local=local, shared=shared, account=account)
        if key == "repositories":
            return value
    try:
        config_settings.validate_mutable_setting(key, value, stored=stored)
    except ValueError as error:
        source = f"環境変数{env_name}" if env_value else f"設定キー{key}"
        next_action = (
            f"環境変数{env_name}を受理可能書式の値へ直すか解除して再実行する"
            if env_value
            else f"`atk config set {key} <VALUE>`で受理可能書式の値へ直して再実行する"
        )
        displayed = "[REDACTED]" if key in env_values.SECRET_LINE_KEYS or key in env_values.GEMINI_KEYS else value
        raise ActionableError(
            Check.MISTAKE.explain(f"{source}の値が不正です（値: {displayed}）。{error}"),
            next_action=for_error(error, known=next_action),
        ) from error
    if key == "account_settings":
        table = config_settings.parse_account_settings(value, keep_unknown=True)
        for row in table.values():
            for retired in config_settings.RETIRED_PERMISSIONS:
                row.pop(retired, None)
        return json.dumps({name: row for name, row in table.items() if row}, ensure_ascii=False, sort_keys=True)
    return config_settings.normalize_setting(key, value)
