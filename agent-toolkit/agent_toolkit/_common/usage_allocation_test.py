from __future__ import annotations

import dataclasses
import json
import socket
import sqlite3
import subprocess
import threading
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pydantic
import pytest

from agent_toolkit._common import usage_allocation as allocation
from agent_toolkit._common import usage_observation, usage_permissions

_NOW = 1000.0
_ACCOUNT = usage_permissions.Account("codex", "test-account")
_PAYMENT = usage_permissions.Payment
_PERMISSION = allocation.Permission(
    account=usage_permissions.Permissions(
        _ACCOUNT, subscription=True, credits=False, payg=usage_permissions.PaygPermission("wallet", 0)
    ),
    connection_refs=("subscription-local",),
)
_DECISION = allocation.Decision(
    reason="隔離試験の判断",
    next_review_at=_NOW + 100,
    candidates=(allocation.Candidate(stage="execute", engine="codex", model="test-model", payment=_PAYMENT.SUBSCRIPTION),),
)


class _Clock:
    now = _NOW

    def __call__(self) -> float:
        return self.now


def _observation(*, observed_at: float = _NOW, used: float | None = 0, spent: float | None = 0) -> allocation.Observation:
    return allocation.Observation(
        engine="codex",
        account="test-account",
        observed_at=observed_at,
        contract="test-plan",
        seat="test-seat",
        windows=(usage_observation.QuotaWindow("codex", "test-account", "short", used, None, observed_at),),
        reset_count=0 if spent is not None else None,
        spent_usd=spent,
        pending_usd=None,
    )


def _seed(store: allocation.Store) -> None:
    assert store.record_inputs(allocation.Revisions(), permissions=(_PERMISSION,), observations=(_observation(),))


def test_snapshot_does_not_initialize_write_or_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "absent"
    store = allocation.Store(root, "test-personal")
    launch = Mock(side_effect=AssertionError("読取が外部呼出しに到達した"))
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(socket, "create_connection", launch)
    assert store.snapshot() == allocation.Snapshot()
    assert not root.exists()

    _seed(store)
    before = {path.name: path.read_bytes() for path in root.iterdir()}
    monkeypatch.setattr(usage_observation, "_writer", launch)
    assert store.snapshot() == store.snapshot()
    assert {path.name: path.read_bytes() for path in root.iterdir()} == before
    launch.assert_not_called()


def test_retains_zero_unknown_and_environment_scope_in_one_db(tmp_path: Path) -> None:
    clock = _Clock()
    personal = allocation.Store(tmp_path, "test-personal", clock=clock)
    work = allocation.Store(tmp_path, "test-work", clock=clock)
    _seed(personal)
    assert work.snapshot() == allocation.Snapshot()
    assert work.record_inputs(allocation.Revisions(), permissions=(), observations=(_observation(used=None, spent=None),))
    mine = personal.snapshot()
    theirs = work.snapshot()
    assert theirs.permissions == ()
    assert mine.permissions == (_PERMISSION,)
    assert not mine.permissions[0].codex_auto_reset
    assert mine.observations[0].reset_count == 0
    assert theirs.observations[0].reset_count is None
    assert mine.observations[0].spent_usd == 0
    assert theirs.observations[0].spent_usd is None
    assert mine.observations[0].windows == _observation().windows
    assert theirs.observations[0].windows == _observation(used=None).windows
    assert mine.permissions[0].account.payg == usage_permissions.PaygPermission("wallet", 0)

    owner = personal.claim(ttl=10)
    other = work.claim(ttl=10)
    assert owner is not None and other is not None
    clock.now = _NOW + 1
    assert not work.commit(owner, _DECISION)
    assert personal.commit(owner, _DECISION)
    assert work.snapshot().current is None
    assert work.commit(other, _DECISION)


