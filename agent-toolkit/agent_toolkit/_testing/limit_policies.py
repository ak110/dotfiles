from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping
from typing import Any

import pytest

from agent_toolkit._atk import config_resolution
from agent_toolkit._common import usage_allocation
lazy from agent_toolkit._atk import usage_control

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
    if saved is None:
        decision = usage_allocation.Decision(reason="fixture")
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


def seed(
    store: usage_allocation.Store,
    *,
    permissions: tuple[usage_allocation.Permission, ...] = (),
    observations: tuple[usage_allocation.Observation, ...] = (),
) -> None:
    """公開の経路を通さず、利用許可と観測を保存する。  pyfltr: allow-comment"""
    changed = store.snapshot().model_copy(update={"permissions": permissions, "observations": observations})
    with store._writing() as db:
        usage_allocation._write(db, store._environment, changed)


def commit(*policies: usage_allocation.LimitPolicy) -> None:
    usage_control.local_store().commit(usage_allocation.Decision(reason="fixture", limits=policies))


def submission(claimed: Mapping[str, Any], reason: str = "継続", **decision: object) -> str:
    """`claim`の応答から、提出するJSONを作る。  pyfltr: allow-comment"""
    return json.dumps({"read": claimed["read"], "decision": {"reason": reason, **review_fields(), **decision}})


def submit(
    tmp_path: pathlib.Path, claimed: Mapping[str, Any], reason: str = "継続", **decision: object
) -> usage_control.Committed:
    source = tmp_path / "decision.json"
    source.write_text(submission(claimed, reason, **decision), encoding="utf-8")
    return usage_control.commit(source)


def review_fields(reserve: int | None = None) -> dict[str, object]:
    return {
        "limits": [
            {"engine": "claude", "wait": "always", "reserve_percent": reserve},
            {"engine": "codex", "wait": "five-hour"},
        ],
    }
