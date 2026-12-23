from __future__ import annotations

import contextlib
import contextvars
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
    env_values,
    payg_budget,
    payg_spending,
    runtime_environment,
    unavailable_candidates,
    usage_allocation,
    usage_forecast,
    usage_observation,
    usage_permissions,
    usage_settings,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.usage_settings import temporary_settings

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
    """表示のために接続順を調べる間は、未精算の仮計上を更新せずに予算へ含める。  pyfltr: allow-comment"""
    with _BUDGET_PREVIEW.set(True):
        yield


type ModelCandidate = tuple[str, str, str]
_LAUNCH_CHOICE: contextvars.ContextVar[tuple[str, ModelCandidate] | None] = contextvars.ContextVar(
    "launch_choice", default=None
)


@contextlib.contextmanager
def payg_mode_scope(mode: PaygMode, choice: tuple[str, ModelCandidate] | None = None) -> Generator[None]:
    launch = _LAUNCH_CHOICE.set(choice)
    token = PAYG_MODE.set(mode)
    try:
        yield
    finally:
        PAYG_MODE.reset(token)
        _LAUNCH_CHOICE.reset(launch)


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
) -> payg_budget.PaygBudgetStatus:
    """従量課金の週次予算の判定を返す。

    `include_peers`は、同じアカウント名を設定したremote_hostsの端末の使用額を合算するかを選ぶ。
    他端末へ自端末分の使用額を返す`atk config snapshot`は合算しない値を使う。
    可否は、この端末の財布に仮計上した未確定の見込み額も含めて判定する。
    pyfltr: allow-comment
    """
    raw_budget = resolve_mutable_setting(payg_budget.budget_setting_key(engine))
    codex_payg = resolve_mutable_setting("codex_payg_provider")
    account = payg_budget.parse_account(resolve_mutable_setting(payg_budget.account_setting_key(engine)))
    status = payg_budget.check_payg_budget(
        engine,
        raw_budget,
        codex_payg_provider=codex_payg,
        include_usage_when_disabled=include_usage_when_disabled,
        account=account,
    )
    if include_peers and account:
        hosts = config_settings.parse_remote_hosts(resolve_mutable_setting("remote_hosts"))
        status = payg_peers.shared_status(status, hosts, refresh=refresh_peers)
    if not include_reservations:
        return status
    return payg_spending.default().with_reservations(status, refresh=not _BUDGET_PREVIEW.get())


def payg_turn_fits(engine: str, *, model: str | None, role: str) -> bool:
    """従量課金の新しいturnを、今の週予算と使用額で始められる見込みかを返す。 pyfltr: allow-comment"""
    status = payg_budget_status(engine, refresh_peers=True, include_reservations=False)
    return payg_spending.default().fits(status, model, role)