def test_simultaneous_claims_share_one_owner_until_expiry(tmp_path: Path) -> None:
    clock = _Clock()
    scope = "test-work"
    _seed(allocation.Store(tmp_path, scope, clock=clock))
    ready = threading.Barrier(2)

    def claim() -> allocation.Claim | None:
        store = allocation.Store(tmp_path, scope, clock=clock)
        ready.wait()
        return store.claim(ttl=10)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(claim), pool.submit(claim)
        claims = [value for future in (first, second) if (value := future.result()) is not None]
    assert len(claims) == 1
    old = claims[0]
    store = allocation.Store(tmp_path, scope, clock=clock)
    clock.now = old.expires_at - 0.001
    assert store.claim(ttl=10) is None
    clock.now = old.expires_at
    successor = store.claim(ttl=10)
    assert successor is not None and successor != old
    assert not store.commit(old, _DECISION)
    assert store.commit(successor, _DECISION)
    clock.now = old.expires_at + 1
    assert not store.commit(successor, _DECISION)
    assert store.snapshot().current is not None


@pytest.mark.parametrize("changed", ["permission", "observation"], ids=["permission-revoked", "later-observation"])
def test_old_claim_and_input_writer_do_not_cross_either_revision(tmp_path: Path, changed: str) -> None:
    clock = _Clock()
    store = allocation.Store(tmp_path, "test-work", clock=clock)
    _seed(store)
    original = store.snapshot()
    old = store.claim(ttl=20)
    assert old is not None
    revoked = allocation.Permission(account=usage_permissions.Permissions(_ACCOUNT, subscription=False))
    permissions = (revoked,) if changed == "permission" else original.permissions
    later = _observation(observed_at=_NOW + 1).model_copy(update={"contract": "other-plan"})
    observations = (later,) if changed == "observation" else original.observations
    assert store.record_inputs(original.revisions, permissions=permissions, observations=observations)
    current = store.snapshot()
    expected = (
        allocation.Revisions(permission=1, observation=2)
        if changed == "observation"
        else allocation.Revisions(permission=2, observation=1)
    )
    assert current.revisions == expected
    clock.now = _NOW + 1
    assert not store.commit(old, _DECISION)
    assert not store.record_inputs(original.revisions, permissions=original.permissions, observations=original.observations)
    assert store.snapshot() == current
    clock.now = _NOW + 2
    successor = store.claim(ttl=30)
    assert successor is not None and successor.revisions == current.revisions
    clock.now = _NOW + 3
    assert store.commit(successor, _DECISION)


def test_commit_cannot_use_the_time_before_the_write_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    store = allocation.Store(tmp_path, "test-work", clock=clock)
    claim = store.claim(ttl=10)
    assert claim is not None
    clock.now = claim.expires_at - 1
    original = usage_observation.allocation_database

    @contextmanager
    def database_after_wait(root: Path, *, write: bool) -> Generator[sqlite3.Connection | None]:
        with original(root, write=write) as db:
            if write:
                clock.now = claim.expires_at
            yield db

    monkeypatch.setattr(usage_observation, "allocation_database", database_after_wait)
    assert not store.commit(claim, _DECISION)
    assert store.snapshot().last_decision is None


def test_current_decision_reuse_and_stale_decision_history(tmp_path: Path) -> None:
    clock = _Clock()
    store = allocation.Store(tmp_path, "test-work", clock=clock)
    _seed(store)
    claim = store.claim(ttl=10)
    assert claim is not None
    initial = store.snapshot()
    assert store.record_inputs(initial.revisions, permissions=initial.permissions, observations=initial.observations)
    clock.now = _NOW + 1
    assert store.commit(claim, _DECISION)
    persisted = allocation.Store(tmp_path, "test-work", clock=clock).snapshot()
    assert persisted.current is not None
    assert persisted.current.revision == 1
    assert persisted.current.decision == _DECISION
    due = _DECISION.next_review_at
    clock.now = due - 0.001
    assert store.claim(ttl=10) is None
    clock.now = due
    assert store.claim(ttl=10) is not None

    later = _observation(observed_at=due).model_copy(update={"contract": "other-plan"})
    assert store.record_inputs(initial.revisions, permissions=initial.permissions, observations=(later,))
    assert store.snapshot().current is None
    assert store.snapshot().last_decision == persisted.current
    updated = store.claim(ttl=10)
    assert updated is not None
    clock.now = due + 1
    assert store.commit(updated, allocation.Decision(reason="新しい判断", next_review_at=due + 100))
    after = store.snapshot().current
    assert after is not None
    assert after.revision == 2


