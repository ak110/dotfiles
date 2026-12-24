from __future__ import annotations

import json
import socket
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pydantic
import pytest

from agent_toolkit._common import usage_allocation as allocation
from agent_toolkit._common import usage_observation, usage_permissions
from agent_toolkit._testing import limit_policies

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
    limit_policies.seed(store, permissions=(_PERMISSION,), observations=(_observation(),))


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
    limit_policies.seed(work, observations=(_observation(used=None, spent=None),))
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

    personal.commit(_DECISION)
    assert work.snapshot().last_decision is None
    work.commit(_DECISION)
    assert work.snapshot().last_decision is not None


def test_simultaneous_starts_begin_one_review(tmp_path: Path) -> None:
    ready = threading.Barrier(2)

    def begin(process: str) -> bool:
        store = allocation.Store(tmp_path, "test-work", clock=_Clock())
        ready.wait()
        return store.begin_review(allocation.Materials(at=_NOW), process, lambda _: True) is not None

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(begin, ("first", "second"))) == [False, True]


def test_decision_stays_after_inputs_and_permissions_change(tmp_path: Path) -> None:
    clock = _Clock()
    store = allocation.Store(tmp_path, "test-work", clock=clock)
    _seed(store)
    store.commit(_DECISION)
    clock.now += 1
    later = _observation(observed_at=clock.now).model_copy(update={"contract": "other-plan"})
    store.record_observation(later, commit_guard=lambda: nullcontext(True))
    revoked = allocation.Permission(account=usage_permissions.Permissions(_ACCOUNT, subscription=False))
    cutover = allocation.Cutover(source_revision="test", generation=1, members=("local",))
    assert store.update_permissions(0, lambda _: (cutover, (revoked,)))
    assert not store.update_permissions(0, lambda _: (cutover, (_PERMISSION,))), "古い版からは書き換えない"
    persisted = allocation.Store(tmp_path, "test-work", clock=clock).snapshot()
    assert persisted.last_decision is not None and persisted.last_decision.decision == _DECISION
    assert persisted.permissions == (revoked,) and persisted.observations == (later,)
    store.commit(allocation.Decision(reason="新しい判断"))
    after = store.snapshot().last_decision
    assert after is not None and after.revision == 2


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


def test_repeated_read_refreshes_the_observation_only_in_the_current_generation(tmp_path: Path) -> None:
    clock = _Clock()
    store = allocation.Store(tmp_path, "test", clock=clock)
    _seed(store)
    clock.now += 1
    fresh = _observation(observed_at=clock.now)
    store.record_observation(fresh, commit_guard=lambda: nullcontext(True))
    assert store.snapshot().observations == (fresh,)
    clock.now += 1
    changed = _observation(observed_at=clock.now).model_copy(update={"reset_count": 1})
    store.record_observation(changed, commit_guard=lambda: nullcontext(False))
    assert store.snapshot().observations == (fresh,)
    store.record_observation(changed, commit_guard=lambda: nullcontext(True))
    assert store.snapshot().observations == (changed,)


def test_state_saved_by_an_older_version_is_read(tmp_path: Path) -> None:
    """以前の版が保存した、撤去した欄は読み捨てる。  pyfltr: allow-comment"""
    store = allocation.Store(tmp_path, "test")
    _seed(store)
    store.commit(_DECISION)
    expected = store.snapshot()
    with usage_observation.allocation_database(tmp_path, write=True) as db:
        assert db is not None
        (raw,) = db.execute("SELECT state FROM allocation_state").fetchone()
        state = json.loads(raw) | {"claim": {"token": "t"}}
        state["snapshot"]["revisions"]["observation"] = 3
        saved = state["snapshot"]["last_decision"]
        saved |= {"checked_until": _NOW, "resources": "r"}
        saved["decision"] |= {"concurrency": 2, "reserve_reason": None, "basis": "b", "reset_review": {"account": "a"}}
        db.execute("UPDATE allocation_state SET state=?", (json.dumps(state),))
    assert store.snapshot() == expected


def test_state_with_a_read_mark_has_only_fields_an_older_version_knows(tmp_path: Path) -> None:
    """2026-12-23までの版は、判断の保存に知らない欄があると委譲の許可を確かめられない。  pyfltr: allow-comment"""
    store = allocation.Store(tmp_path, "test")
    _seed(store)
    store.commit(_DECISION, base=0, read_id="read")
    with usage_observation.allocation_database(tmp_path, write=False) as db:
        assert db is not None
        (raw,) = db.execute("SELECT state FROM allocation_state").fetchone()
    saved = json.loads(raw)["snapshot"]["last_decision"]
    assert set(saved) == {"revisions", "revision", "updated_at", "decision"}
    assert store.review_state().read_id == "read"


_FAR = _NOW + 604_800


def _window(resets_at: float | None = _FAR, *, exhausted: bool = False, pace: float | None = 0.0) -> allocation.WindowMaterial:
    return allocation.WindowMaterial(resets_at=resets_at, exhausted=exhausted, pace=pace)


@pytest.mark.parametrize(
    ("now", "changed"),
    [
        (_window(pace=14.9), False),
        (_window(pace=-15.0), True),
        (_window(_FAR + 3), False),
        (_window(_FAR + 86400), True),
        (_window(exhausted=True, pace=None), True),
        (_window(None, pace=None), True),
        (_window(pace=None), False),
    ],
    ids=[
        "少し進んだ",
        "見込みより遅れた",
        "解除予定の揺れ",
        "枠の切り替わり",
        "使い切り",
        "未使用へ戻った",
        "使用率を観測できない",
    ],
)
def test_window_changes_that_start_a_review(now: allocation.WindowMaterial, changed: bool) -> None:
    before = allocation.Materials(at=_NOW, windows={"weekly": _window()})
    after = allocation.Materials(at=_NOW + 1, windows={"weekly": now})
    assert bool(before.changes(after)) is changed


def test_unobserved_values_are_not_changes_and_keep_the_last_value() -> None:
    before = allocation.Materials(at=_NOW, facts={"models": "a", "contract": None}, windows={"weekly": _window()})
    missing = allocation.Materials(at=_NOW + 1, facts={"models": None, "contract": "team"})
    assert not before.changes(missing)
    kept = missing.over(before)
    assert kept.facts == {"models": "a", "contract": "team"} and kept.windows == before.windows
    assert kept.changes(allocation.Materials(at=_NOW + 2, facts={"models": "b"})) == ("models",)