def open_payg_turn(
    engine: str, *, launch: str, turn: str, model: str | None, role: str, session_id: str | None = None
) -> payg_spending.Turn:
    """従量課金の新しいturnの見込み額を、最新の週予算と使用額で仮計上する。

    開始しない場合は`payg_spending.Refused`を送出する。
    pyfltr: allow-comment
    """
    return payg_spending.default().open(
        payg_budget_status(engine, refresh_peers=True, include_reservations=False),
        reserve_shared=payg_remote.reserve,
        codex_payg_provider=resolve_mutable_setting("codex_payg_provider"),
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


CREDITS_CONNECTION_KEYS = {"claude": "claude_credits_env", "codex": "codex_credits_provider"}


def _allocation_snapshot() -> usage_allocation.Snapshot | None:
    try:
        return usage_allocation.Store(usage_observation.state_dir(), f"local:{usage_settings.context_id()}").snapshot()
    except OSError, ValueError, sqlite3.Error:
        return None


def allocation_kinds(engine: str) -> frozenset[str]:
    """ユーザーがこのアカウントに許した接続の種類を返す。読めなければ空集合にして閉じる。  pyfltr: allow-comment

    従量課金は週予算（`connection_order`の判定）で決めるため、ここでは常に含める。
    """
    return allocation_with_reason(engine)[0]


def allocation_with_reason(engine: str) -> tuple[frozenset[str], usage_permissions.Reason | None]:
    from agent_toolkit._atk import billing_connection

    snapshot = _allocation_snapshot()
    if snapshot is None:
        return frozenset(), usage_permissions.Reason.PERMISSION_UNKNOWN
    try:
        profile = billing_connection.profile_for_launch(engine)
    except OSError, ValueError:
        # 観測の記録を読めない時は、未観測と区別して全ての区分を閉じる。  pyfltr: allow-comment
        return frozenset(), usage_permissions.Reason.PERMISSION_UNKNOWN
    # 区分ごとに読み直すと途中の読取失敗で別の行へ切り替わるため、1回読んだアカウントを使い続ける。  pyfltr: allow-comment
    account = config_settings.account_identifier(engine, profile.get("account_key" if engine == "claude" else "account"))
    identity = account.partition(":")[2] if account else None

    try:
        kinds = frozenset({"subscription", "payg"})
        if resolve_mutable_setting(CREDITS_CONNECTION_KEYS[engine]):
            kinds |= {"credits"}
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
    """接続を切り替えて起動するかを返す。  pyfltr: allow-comment

    接続を設定していなくても、サブスクリプションの許可を外したら閉じるために管理する。
    """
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
"""工程の候補列の出所と表示名。  pyfltr: allow-comment"""


def subscription_covers_model(engine: str, model: str) -> bool:
    """同じTeamでもFableは席種で課金先が変わるため、直近の内数の観測を必要とする。  pyfltr: allow-comment"""
    if engine != "claude" or not model.removesuffix("[1m]").startswith(("fable", "claude-fable-")):
        return True
    from agent_toolkit._atk import config_usage

    account = usage_settings.read_metadata("claude").get("account")
    fetch = config_usage.report_fetch(account)
    now = time.time()
    if not account or not fetch or not 0 <= now - fetch["at"] <= usage_observation.FRESH_SECONDS:
        return False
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
    """保存済みの配分判断が許可の版と一致すれば、その工程の許可された候補を設定値の書式で返す。  pyfltr: allow-comment"""
    saved = snapshot.last_decision if snapshot else None
    if snapshot is None or saved is None or saved.revisions.permission != snapshot.revisions.permission:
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
    if candidate[0] not in payg_budget.ENGINES:
        return False
    snapshot = _allocation_snapshot()
    if snapshot is None or (saved := snapshot.current) is None or saved.decision.next_review_at <= time.time():
        return False
    choices = _matching_choices(saved, stage, candidate)
    return bool(choices and choices[0].payment == usage_permissions.Payment.PAYG)


def payment_passes(
    stage: str, regular: list[ModelCandidate], metered: list[ModelCandidate], allow_preference: bool
) -> list[tuple[PaygMode, list[ModelCandidate]]]:
    """各候補の従量優先をその候補の位置で試し、指定のない従量接続は最後に回す。  pyfltr: allow-comment"""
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
    """移行前に保存した工程別モデルの値を返す。読めない値と未保存は`None`にする。  pyfltr: allow-comment"""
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
    """候補を比べる単位（エンジンとモデルの系列）を返す。  pyfltr: allow-comment

    Codexは系列名と版付きの名前を、Claudeは`[1m]`などの接尾辞の有無をそろえる。
    """
    if engine == "codex":
        model = codex_models.family_of(model) or model
    elif engine == "claude":
        model = model.removesuffix("[1m]")
    return engine, model


_REPLACED_MODELS = {("agy", "gemini-4-hydrogen"): "gemini-helium"}
_REPLACED_STAGES = frozenset({"review", "review_fast", "chores_fast", "write"})


def replacement_model(stage: str, engine: str, model: str) -> str:
    """既定から外した系列を、同じ工程で引き継ぐ系列の名前へ替える。それ以外は同じ名前を返す。  pyfltr: allow-comment"""
    return _REPLACED_MODELS.get((engine, model), model) if stage in _REPLACED_STAGES else model


def _replace_retired_families(stage: str, value: str, launch_kind: str | None) -> str:
    """保存済みの判断と初回候補に残る、既定から外した系列を置き換える。  pyfltr: allow-comment

    並び順とeffortは保ち、使えない置換後の候補と、既に別の位置にある系列は除く。
    """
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
            if family in kept or not usable_user_candidates(stage, raw, launch_kind):
                continue
            kept.add(family)
        result.append(raw)
    return ",".join(result)


def with_default_families(stage: str, value: str, launch_kind: str | None = None) -> str:
    """工程の既定の系列のうち候補列に無いものを、既定の順とeffortで末尾に補う。  pyfltr: allow-comment

    期間配分の判断と初回候補が決めるのは並び順とeffortだけで、工程で使う候補の集合は狭めない。
    1つの枠が尽きた時も、同じ工程のほかの系列が回復しだい次の見直しを待たずに使われるようにするため。
    補う候補はユーザー設定と同じく、許可された接続のいずれかで使えるものに限る。
    """
    candidates = [raw for raw in _replace_retired_families(stage, value, launch_kind).split(",") if raw]
    present = {model_family(*config_stage_models.parse_stage_model(raw)[:2]) for raw in candidates}
    missing = []
    for raw in config_settings.MODEL_DEFAULTS[f"{stage}_model"].split(","):
        family = model_family(*config_stage_models.parse_stage_model(raw)[:2])
        if family not in present:
            missing.append(raw)
            present.add(family)
    if missing:
        candidates.extend(raw for raw in usable_user_candidates(stage, ",".join(missing), launch_kind).split(",") if raw)
    return ",".join(candidates)


def initial_stage_candidates(snapshot: usage_allocation.Snapshot | None, stage: str) -> str:
    """判断がない工程の初回候補を返す。  pyfltr: allow-comment

    移行の記録があれば、移行時に一度だけ読んだ値を使い、以後の保存値は読まない。
    移行前は保存値を、保存値がなければ初回候補の既定値を使う。
    """
    key = f"{stage}_model"
    if snapshot is not None and snapshot.cutover is not None:
        recorded = dict(snapshot.cutover.initial_models).get(stage)
        if recorded:
            return recorded
        return config_settings.MODEL_DEFAULTS[key]
    legacy = _legacy_stage_candidates(key)
    return legacy or config_settings.MODEL_DEFAULTS[key]


def usable_user_candidates(stage: str, value: str, launch_kind: str | None) -> str:
    """明示した候補は置換せず、許可された接続のいずれかで使えるものを残す。 pyfltr: allow-comment"""
    recorded = unavailable_candidates.load_unavailable_candidates(
        stage,
        launch_kind or ("write" if stage == "write" else "delegate"),
        now=datetime.datetime.now(datetime.UTC),
        include_scoped=False,
    )
    role = "orchestrate" if stage == "orchestrate" else "delegate"
    usable = []
    for raw in value.split(","):
        engine, model, effort = config_stage_models.parse_stage_model(raw)
        kinds = connection_order(engine, role, payg_mode="all") if engine in CREDITS_CONNECTION_KEYS else ("subscription",)
        for kind in kinds:
            if kind == "subscription" and engine in CREDITS_CONNECTION_KEYS and not subscription_covers_model(engine, model):
                continue
            if kind == "payg" and not config_stage_models.reference(engine, kind):
                continue
            scope = config_stage_models.connection_scope(engine, kind)
            rejected = unavailable_candidates.rejected_models(scope)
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
                and not agy_credits_replace_exhausted(engine, resolved, reason)
            ):
                continue
            usable.append(raw)
            break
    return ",".join(usable)


