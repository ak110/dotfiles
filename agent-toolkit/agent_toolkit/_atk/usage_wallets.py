"""期間配分の見直しで、共有財布の状態を読み、見直しの所有と判断を代表の環境とそろえる処理。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import hashlib
import json
import subprocess

from agent_toolkit._atk import config_resolution, payg_remote
from agent_toolkit._common import payg_budget, payg_wallet
from agent_toolkit._common import usage_allocation as allocation
from agent_toolkit._common.rejection import Check


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def wallet_statuses(snapshot: allocation.Snapshot) -> dict[str, payg_budget.PaygBudgetStatus]:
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


def review_groups(statuses: dict[str, payg_budget.PaygBudgetStatus]) -> tuple[payg_wallet.Topology, ...]:
    try:
        return tuple(
            payg_remote.review_group(status) for _, status in sorted(statuses.items()) if status.requires_shared_authority
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(Check.AUTHORITY.explain("共有財布の構成を確認できない")) from exc


def resources_basis(groups: tuple[payg_wallet.Topology, ...], statuses: dict[str, payg_budget.PaygBudgetStatus]) -> str | None:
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


def allocation_engine(group: payg_wallet.Topology) -> allocation.Engine:
    engine = group.wallet.engine
    return "agy" if engine == "gemini" else engine


def release(groups: tuple[payg_wallet.Topology, ...], claim: allocation.Claim) -> None:
    reused = dict(claim.reused)
    for group in groups:
        if allocation_engine(group) not in reused:
            with contextlib.suppress(ValueError):
                payg_remote.review(group, payg_wallet.Review(action="release", owner=claim.token))


def acquire(
    groups: tuple[payg_wallet.Topology, ...], claim: allocation.Claim
) -> dict[allocation.Engine, payg_wallet.SharedDecision] | None:
    acquired = []
    reused: dict[allocation.Engine, payg_wallet.SharedDecision] = {}
    try:
        for group in groups:
            result = payg_remote.review(group, payg_wallet.Review(action="claim", owner=claim.token))
            if isinstance(result, payg_wallet.SharedDecision):
                reused[allocation_engine(group)] = result
            elif result:
                acquired.append(group)
            else:
                return None
        return reused
    finally:
        if len(acquired) + len(reused) != len(groups):
            release(tuple(acquired), claim)


def commit(
    groups: tuple[payg_wallet.Topology, ...], claim: allocation.Claim, decision: allocation.Decision
) -> allocation.Decision:
    assert claim.basis is not None
    reused = dict(claim.reused)
    for group in groups:
        engine = allocation_engine(group)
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
        if allocation_engine(group) in reused:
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