def test_invalid_decision_leaves_claim_and_db_unchanged(tmp_path: Path) -> None:
    clock = _Clock()
    store = allocation.Store(tmp_path, "test-work", clock=clock)
    claim = store.claim(ttl=10)
    assert claim is not None
    bad = allocation.Decision.model_construct(reason="", next_review_at="not-a-date", candidates=())
    with pytest.raises(pydantic.ValidationError):
        clock.now = _NOW + 1
        store.commit(claim, bad)
    assert store.snapshot() == allocation.Snapshot()
    assert store.commit(claim, _DECISION)


@pytest.mark.parametrize("budget", [float("nan"), float("inf"), -1])
def test_invalid_budget_is_never_serialized_as_unlimited(budget: float) -> None:
    with pytest.raises(pydantic.ValidationError, match="週予算"):
        allocation.Permission(
            account=usage_permissions.Permissions(_ACCOUNT, payg=usage_permissions.PaygPermission("wallet", budget))
        )


def test_mismatched_observation_windows_rejected() -> None:
    window = usage_observation.QuotaWindow("codex", "different", "short", 0, None, _NOW)
    with pytest.raises(pydantic.ValidationError, match="アカウント"):
        allocation.Observation(engine="codex", account="test-account", observed_at=_NOW, windows=(window,))


def test_new_tables_share_the_observation_database_without_replacing_the_old_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path)
    existing = usage_observation.QuotaWindow("codex", "test-account", "short", 0, None, _NOW)
    usage_observation.observe([existing])
    original = usage_observation.latest_windows("codex", "test-account")
    store = allocation.Store(tmp_path, "test-work")
    assert original and store.snapshot() == allocation.Snapshot()
    _seed(store)
    assert usage_observation.latest_windows("codex", "test-account") == original
    assert [path.name for path in tmp_path.glob("*.sqlite3")] == ["usage-observations.sqlite3"]


def test_usage_changes_keep_the_claim_and_limit_changes_displace_it(tmp_path: Path) -> None:
    """見直しの間に使用率と支出が進んでも保存でき、上限への到達では保存できない。  pyfltr: allow-comment"""
    clock = _Clock()
    store = allocation.Store(tmp_path, "test", clock=clock)
    _seed(store)
    for direct in (True, False):
        owner = store.claim(ttl=20)
        assert owner
        clock.now += 1
        used = _observation(observed_at=clock.now, used=clock.now - _NOW, spent=clock.now)
        if direct:
            store.record_observation(used, commit_guard=lambda: nullcontext(True))
        else:
            assert store.record_inputs(store.snapshot().revisions, permissions=(_PERMISSION,), observations=(used,))
        assert store.snapshot().revisions != owner.revisions
        assert store.commit(owner, _DECISION)
        assert store.snapshot().current
        clock.now += 1
        store.record_observation(_observation(observed_at=clock.now, used=50), commit_guard=lambda: nullcontext(True))
    owner = store.claim(ttl=20)
    assert owner
    clock.now += 1
    window = usage_observation.QuotaWindow("codex", "test-account", "short", 50, None, clock.now, rejected=True)
    reached = _observation(observed_at=clock.now).model_copy(update={"windows": (window,)})
    store.record_observation(reached, commit_guard=lambda: nullcontext(True))
    assert not store.commit(owner, _DECISION)


def test_repeated_read_refreshes_time_without_displacing_claim(tmp_path: Path) -> None:
    clock = _Clock()
    store = allocation.Store(tmp_path, "test", clock=clock)
    _seed(store)
    owner = store.claim(ttl=20)
    assert owner
    clock.now += 1
    fresh = _observation(observed_at=clock.now)
    store.record_observation(fresh, commit_guard=lambda: nullcontext(True))
    assert store.snapshot().observations == (fresh,)
    assert store.claim(ttl=20) is None
    assert store.commit(owner, _DECISION)
    clock.now += 1
    changed = _observation(observed_at=clock.now).model_copy(update={"reset_count": 1})
    store.record_observation(changed, commit_guard=lambda: nullcontext(False))
    assert store.snapshot().observations == (fresh,)
    assert not store.due()
    store.record_observation(changed, commit_guard=lambda: nullcontext(True))
    assert store.due()
    assert store.snapshot().revisions.observation == owner.revisions.observation + 1