def stage_model_candidates(stage: str, *, launch_kind: str | None = None, filtered: list[str] | None = None) -> tuple[str, str]:
    """環境変数、一時指定、ユーザー設定、期間配分の判断、初回候補の順で候補列と出所を返す。  pyfltr: allow-comment"""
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
                next_action=f"環境変数{env_name}を受理可能書式の値へ直すか解除して再実行する",
            ) from error
        return explicit, "explicit"
    setting = f"{key}s"
    temporary = temporary_settings()
    if value := resolve_mutable_setting(setting, temporary=temporary):
        if runtime_environment.environment().get(config_settings.config_env_name(setting)):
            return value, "explicit"
        if setting in temporary:
            return value, "temporary"
        usable = usable_user_candidates(stage, value, launch_kind)
        if filtered is not None:
            included = set(usable.split(","))
            filtered.extend(raw for raw in value.split(",") if raw not in included)
        if usable:
            return usable, "user"
        if stage == "write":
            return value, "user"
    snapshot = _allocation_snapshot()
    if allocated := _allocated_stage_candidates(snapshot, stage):
        return with_default_families(stage, allocated, launch_kind), "decision"
    return with_default_families(stage, initial_stage_candidates(snapshot, stage), launch_kind), "initial"


def allocated_codex_fast(
    stage: str | None,
    model: str | None,
    payment: str | None = None,
    *,
    effort: str | None = None,
    now: datetime.datetime | None = None,
) -> codex_fast_mode.FastTier | None:
    """工程・候補・支払いの速度判断を、次の見直しと同額期間の境界まで使う。  pyfltr: allow-comment"""
    if stage is None or model is None or payment is None:
        return None
    snapshot = _allocation_snapshot()
    saved = snapshot.last_decision if snapshot else None
    if snapshot is None or saved is None or saved.revisions.permission != snapshot.revisions.permission:
        return None
    choices = _matching_choices(saved, stage, ("codex", model, effort or "medium"))
    fast = next((choice.fast for choice in choices if choice.payment.value == payment), None)
    if fast is None:
        return None
    instant = now or datetime.datetime.now(datetime.UTC)
    deadline = codex_fast_mode.allocation_deadline(saved.updated_at, saved.decision.next_review_at)
    if not saved.updated_at <= instant.timestamp() < deadline.timestamp():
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
    return _apply_decided_payments(engine, tuple(kind for kind in order if kind in kinds))


