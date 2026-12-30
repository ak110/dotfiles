from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict

import pydantic

from agent_toolkit._atk import (
    codex_global_resets,
    config_resolution,
    config_settings,
    config_stage_models,
    managed_temp,
    usage_materials,
)
from agent_toolkit._atk.usage_store import digest, local_store
from agent_toolkit._common import (
    agents_generation_index,
    delegated_session,
    effort,
    model_catalog,
    payg_budget,
    usage_forecast,
    usage_pacing,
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
    running: bool
    failure: dict[str, Any] | None


class PaceView(usage_pacing.Pace):
    engine: str
    account: NotRequired[str]
    account_key: NotRequired[str]
    family: NotRequired[str]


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
    store = local_store()
    snapshot = snapshot or store.snapshot()
    saved = snapshot.last_decision
    review = store.review_state().observed(agents_generation_index.generation_process_alive)
    return {
        "schema_version": snapshot.cutover.schema_version if snapshot.cutover else None,
        "permission_revision": snapshot.revisions.permission,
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
        "automatic_review": {
            "running": review.process is not None,
            "failure": review.failure.model_dump(mode="json") if review.failure is not None else None,
        },
        "plan_revision": saved.revision if saved else None,
        "current": saved is not None and not review.due(saved, usage_materials.review_materials(snapshot)),
        "reason": saved.decision.reason if saved else None,
        "observed_at": max((row.observed_at for row in snapshot.observations), default=None),
        "updated_at": saved.updated_at if saved else None,
        "next_check_at": (
            saved.decision.next_review_at if saved and saved.decision.next_review_at < allocation.NO_REVIEW_TIME else None
        ),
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


def _pacing(*, redact: bool) -> list[PaceView]:
    return [
        {
            "engine": engine,
            **({"account_key": digest({"product": engine, "identity": account})} if redact else {"account": account}),
            **({"family": family} if family is not None else {}),
            **values,
        }
        for (engine, account, family), values in usage_pacing.by_quota(time.time()).items()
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
    saved = local_store().snapshot().last_decision
    hold = saved.decision.reset_hold if saved is not None else None
    if hold is None or hold.account != account or window_end is None:
        return False
    return usage_forecast.same_window(hold.window_end, window_end)


def review_due() -> bool:
    store = local_store()
    snapshot = usage_materials.synchronize(store)
    review = store.review_state()
    due = review.due(snapshot.last_decision, usage_materials.review_materials(snapshot))
    if not due and review.probe_failure:
        store.clear_probe(review.probe_failure)
    return due


class ReadMark(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(strict=True)
    id: str | None = None
    revision: pydantic.NonNegativeInt
    materials: allocation.Materials | None = None


class Submission(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(strict=True, hide_input_in_errors=True)
    read: ReadMark
    decision: dict[str, Any]


class SavedClaim(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(strict=True, hide_input_in_errors=True, extra="forbid")
    read: ReadMark
    materials: str = pydantic.Field(pattern=r"^materials-[a-zA-Z0-9_-]+[.]json$")
    draft_digest: str


_SUBMISSION = pydantic.TypeAdapter(Submission | SavedClaim)


def _accept_decision(snapshot: allocation.Snapshot, submitted: dict[str, Any]) -> tuple[allocation.Decision, list[str]]:
    reason = submitted.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(Check.MISTAKE.explain("decision.reasonに判断の理由を書いてください"))
    dropped: list[str] = []

    def keep[T](name: str, build: Callable[[], T]) -> T | None:
        try:
            return build()
        except ValueError as error:
            dropped.append(f"{name}: {_brief(error)}")
            return None

    accounts = {row.account.account.product: row.account.account.identity for row in _current_permissions(snapshot)}

    def candidate(raw: dict[str, Any]) -> allocation.Candidate:
        row = _parsed(allocation.Candidate, raw | {"account": accounts.get(str(raw.get("engine")))})
        _validate_candidate(snapshot, row)
        return row

    def when(raw: object) -> float:
        value = usage_forecast.finite_number(raw)
        if value is None or value <= time.time():
            raise ValueError("過ぎた時刻か、時刻でない値である")
        return value

    candidates = [
        row
        for index, raw in enumerate(_rows(submitted.get("candidates")))
        if (row := keep(f"candidates[{index}] {_label(raw)}", lambda raw=raw: candidate(raw))) is not None
    ]
    limits = {policy.engine: policy for policy in _base_limits(snapshot)}
    for index, raw in enumerate(_rows(submitted.get("limits"))):
        policy = keep(f"limits[{index}]", lambda raw=raw: _parsed(allocation.LimitPolicy, raw))
        if policy is not None:
            limits[policy.engine] = policy
    raw_hold, raw_time = submitted.get("reset_hold"), submitted.get("next_review_at")
    review_at = keep("next_review_at", lambda: when(raw_time)) if raw_time is not None else None
    decision = allocation.Decision(
        reason=reason,
        next_review_at=review_at if review_at is not None else allocation.NO_REVIEW_TIME,
        candidates=tuple(candidates),
        reset_hold=keep("reset_hold", lambda: _hold(snapshot, raw_hold)) if raw_hold else None,
        limits=tuple(limits.values()),
    )
    return decision, dropped


def _rows(value: object) -> list[dict[str, Any]]:
    return [row if isinstance(row, dict) else {} for row in value] if isinstance(value, list) else []


def _label(raw: Mapping[str, Any]) -> str:
    return " ".join(str(raw.get(name)) for name in ("stage", "engine", "model", "payment"))


def _parsed[T: pydantic.BaseModel](model: type[T], raw: Mapping[str, Any]) -> T:
    return model.model_validate_json(json.dumps(raw))


def _brief(error: ValueError) -> str:
    if isinstance(error, pydantic.ValidationError):
        return "、".join(f"{'.'.join(map(str, row['loc']))}: {row['msg']}" for row in error.errors(include_input=False))
    return str(error)


def _current_permissions(snapshot: allocation.Snapshot) -> list[allocation.Permission]:
    return [
        row
        for row in snapshot.permissions
        if row.account.account.product == "agy"
        or config_resolution.current_account(row.account.account.product)
        == f"{row.account.account.product}:{row.account.account.identity}"
    ]


def _base_limits(snapshot: allocation.Snapshot) -> tuple[allocation.LimitPolicy, ...]:
    saved = snapshot.last_decision
    known = {policy.engine: policy for policy in saved.decision.limits} if saved is not None else {}
    return tuple(known.get(engine, policy) for engine, policy in config_resolution.INITIAL_LIMIT_POLICIES.items())


def _auto_reset_account(snapshot: allocation.Snapshot) -> str | None:
    return next((row.account.account.identity for row in _current_permissions(snapshot) if row.codex_auto_reset), None)


def _hold(snapshot: allocation.Snapshot, chosen: object) -> allocation.ResetHold:
    if chosen is not True and not isinstance(chosen, dict):
        raise ValueError("trueかfalseで選ぶ")
    account = _auto_reset_account(snapshot)
    if account is None:
        raise ValueError("温存は、リセット権の自動使用を許可したCodexのアカウントだけで選べる")
    end = usage_materials.codex_weekly_end(account)
    if end is not None:
        return allocation.ResetHold(account=account, window_end=end)
    saved = snapshot.last_decision.decision.reset_hold if snapshot.last_decision is not None else None
    if saved is None or saved.account != account:
        raise ValueError(
            "今の週の枠の終わりを観測できず、温存は保存されていない。"
            "`atk config usage --refresh`の後に、同じファイルをもう一度保存する"
        )
    return saved


def _validate_candidate(snapshot: allocation.Snapshot, candidate: allocation.Candidate) -> None:
    defaults = config_settings.MODEL_DEFAULTS[f"{candidate.stage}_model"]
    allowed = {config_resolution.model_family(*config_stage_models.parse_stage_model(raw)[:2]) for raw in defaults.split(",")}
    if config_resolution.model_family(candidate.engine, candidate.model) not in allowed:
        raise ValueError(
            Check.MISTAKE.explain(
                f"{candidate.stage}では{candidate.engine}:{candidate.model}は対象外です。既定の系列から選ぶ: {defaults}"
            )
        )
    account = permissions.Account(candidate.engine, candidate.account)
    row = next((p for p in snapshot.permissions if p.account.account == account), None)
    if row is None or candidate.fast and candidate.engine != "codex":
        raise ValueError(Check.MISTAKE.explain("配分の対象アカウントまたは速度が不正です"))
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
            raise ValueError(Check.MISTAKE.explain("この接続のモデル一覧にありません"))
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
    accounts = {row.account.account.product: row.account.account.identity for row in _current_permissions(snapshot)}
    found = []
    for key, defaults in config_settings.MODEL_DEFAULTS.items():
        for raw in defaults.split(","):
            engine, model, level = config_stage_models.parse_stage_model(raw)
            if engine not in accounts:
                continue
            family = config_resolution.model_family(engine, model)
            # クレジットとサブスクの枠の順は固定なので、1つの選択肢として渡す。 pyfltr: allow-comment(判断の理由)
            for payment in (permissions.Payment.SUBSCRIPTION, permissions.Payment.PAYG):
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
                        found.append(candidate.model_dump(mode="json", exclude_none=True, exclude={"account"}))
    return found


def decision_draft(snapshot: allocation.Snapshot) -> dict[str, Any]:
    saved = snapshot.last_decision.decision if snapshot.last_decision is not None else None
    draft: dict[str, Any] = {
        "reason": "",
        "candidates": [
            row.model_dump(mode="json", exclude_none=True, exclude={"account"})
            for row in (
                candidate.model_copy(
                    update={"model": config_resolution.replacement_model(candidate.stage, candidate.engine, candidate.model)}
                )
                for candidate in (saved.candidates if saved is not None else ())
            )
            if _accepted(lambda row=row: _validate_candidate(snapshot, row))
        ],
        "limits": [policy.model_dump(mode="json") for policy in _base_limits(snapshot)],
    }
    account = _auto_reset_account(snapshot)
    if account is not None:
        hold, end = saved.reset_hold if saved is not None else None, usage_materials.codex_weekly_end(account)
        draft["reset_hold"] = (
            hold is not None and hold.account == account and (end is None or usage_forecast.same_window(hold.window_end, end))
        )
    return draft


def save_claim(*, work_revision: str | None, reset_check: bool) -> dict[str, str]:
    session = delegated_session.current_conversation_session_id(os.environ)
    if not session:
        raise ValueError("材料の保存には会話の識別子が必要")
    directory = managed_temp.resolve_session_temp(session)
    response = claim(work_revision=work_revision, reset_check=reset_check)
    response["next_action"] = (
        "両ファイルを保ち、decision_draftの変更分だけを指定する。"
        """atk config allocation commit --decision-file <submission> --decision-json '{"reason":"判断の理由"}'"""
    )
    with (
        tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False, suffix=".json") as submission,
        tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, delete=False, prefix="materials-", suffix=".json"
        ) as materials,
    ):
        draft = response["decision_draft"]
        reference = SavedClaim(
            read=ReadMark.model_validate(response["read"]), materials=Path(materials.name).name, draft_digest=digest(draft)
        )
        submission.write(reference.model_dump_json())
        for part in json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).iterencode(_review_input(response)):
            materials.write(part)
            if part == "}":
                materials.write("\n")
        return {"materials": materials.name, "submission": submission.name}


def _review_input(response: Claimed) -> dict[str, Any]:
    snapshot = response["snapshot"]
    data = {key: value for key, value in response.items() if key not in {"read", "snapshot"}}
    data["snapshot"] = {
        "permissions": snapshot["permissions"],
        "observations": snapshot["observations"],
        "pacing": snapshot["pacing"],
    }
    previous = snapshot["last_decision"]
    data["previous_reason"] = previous["decision"]["reason"] if previous else None
    if previous:
        prior = previous["decision"]
        data["previous_reset_hold"] = prior.get("reset_hold")
        data["previous_next_review_at"] = prior["next_review_at"]
        data["previous_candidates_not_in_draft"] = {
            index: row
            for index, row in enumerate(prior["candidates"])
            if {k: v for k, v in row.items() if k != "account" and v is not None}
            not in response["decision_draft"]["candidates"]
        }
    return data


def _decision_schema() -> dict[str, Any]:
    schema = allocation.Decision.model_json_schema()
    schema["$defs"].pop("ResetHold")
    schema["properties"]["reset_hold"] = {
        "type": "boolean",
        "default": False,
        "description": (
            "Codexのリセット権を今の週の枠の間だけ温存するならtrue、自動使用を許可したアカウントで"
            "週次の上限に届いた時に使うならfalse。--decision-jsonで省くと原稿の値を保ち、原稿にもなければfalse。"
            "判断の前提は役割文書allocation-reviewの手順3にある。"
        ),
    }
    return schema


_FIELD_NOTES = {
    "snapshot": "許可と利用枠の観測。observationsのreset_countが、Codexのリセット権の在庫（nullは未観測）",
    "catalogs": "接続ごとのモデル一覧。nullの接続は取得できなかったので候補にしない",
    "model_observations": "接続ごとに観測したモデルの受理と不受理",
    "pacing": "週の枠ごとの残量（W）と使い残しの見込み。agyはモデルの系統ごとに1件で、familyがgeminiならGemini系、"
    "3pならClaude・GPT系の枠を示す",
    "demand": "従量課金の週予算の残り（wallets）と、利用枠の使用率・上限到達・リセット時刻（windows）",
    "codex_global_resets": "全体リセットの外部の予測。補助の情報で、必須の観測ではない。"
    "nullは、自動リセットを許可していない（取得しない）か、取得できなかったことを示し、どちらでも判断を保存できる",
    "active_wis": "進行中のWI。空の配列は0件",
    "user_instructions": "ユーザーの指示による先行適用（AWIを閉じると外れる）。untilは指示を外す条件で、満ちていれば従わない",
}


class Claimed(TypedDict):
    read: dict[str, Any]
    snapshot: ReviewSnapshot
    demand: usage_materials.DemandView
    catalogs: dict[str, model_catalog.Catalog | None]
    model_observations: list[dict[str, Any]]
    gemini_payg_models: list[str]
    codex_global_resets: Mapping[str, Any] | None
    active_wis: list[dict[str, str | None]] | None
    user_instructions: list[dict[str, str]]
    decision_draft: dict[str, Any]
    candidate_choices: list[dict[str, Any]]
    decision_schema: dict[str, Any]
    field_notes: dict[str, str]
    next_action: str


class Committed(TypedDict):
    plan_revision: int
    updated_at: float
    next_check_at: float | None
    dropped: list[str]


def read_snapshot() -> DraftedSnapshot:
    current = local_store().snapshot()
    return {
        **_snapshot(current),
        "decision_draft": decision_draft(current),
        "candidate_choices": candidate_choices(current),
    }


def claim(*, work_revision: str | None = None, reset_check: bool = False) -> Claimed:
    store = local_store()
    if work_revision:
        store.record_work(digest(work_revision))
    usage_materials.load_model_catalogs()
    snapshot = usage_materials.synchronize(store)
    catalogs, models = usage_materials.model_inputs(snapshot)
    materials = None if reset_check else usage_materials.review_materials(snapshot, (catalogs, models))
    statuses = usage_materials.wallet_rows(snapshot)
    saved = snapshot.last_decision
    return {
        "read": ReadMark(
            id=uuid.uuid4().hex, revision=saved.revision if saved is not None else 0, materials=materials
        ).model_dump(mode="json"),
        "snapshot": _snapshot(snapshot),
        "demand": usage_materials.demand_view(statuses),
        "catalogs": catalogs,
        "model_observations": [row.model_dump(mode="json", exclude_none=True) for row in models],
        "gemini_payg_models": sorted(payg_budget.gemini_models()[0]) if "gemini" in statuses else [],
        "codex_global_resets": (
            codex_global_resets.read() if any(row.codex_auto_reset for row in snapshot.permissions) else None
        ),
        "active_wis": usage_materials.active_wi_rows(),
        "user_instructions": usage_materials.user_instructions(),
        "decision_draft": decision_draft(snapshot),
        "candidate_choices": candidate_choices(snapshot),
        "decision_schema": _decision_schema(),
        "field_notes": _FIELD_NOTES,
        "next_action": "decision_draftの値を書き換え（候補はcandidate_choicesから選ぶ）、readと組のJSONにして"
        "atk config allocation commit --decision-file <ファイル>で保存する",
    }


class DecisionChanges(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    reason: str = ""
    reset_hold: bool = False
    next_review_at: pydantic.FiniteFloat | None = None
    candidates: list[Any] = pydantic.Field(default_factory=list)
    limits: list[Any] = pydantic.Field(default_factory=list)


def commit(source: Path, *, changes: str | None = None) -> Committed:
    try:
        submission = _SUBMISSION.validate_json(source.read_text(encoding="utf-8-sig"))
        if isinstance(submission, SavedClaim):
            data = json.loads(source.with_name(submission.materials).read_bytes())
            draft = data.get("decision_draft") if isinstance(data, dict) else None
            if not isinstance(draft, dict) or digest(draft) != submission.draft_digest:
                raise ValueError(Check.MISTAKE.explain("材料の原稿が取得時と異なります"))
        else:
            draft = submission.decision
        if changes is not None:
            draft.update(DecisionChanges.model_validate_json(changes).model_dump(exclude_unset=True))
    except pydantic.ValidationError as error:
        raise ValueError(Check.MISTAKE.explain(f"配分のJSONを読めません（{_brief(error)}）")) from error
    store = local_store()
    usage_materials.load_model_catalogs()
    snapshot = usage_materials.synchronize(store)
    decision, dropped = _accept_decision(snapshot, draft)
    read = submission.read
    account = config_resolution.current_account("codex")
    identity = account.removeprefix("codex:") if account else None
    end = usage_materials.codex_weekly_end(identity) if identity and config_resolution.codex_auto_reset_enabled() else None
    saved = store.commit(
        decision,
        base=read.revision,
        read_id=read.id,
        materials=read.materials,
        reset_window=(identity, end) if identity and end is not None else None,
    )
    if saved.decision.reset_hold != decision.reset_hold:
        kept = "する" if saved.decision.reset_hold is not None else "しない"
        dropped.append(f"reset_hold: 材料を読んだ後に別の判断が保存されたため、その判断の「温存{kept}」を残した")
    next_review = saved.decision.next_review_at
    return {
        "plan_revision": saved.revision,
        "updated_at": saved.updated_at,
        "next_check_at": next_review if next_review < allocation.NO_REVIEW_TIME else None,
        "dropped": dropped,
    }
