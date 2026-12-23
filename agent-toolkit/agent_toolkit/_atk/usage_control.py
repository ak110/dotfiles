from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, overload

import pydantic

from agent_toolkit._atk import (
    codex_global_resets,
    config_resolution,
    config_settings,
    config_stage_models,
    managed_temp,
    payg_remote,
    usage_materials,
)
from agent_toolkit._atk.usage_store import digest, local_store
from agent_toolkit._common import (
    delegated_session,
    display_time,
    effort,
    model_catalog,
    payg_budget,
    payg_wallet,
    usage_forecast,
    usage_pacing,
    usage_settings,
)
from agent_toolkit._common import usage_allocation as allocation
from agent_toolkit._common import usage_permissions as permissions
from agent_toolkit._common.rejection import Check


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
    continue_with: NotRequired[Literal["connection", "candidate"]]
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
                "account_key": digest(dataclasses.asdict(row.account.account)),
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
            and saved.decision.basis == usage_materials.review_basis(snapshot)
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
    if policy.continue_with is not None:
        view["continue_with"] = policy.continue_with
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
            *usage_materials.CREDITS_KEYS.values(),
            *usage_materials.PAYG_KEYS.values(),
        }
    )
    try:
        sources = usage_materials.setting_sources() | usage_settings.temporary_settings()
    except ValueError, OSError:
        sources = {}
    catalogs, models = usage_materials.model_inputs(snapshot)
    return digest(
        [
            snapshot.revisions.permission,
            [
                row.model_dump(mode="json", exclude={"observed_at": True, "windows": {"__all__": {"observed_at"}}})
                for row in snapshot.observations
            ],
            usage_materials.quota_windows(),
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
            **({"account_key": digest({"product": engine, "identity": account})} if redact else {"account": account}),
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


class DraftedSnapshot(ReviewSnapshot):
    decision_draft: dict[str, Any]
    candidate_choices: list[dict[str, Any]]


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


def review_due() -> bool:
    store = local_store()
    return store.due(basis=usage_materials.review_basis(store.snapshot()))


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
            if not isinstance(current, payg_wallet.SharedDecision) or digest(current.model_dump(mode="json")) != reused[engine]:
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


class ReviewDecision(allocation.Decision):
    concurrency: pydantic.PositiveInt = pydantic.Field(description="工程を並行する担当数")
    limits: tuple[allocation.LimitPolicy, ...] = pydantic.Field(
        min_length=2, max_length=2, description="ClaudeとCodexを1件ずつ指定する"
    )


_INITIAL_LIMITS = (
    allocation.LimitPolicy(engine="claude", wait="always"),
    allocation.LimitPolicy(engine="codex", wait="five-hour"),
)


class Submission(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    claim: allocation.Claim
    decision: ReviewDecision


def _validate(snapshot: allocation.Snapshot, decision: allocation.Decision) -> None:
    _validate_hold(snapshot, decision)
    for candidate in decision.candidates:
        _validate_candidate(snapshot, candidate)


def _validate_hold(snapshot: allocation.Snapshot, decision: allocation.Decision) -> None:
    hold = decision.reset_hold
    if hold is not None:
        if not any(
            row.codex_auto_reset and row.account.account == permissions.Account("codex", hold.account)
            for row in snapshot.permissions
        ):
            raise ValueError(Check.AUTHORITY.explain("reset_holdはリセット権の自動使用を許可したCodexのアカウントに限る"))
        observed = usage_materials.codex_weekly_end(hold.account)
        if observed is None or not usage_forecast.same_window(hold.window_end, observed):
            raise ValueError(
                Check.AUTHORITY.explain(
                    "reset_holdのwindow_endには、今のCodexアカウントで観測した週の枠の次回リセット時刻"
                    "（snapshotの観測のresets_at）を指定する"
                )
            )


def _validate_candidate(snapshot: allocation.Snapshot, candidate: allocation.Candidate) -> None:
    defaults = config_settings.MODEL_DEFAULTS[f"{candidate.stage}_model"]
    allowed = {config_resolution.model_family(*config_stage_models.parse_stage_model(raw)[:2]) for raw in defaults.split(",")}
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


def _accepted(check: Callable[[], None]) -> bool:
    try:
        check()
    except ValueError:
        return False
    return True


def candidate_choices(snapshot: allocation.Snapshot) -> list[dict[str, Any]]:
    """今の許可・アカウント・モデル一覧で`commit`が受け付ける候補を、工程ごとの既定の順で返す。  pyfltr: allow-comment"""
    accounts = {row.account.account.product: row.account.account.identity for row in snapshot.permissions}
    found = []
    for key, defaults in config_settings.MODEL_DEFAULTS.items():
        for raw in defaults.split(","):
            engine, model, level = config_stage_models.parse_stage_model(raw)
            if engine not in accounts:
                continue
            family = config_resolution.model_family(engine, model)
            for payment in permissions.Payment:
                catalog = config_stage_models.connection_catalog(engine, payment.value, fetch=False) or {}
                names = (
                    [model]
                    if engine == "claude"
                    else [name for name in catalog if config_resolution.model_family(engine, name) == family]
                )
                for name in names:
                    candidate = allocation.Candidate.model_validate(
                        {
                            "stage": key.removesuffix("_model"),
                            "engine": engine,
                            "model": name,
                            "effort": level,
                            "payment": payment,
                            "account": accounts[engine],
                        }
                    )
                    if _accepted(lambda row=candidate: _validate_candidate(snapshot, row)):
                        found.append(candidate.model_dump(mode="json", exclude_none=True))
    return found


def decision_draft(snapshot: allocation.Snapshot) -> dict[str, Any]:
    """値を書き換えれば`commit`が受け付ける判断の原稿を返す。判断の理由は書くまで保存できないよう空にする。

    直前の判断のうち今も受け付ける値を引き継ぐ。  pyfltr: allow-comment
    """
    saved = snapshot.last_decision.decision if snapshot.last_decision is not None else None
    limits = saved.limits if saved is not None and len(saved.limits) == 2 else _INITIAL_LIMITS
    draft: dict[str, Any] = {
        "reason": "",
        "next_review_at": int(time.time()) + 1500,
        "candidates": [
            row.model_dump(mode="json", exclude_none=True)
            for row in (
                candidate.model_copy(
                    update={"model": config_resolution.replacement_model(candidate.stage, candidate.engine, candidate.model)}
                )
                for candidate in (saved.candidates if saved is not None else ())
            )
            if _accepted(lambda row=row: _validate_candidate(snapshot, row))
        ],
        "concurrency": (saved.concurrency if saved is not None else None) or 1,
        "limits": [policy.model_dump(mode="json") for policy in limits],
    }
    if saved is not None and saved.reset_hold is not None and _accepted(lambda: _validate_hold(snapshot, saved)):
        draft["reset_hold"] = saved.reset_hold.model_dump(mode="json")
    return draft


def save_claim(*, work_revision: str | None, reset_check: bool) -> dict[str, str | None]:
    session = delegated_session.current_conversation_session_id(os.environ)
    if not session:
        raise ValueError("所有の保存には会話の識別子が必要")
    directory = managed_temp.resolve_session_temp(session)
    response = review("claim", None, work_revision=work_revision, reset_check=reset_check)
    if "decision_draft" not in response:
        return {"claim": None}
    with (
        tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False, suffix=".json") as submission,
        tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False, suffix=".json") as materials,
    ):
        json.dump(
            {"claim": response["claim"], "decision": response["decision_draft"]}, submission, ensure_ascii=False, indent=2
        )
        json.dump(
            {k: v for k, v in response.items() if k not in {"claim", "decision_draft"}}, materials, ensure_ascii=False, indent=2
        )
        return {"materials": materials.name, "submission": submission.name}


_FIELD_NOTES = {
    "snapshot": "許可と利用枠の観測。observationsのreset_countが、Codexのリセット権の在庫（nullは未観測）",
    "catalogs": "接続ごとのモデル一覧。nullの接続は取得できなかったので候補にしない",
    "model_observations": "接続ごとに観測したモデルの受理と不受理",
    "demand": "工程ごとの需要と枠の見込み。shared_decisionsにある製品は、そのlimitを使い、工程別の候補はこの環境で選ぶ",
    "codex_global_resets": "全体リセットの外部の予測。補助の情報で、必須の観測ではない。"
    "nullは、自動リセットを許可していない（取得しない）か、取得できなかったことを示し、どちらでも判断を保存できる",
    "active_wis": "進行中のWI。空の配列は0件",
}


class Claimed(TypedDict):
    claim: dict[str, Any]
    snapshot: ReviewSnapshot
    demand: usage_materials.DemandView
    catalogs: dict[str, model_catalog.Catalog | None]
    model_observations: list[dict[str, Any]]
    gemini_payg_models: list[str]
    codex_global_resets: Mapping[str, Any] | None
    active_wis: list[dict[str, str | None]] | None
    decision_draft: dict[str, Any]
    candidate_choices: list[dict[str, Any]]
    submission_schema: dict[str, Any]
    field_notes: dict[str, str]
    next_action: str


class Skipped(TypedDict):
    claim: None
    snapshot: None
    concurrency: int | None


@overload
def review(
    action: Literal["snapshot"], source: Path | None, *, work_revision: str | None = None, reset_check: bool = False
) -> DraftedSnapshot: ...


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
) -> DraftedSnapshot | Claimed | Skipped | Projection:
    store = local_store()
    if action == "snapshot":
        current = store.snapshot()
        return {
            **_snapshot(current),
            "decision_draft": decision_draft(current),
            "candidate_choices": candidate_choices(current),
        }
    if action == "claim":
        if reset_check and store.snapshot().last_decision is None:
            return {"claim": None, "snapshot": None, "concurrency": None}
        if work_revision:
            store.record_work(digest(work_revision))
        usage_materials.load_model_catalogs()
        snapshot = usage_materials.synchronize(store)
        catalogs, models = usage_materials.model_inputs(snapshot)
        basis = usage_materials.review_basis(snapshot, (catalogs, models))
        saved = snapshot.current
        statuses = (
            {} if saved and not saved.resources and saved.decision.basis == basis else usage_materials.wallet_rows(snapshot)
        )
        groups = usage_materials.account_groups(statuses)
        claim = store.claim(
            ttl=300,
            basis=basis,
            expected=snapshot.revisions,
            resources=usage_materials.shared_resources(groups, statuses),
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
            demand = usage_materials.demand_view(statuses)
            reused = _acquire(groups, claim)
            if reused is None:
                store.release(claim)
                return {"claim": None, "snapshot": None, "concurrency": None}
            if reused:
                decisions = {engine: item.model_dump(mode="json") for engine, item in reused.items()}
                claim = store.bind_reused(claim, tuple((engine, digest(data)) for engine, data in decisions.items()))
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
            "active_wis": usage_materials.active_wi_rows(),
            "decision_draft": decision_draft(snapshot),
            "candidate_choices": candidate_choices(snapshot),
            "submission_schema": Submission.model_json_schema(),
            "field_notes": _FIELD_NOTES,
            "next_action": "役割文書`allocation-review`の手順2・3で決める。"
            "model_observationsが不受理とした接続は候補にしない。次の見直しは30分以内に指定し、"
            "decision_draftの値を書き換え（候補はcandidate_choicesから選ぶ）、claimと組のJSONにして"
            "atk config allocation commit --decision-file <ファイル>で保存する",
        }
    if action != "commit" or source is None:
        raise ValueError(Check.MISTAKE.explain("配分の保存にはclaimとdecisionを含むJSONファイルが必要です"))
    try:
        submission = Submission.model_validate_json(source.read_bytes())
    except (OSError, ValueError) as error:
        detail = "配分のJSONを読めません。claimとdecisionの内容を確認してください"
        if isinstance(error, pydantic.ValidationError):
            detail += "（" + "、".join(f"{'.'.join(map(str, row['loc']))}: {row['msg']}" for row in error.errors()) + "）"
        if isinstance(error, ValueError):
            detail = Check.MISTAKE.explain(detail)
        raise ValueError(detail) from error
    usage_materials.load_model_catalogs()
    snapshot = usage_materials.synchronize(store)
    basis = usage_materials.review_basis(snapshot)
    if usage_materials.limits_changed(submission.claim.basis, basis):
        store.release(submission.claim)
        raise ValueError(Check.AUTHORITY.explain("アカウント・支払い・上限が変わりました。配分を取り直してください"))
    _validate(snapshot, submission.decision)
    if submission.decision.next_review_at > time.time() + 1800:
        raise ValueError(Check.MISTAKE.explain("次回の見直しは30分以内に指定してください"))
    decision = submission.decision.model_copy(update={"basis": basis})
    claim = submission.claim
    if not store.owns(claim):
        raise ValueError(Check.AUTHORITY.explain("見直しの所有者か期限が変わりました。配分を取り直してください"))
    statuses = usage_materials.wallet_rows(snapshot)
    groups = usage_materials.account_groups(statuses)
    try:
        if claim.resources != usage_materials.shared_resources(groups, statuses):
            raise ValueError(Check.AUTHORITY.explain("共有財布の状態が変わりました。配分を取り直してください"))
        decision = _commit_shared(groups, claim, decision)
    except ValueError:
        _release(groups, claim)
        store.release(claim)
        raise
    if not store.commit(submission.claim, decision):
        raise ValueError(Check.AUTHORITY.explain("見直しの所有者か期限が変わりました。配分を取り直してください"))
    return projection(store.snapshot())