def _decided_payments(engine: str) -> tuple[ConnectionKind, ...]:
    launch = _LAUNCH_CHOICE.get()
    if launch is None or launch[1][0] != engine:
        return ()
    snapshot = _allocation_snapshot()
    saved = snapshot.last_decision if snapshot else None
    if snapshot is None or saved is None or saved.revisions.permission != snapshot.revisions.permission:
        return ()
    return tuple(choice.payment.value for choice in _matching_choices(saved, *launch))


def agy_credits_ready(model: str | None) -> bool:
    """Gemini系の候補が特典の経路で起動できるかを返す。キーの登録が特典の利用許可を兼ねる。  pyfltr: allow-comment"""
    if not model or not model.startswith("gemini-"):
        return False
    from agent_toolkit._atk import usage_materials

    return usage_materials.credits_available(resolve_mutable_setting("gemini_credits_api_key"))


def agy_payments(model: str | None) -> tuple[str, ...]:
    """agyの候補が試す支払い区分の順を返す。  pyfltr: allow-comment

    Gemini系は特典を使える間、サブスクリプションの後ろに特典を並べる。判断は両者の順序だけを変え、
    選ばなかった区分も削らない（`_apply_decided_payments`と同じ規則）。
    従量課金と使えない特典は、判断が先頭に選んだ時だけ先頭に置く。
    ただしGemini系の特典が残高不足かキーなしで使えない間は、判断が先頭に選んでもサブスクリプションの後ろに置く。
    サブスクリプションで起動でき、その枯渇が分かった起動では特典の確認で起動前に外れる。
    """
    base = ("subscription", "credits") if agy_credits_ready(model) else ("subscription",)
    decided = _decided_payments("agy")
    ranked = tuple(sorted(base, key=lambda kind: decided.index(kind) if kind in decided else len(decided)))
    if decided and decided[0] == "credits" and model and model.startswith("gemini-") and "credits" not in base:
        return (*ranked, "credits")
    if decided and decided[0] not in base:
        return (decided[0], *ranked)
    return ranked