def test_retired_reset_plan_is_dropped_when_reading_a_saved_state() -> None:
    """旧版が保存した使う計画（reset_review）は読み込み時に捨てる。  pyfltr: allow-comment

    捨てた後は判断が無い時の動作（上限で使う）になる。
    """
    hold = allocation.ResetHold(account="a", window_end=_NOW + 3600)
    saved = allocation.SavedDecision(
        revisions=allocation.Revisions(),
        revision=1,
        updated_at=_NOW,
        decision=allocation.Decision(reason="旧版", next_review_at=_NOW + 60, reset_hold=hold),
    )
    state = json.loads(allocation._State(snapshot=allocation.Snapshot(last_decision=saved)).model_dump_json())
    legacy = {"account": "a", "right": "r", "targets": ["codex:secondary"], "expires_at": _NOW + 600}
    state["snapshot"]["last_decision"]["decision"]["reset_review"] = legacy
    with pytest.raises(pydantic.ValidationError):
        allocation._State.model_validate_json(json.dumps(state))
    restored = allocation._State.model_validate_json(allocation._without_retired_reset_plan(json.dumps(state)))
    assert restored.snapshot.last_decision == saved


def _window(at: float, **changes: Any) -> allocation.Observation:
    window = usage_observation.QuotaWindow("codex", "test-account", "weekly", 10, 605_000.0, at)
    return _observation(observed_at=at).model_copy(update={"windows": (dataclasses.replace(window, **changes),)})


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize(
    ("changes", "kept"),
    [
        ({"used_percent": 60}, True),
        ({"used_percent": 60, "resets_at": 605_003.0}, True),
        ({"rejected": True}, False),
        ({"resets_at": 1_209_800.0}, False),
    ],
    ids=["usage", "reset-jitter", "rejected", "next-window"],
)
def test_only_changed_limits_displace_the_claim_and_the_decision(
    tmp_path: Path, changes: dict[str, Any], kept: bool, bulk: bool
) -> None:
    clock = _Clock()
    store = allocation.Store(tmp_path, "test", clock=clock)

    def record(observation: allocation.Observation) -> None:
        if bulk:
            before = store.snapshot()
            assert store.record_inputs(before.revisions, permissions=before.permissions, observations=(observation,))
        else:
            store.record_observation(observation, commit_guard=lambda: nullcontext(True))

    _seed(store)
    clock.now += 1
    record(_window(clock.now))
    claim = store.claim(ttl=20)
    assert claim
    clock.now += 1
    record(_window(clock.now, **changes))
    assert store.snapshot().observations == (_window(clock.now, **changes),), "最新の値は保存する"
    assert store.commit(claim, _DECISION) is kept
    if kept:
        clock.now += 1
        record(_window(clock.now, used_percent=80))
        assert store.snapshot().current is not None


@pytest.mark.parametrize("phase", range(0, 600, 100))
def test_unused_window_moving_forward_keeps_the_claim_and_the_decision(tmp_path: Path, phase: int) -> None:
    """未使用の窓の解除予定は観測のたびに先へ動くが、使い始めるまでは窓の切り替わりに数えない。  pyfltr: allow-comment"""
    clock = _Clock()
    store = allocation.Store(tmp_path, "test", clock=clock)
    _seed(store)

    def observe(used: float, resets_at: float) -> None:
        clock.now += 1
        store.record_observation(
            _window(clock.now, used_percent=used, resets_at=resets_at), commit_guard=lambda: nullcontext(True)
        )

    first = 600_000.0 + phase
    observe(0, first)
    claim = store.claim(ttl=20)
    assert claim
    observe(0, first + 309)
    assert store.commit(claim, _DECISION)
    observe(0, first + 618)
    assert store.snapshot().current is not None
    observe(1, first + 620)
    assert store.snapshot().current is None
    claim = store.claim(ttl=20)
    assert claim
    observe(0, first + 900)
    assert not store.commit(claim, _DECISION), "使用中から未使用への切り替わりは窓の交代である"


def test_changed_work_displaces_the_claim(tmp_path: Path) -> None:
    store = allocation.Store(tmp_path, "test", clock=_Clock())
    claim = store.claim(ttl=20)
    assert claim
    store.record_work("new-work")
    assert not store.commit(claim, _DECISION)
