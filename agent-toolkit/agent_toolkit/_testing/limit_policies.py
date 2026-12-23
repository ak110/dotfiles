from __future__ import annotations

import pytest

from agent_toolkit._atk import config_resolution
from agent_toolkit._common import usage_allocation

_UNSET = object()


def use(
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    *,
    wait: str | None = None,
    continue_with: str | None = None,
    reserve_percent: int | None | object = _UNSET,
) -> None:
    current = config_resolution._allocation_snapshot() or usage_allocation.Snapshot()
    saved = current.last_decision
    if saved is None or saved.revisions.permission != current.revisions.permission:
        decision = usage_allocation.Decision(reason="fixture", next_review_at=1.0)
        saved = usage_allocation.SavedDecision(revisions=current.revisions, revision=1, updated_at=0.0, decision=decision)
    limits: dict[str, usage_allocation.LimitPolicy] = {policy.engine: policy for policy in saved.decision.limits}
    base = limits.get(engine, config_resolution.INITIAL_LIMIT_POLICIES[engine])
    updates: dict[str, object] = {}
    if wait is not None:
        updates["wait"] = wait
        updates["continue_with"] = continue_with
    if reserve_percent is not _UNSET:
        updates["reserve_percent"] = reserve_percent
    limits[engine] = usage_allocation.LimitPolicy.model_validate(base.model_dump() | updates)
    decision = saved.decision.model_copy(update={"limits": tuple(limits.values())})
    snapshot = current.model_copy(update={"last_decision": saved.model_copy(update={"decision": decision})})
    monkeypatch.setattr(config_resolution, "_allocation_snapshot", lambda: snapshot)


def commit(*policies: usage_allocation.LimitPolicy) -> None:
    from agent_toolkit._atk import usage_control

    store = usage_control.local_store()
    claim = store.claim(ttl=60)
    assert claim is not None
    decision = usage_allocation.Decision(reason="fixture", next_review_at=4_000_000_000.0, limits=policies)
    assert store.commit(claim, decision)


def review_fields(reserve: int | None = None) -> dict[str, object]:
    return {
        "concurrency": 2,
        "limits": [
            {"engine": "claude", "wait": "always", "reserve_percent": reserve},
            {"engine": "codex", "wait": "five-hour"},
        ],
    }