_AGY_SUBSCRIPTION_EXHAUSTED: contextvars.ContextVar[bool] = contextvars.ContextVar("agy_subscription_exhausted", default=False)


@contextlib.contextmanager
def agy_subscription_exhausted(exhausted: bool = True) -> Generator[None]:
    """サブスクリプションの枯渇が分かった起動で、agyの接続にサブスクリプションを選ばせない。  pyfltr: allow-comment"""
    token = _AGY_SUBSCRIPTION_EXHAUSTED.set(exhausted)
    try:
        yield
    finally:
        _AGY_SUBSCRIPTION_EXHAUSTED.reset(token)


def agy_payment(model: str | None = None) -> str:
    """agyの起動が使う支払い区分を返す。枯渇の分かった起動ではサブスクリプションを除く。  pyfltr: allow-comment"""
    payments = agy_payments(model)
    if _AGY_SUBSCRIPTION_EXHAUSTED.get():
        payments = tuple(kind for kind in payments if kind != "subscription") or payments
    return payments[0]


def agy_credits_replace_exhausted(engine: str, model: str, reason: str) -> bool:
    """agyのサブスクリプションの枯渇による除外を、特典の経路で起動して置き換えられるかを返す。  pyfltr: allow-comment"""
    return engine == "agy" and candidate_exclusions.quota_exclusion(engine, reason) and agy_credits_ready(model)


def _apply_decided_payments(engine: str, order: tuple[ConnectionKind, ...]) -> tuple[ConnectionKind, ...]:
    """サブスクリプションとクレジットの順を判断に合わせる。  pyfltr: allow-comment

    従量課金の位置は週予算と役割の規則のまま保ち、判断が触れない区分は元の順で後ろに置く。
    """
    decided = [kind for kind in _decided_payments(engine) if kind != "payg"]
    if not decided:
        return order
    slots = [index for index, kind in enumerate(order) if kind != "payg"]
    movable = [order[index] for index in slots]
    ranked = sorted(movable, key=lambda kind: decided.index(kind) if kind in decided else len(decided))
    result = list(order)
    for index, kind in zip(slots, ranked, strict=True):
        result[index] = kind
    return tuple(result)


def _configured_connection_order(
    engine: str,
    role: ConnectionRole,
    *,
    orchestrator_prefer_payg: bool | None,
    payg_mode: PaygMode | None,
) -> tuple[ConnectionKind, ...]:
    effective_mode = PAYG_MODE.get() if payg_mode is None else payg_mode
    budget = payg_budget_status(engine)
    if effective_mode == "only":
        return ("payg",) if budget.allowed else ()
    if role in {"cli", "orchestrator"}:
        if effective_mode == "exclude":
            return ("subscription",)
        if orchestrator_prefer_payg is not None:
            prefer_payg = budget.allowed and orchestrator_prefer_payg
        else:
            prefer_payg = payg_has_sufficient_remaining(budget) or (
                budget.allowed and _orchestrator_weekly_high_utilization(engine)
            )
        if prefer_payg:
            return ("payg", "subscription")
        return ("subscription", "payg") if budget.allowed else ("subscription",)
    if role == "orchestrate":
        if effective_mode == "exclude":
            return ("subscription",)
        return ("subscription", "payg") if budget.allowed else ("subscription",)
    base: tuple[ConnectionKind, ...] = ("credits", "subscription")
    if effective_mode == "exclude":
        return base
    return (*base, "payg") if budget.allowed else base


def connections_configured(engine: str) -> bool:
    if engine == "claude":
        keys = ("claude_credits_env", "claude_payg_env")
    elif engine == "codex":
        keys = ("codex_credits_provider", "codex_payg_provider")
    else:
        raise KeyError(engine)
    stored = config_settings.load_config()
    if (path := config_settings.shared_settings_path(fetch_if_stale=True)) is not None:
        stored = config_settings.load_shared_settings(path) | stored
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
    """このホストで直近に観測したengineのアカウントの行のキーを返す。分からなければ`None`にする。  pyfltr: allow-comment"""
    try:
        profile = usage_settings.read_metadata(engine)
    except OSError, ValueError:
        return None
    return config_settings.account_identifier(engine, profile.get("account_key" if engine == "claude" else "account"))


def legacy_account_settings() -> dict[str, str]:
    """端末の保存値に残る、アカウントごとの設定キーの値を返す。値の解決には使わず、移行と表示に使う。  pyfltr: allow-comment"""
    local = config_settings.local_setting_strings(config_settings.load_config_strict())
    return {key: local[key] for key in config_settings.ACCOUNT_SETTING_ENGINE if key in local}


def resolve_for_current_account(key: str) -> str:
    """アカウントごとに値を持てるキーを、このホストの現在のアカウントの行を含めて解決する。  pyfltr: allow-comment"""
    engine = config_settings.ACCOUNT_SETTING_ENGINE[key]
    return resolve_mutable_setting(key, account=current_account(engine))


def codex_auto_reset_enabled() -> bool:
    return resolve_for_current_account("codex_auto_reset") == "true"


def codex_auto_reset_enabled_for(identity: str) -> bool:
    """RPCで認証したアカウントの行で、リセット権の自動使用の許可を返す。識別できなければ許さない。  pyfltr: allow-comment"""
    account = config_settings.account_identifier("codex", identity)
    if account is None:
        return False
    return resolve_mutable_setting("codex_auto_reset", account=account) == "true"


INITIAL_LIMIT_POLICIES = {
    "claude": usage_allocation.LimitPolicy(engine="claude", wait="always", reserve_percent=None),
    "codex": usage_allocation.LimitPolicy(engine="codex", wait="five-hour", reserve_percent=None),
}
"""判断がない時の上限の方針。どちらも週枠を残さない（Claudeの`reserve_percent`は判定に使わない）。  pyfltr: allow-comment"""


def limit_policy_in(snapshot: usage_allocation.Snapshot | None, engine: str) -> tuple[usage_allocation.LimitPolicy, str]:
    """許可の版が一致する最新の判断の方針と`decision`、なければ初回方針と`initial`を返す。  pyfltr: allow-comment"""
    initial = INITIAL_LIMIT_POLICIES[engine]
    saved = snapshot.last_decision if snapshot else None
    if snapshot is None or saved is None or saved.revisions.permission != snapshot.revisions.permission:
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
    """Claudeの週次枠の保護が有効か。一時指定`claude_weekly_reserve off`の間だけ偽を返す。  pyfltr: allow-comment

    期間配分の判断のClaudeの`reserve_percent`は見ない（保存済みの値も保護を入切しない）。
    """
    return temporary_settings().get("claude_weekly_reserve") != "off"


def codex_reserve_margin() -> str | None:
    """Codexの週次枠を取り置くなら余裕幅（%）を、取り置かないなら`None`を返す。  pyfltr: allow-comment

    `codex_auto_reset`がONのアカウントは利用上限でリセット権を使うため、取り置きを無効として扱う。
    """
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
        else (env_value or (temporary_settings() if temporary is None else temporary).get(key))
    )
    stored = value is None
    if value is None:
        if local_error is not None:
            raise local_error
        value = config_settings.raw_mutable_setting(key, fallback=fallback, local=local, shared=shared, account=account)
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
            Check.MISTAKE.explain(f"{source}の値が不正です（値: {displayed}）。{error}"), next_action=next_action
        ) from error
    if key == "account_settings":
        table = config_settings.parse_account_settings(value, keep_unknown=True)
        for row in table.values():
            for retired in config_settings.RETIRED_PERMISSIONS:
                row.pop(retired, None)
        return json.dumps({name: row for name, row in table.items() if row}, ensure_ascii=False, sort_keys=True)
    return config_settings.normalize_setting(key, value)
