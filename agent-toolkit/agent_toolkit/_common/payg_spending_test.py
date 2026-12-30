from __future__ import annotations

import dataclasses
import datetime
import itertools
import json
import pathlib
import sqlite3
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import cast

import pytest

from agent_toolkit._common import (
    agents_db,
    model_pricing,
    payg_budget,
    payg_ledgers,
    payg_spending,
    process_identity,
    session_registry,
    state_paths,
    usage_observation,
)
from agent_toolkit._testing import legacy_registry, session_tree

_SUNDAY = datetime.datetime(2026, 12, 6, tzinfo=payg_budget.JST)
_NOW = _SUNDAY + datetime.timedelta(days=2, hours=10)


class _Clock:
    def __init__(self, now: datetime.datetime = _NOW) -> None:
        self.now = now

    def __call__(self) -> datetime.datetime:
        return self.now


@pytest.fixture(autouse=True)
def _without_fsync(monkeypatch: pytest.MonkeyPatch) -> None:
    begin_write = usage_observation._begin_write

    def begin_write_without_fsync(db: sqlite3.Connection) -> None:
        db.execute("PRAGMA synchronous=OFF")
        begin_write(db)

    monkeypatch.setattr(usage_observation, "_begin_write", begin_write_without_fsync)


@pytest.fixture(name="clock")
def _clock_fixture() -> _Clock:
    return _Clock()


@pytest.fixture(name="spending")
def _spending_fixture(tmp_path: pathlib.Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch) -> payg_spending.Spending:
    state = tmp_path / "state"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    return payg_spending.Spending(
        tmp_path / "wallet",
        "host-a",
        clock=clock,
        claude_home=tmp_path / "claude",
        codex_home=tmp_path / "codex",
        state_root=state,
    )


def _status(
    engine: str = "claude", *, budget: float | None = 100.0, peers: float = 0.0, now: datetime.datetime = _NOW
) -> payg_budget.PaygBudgetStatus:
    return payg_budget.PaygBudgetStatus(
        engine=engine,
        raw="unlimited" if budget is None else str(budget),
        budget_usd=budget,
        unlimited=budget is None,
        used_usd=peers,
        own_used_usd=0.0 if peers else None,
        week_start=payg_budget.week_start_jst(now),
        allowed=budget is None or (budget > 0 and peers < budget),
        account="shared",
    )


def _fixed_estimates(monkeypatch: pytest.MonkeyPatch, spending: payg_spending.Spending, amounts: dict[str, float]) -> None:
    monkeypatch.setattr(
        spending, "estimate_usd", lambda _engine, model, role: 0.0 if role == "orchestrate" else amounts.get(model or "")
    )


def _answer(monkeypatch: pytest.MonkeyPatch, clock: _Clock, price: Callable[[str], float | None]) -> None:
    known: dict[str, payg_ledgers.Charges | None] = {}

    def charges(_engine: str, sessions: set[str], *_args: object, **_kwargs: object) -> dict[str, payg_ledgers.Charges]:
        for session in sessions - known.keys():
            usd = price(session)
            known[session] = (
                None if usd is None else payg_ledgers.Charges({session: (clock.now.timestamp(), usd)} if usd else {}, True)
            )
        return {session: found for session in sessions if (found := known[session]) is not None}

    monkeypatch.setattr(payg_ledgers, "session_charges", charges)


def _open(
    spending: payg_spending.Spending,
    model: str,
    launch: str,
    *,
    engine: str = "claude",
    budget: float | None = 100.0,
    peers: float = 0.0,
    now: datetime.datetime = _NOW,
) -> payg_spending.Turn:
    status = _status(engine, budget=budget, peers=peers, now=now)
    return spending.open(status, launch=launch, turn="1", model=model, role="delegate")


def test_new_turn_fits_only_within_confirmed_unposted_and_estimate(
    spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0, "eleven": 11.0})
    _open(spending, "ten", "running", peers=80.0)
    with pytest.raises(payg_spending.Refused):
        _open(spending, "eleven", "too-large", peers=80.0)
    _open(spending, "ten", "fits", peers=80.0)
    assert spending.reserved_usd("claude") == 20.0
    with pytest.raises(payg_spending.Refused):
        _open(spending, "ten", "no-room", peers=80.0)


def test_status_counts_unposted_estimates(spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixed_estimates(monkeypatch, spending, {"twenty": 20.0})
    assert spending.with_reservations(_status(peers=80.0)).allowed
    _open(spending, "twenty", "running", peers=80.0)
    adjusted = spending.with_reservations(_status(peers=80.0))
    assert adjusted.reserved_usd == 20.0
    assert not adjusted.allowed


def test_concurrent_requests_for_the_last_room_reserve_once(
    spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"five": 5.0})
    _open(spending, "five", "warm-up", peers=90.0)
    barrier = Barrier(2)

    def request(launch: str) -> bool:
        barrier.wait()
        try:
            _open(spending, "five", launch, peers=90.0)
        except payg_spending.Refused:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(request, ("terminal-1", "terminal-2")))
    assert sorted(results) == [False, True]
    assert spending.reserved_usd("claude") == 10.0


def test_resend_of_an_active_request_reserves_once(spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    first = _open(spending, "ten", "session")
    again = _open(spending, "ten", "session")
    assert again == first
    assert spending.reserved_usd("claude") == 10.0


def test_launch_failure_releases_and_allows_a_new_attempt(
    spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"sixty": 60.0})
    first = _open(spending, "sixty", "session")
    with pytest.raises(payg_spending.Refused):
        _open(spending, "sixty", "other")
    spending.end(first, "launch_failed")
    retry = _open(spending, "sixty", "session")
    assert retry != first
    assert spending.reserved_usd("claude") == 60.0


def test_unknown_end_keeps_the_estimate_until_reported(
    spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"sixty": 60.0})
    spending.bind(_open(spending, "sixty", "crashed"), "running")
    clock.now = _SUNDAY + datetime.timedelta(days=13)
    with pytest.raises(payg_spending.Refused):
        _open(spending, "sixty", "next-week", now=clock.now)
    assert spending.reserved_usd("claude") == 60.0


def test_unbound_claude_launch_expires_after_the_initialization_week(spending, clock, monkeypatch):
    _fixed_estimates(monkeypatch, spending, {"sixty": 60.0})
    _open(spending, "sixty", "crashed")
    clock.now = _SUNDAY + datetime.timedelta(days=7)
    assert spending.with_reservations(_status(now=clock.now)).reserved_usd == 0
    clock.now += datetime.timedelta(days=7, seconds=-1)
    _open(spending, "sixty", "starting", now=clock.now)
    clock.now += datetime.timedelta(seconds=2)
    with pytest.raises(payg_spending.Refused):
        _open(spending, "sixty", "too-soon", now=clock.now)
    clock.now += datetime.timedelta(days=7)
    _open(spending, "sixty", "next", now=clock.now)
    assert spending.reserved_usd("claude") == 60


@pytest.mark.parametrize(("engine", "turn"), [("claude", "abc123"), ("gemini", "1"), ("codex", "abc123")])
def test_unbound_run_skill_stays_reserved_until_it_reports_completion(spending, clock, monkeypatch, engine, turn):
    monkeypatch.setattr(spending, "estimate_usd", lambda *_: 10.0)
    spending.open(_status(engine), launch="cli", turn=turn, model="opus", role="orchestrate")
    clock.now += datetime.timedelta(days=14)
    spending.refresh(engine)
    assert spending.reserved_usd(engine) == 10
    monkeypatch.setattr(process_identity.ProcessIdentity, "exists", lambda _identity: False)
    spending.refresh(engine)
    assert spending.reserved_usd(engine) == 10
    clock.now += datetime.timedelta(days=7)
    spending.refresh(engine)
    assert spending.reserved_usd(engine) == 0


@pytest.mark.parametrize("report", ["bind", "end"])
@pytest.mark.parametrize("during_refresh", [True, False])
def test_late_launch_report_supersedes_expiry(spending, clock, monkeypatch, report, during_refresh):
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    spending.open(_status(), launch="s", turn="1", model="ten", role="delegate", session_id="s")
    pending = _open(spending, "ten", "starting")
    clock.now += datetime.timedelta(days=7)

    def arrived():
        if report == "bind":
            spending.bind(pending, "running")
        else:
            spending.end(pending, "finished")

    def charges(*_args, **_kwargs):
        arrived()
        return {}

    if during_refresh:
        with monkeypatch.context() as patch:
            patch.setattr(payg_ledgers, "session_charges", charges)
            spending.refresh("claude")
    else:
        spending.refresh("claude")
        assert spending.reserved_usd("claude") == 10
        arrived()
    spending.refresh("claude")
    assert spending.reserved_usd("claude") == 20
    clock.now += datetime.timedelta(days=7)
    spending.refresh("claude")
    assert spending.reserved_usd("claude") == (20 if report == "bind" else 10)


def test_unknown_estimate_is_refused_not_zero(spending: payg_spending.Spending) -> None:
    with pytest.raises(payg_spending.Refused):
        _open(spending, "vendor-unknown-model", "session")
    assert spending.reserved_usd("claude") == 0.0
    _open(spending, "vendor-unknown-model", "unlimited", budget=None)
    assert spending.reserved_usd("claude") == spending.estimate_usd("claude", None, "delegate")


@pytest.mark.parametrize(
    ("engine", "model", "candidates"),
    [
        ("claude", "sonnet", ("claude-sonnet-4-5", "claude-sonnet-5-5")),
        ("claude", "opus[1m]", ("claude-opus-4-5", "claude-opus-5-5")),
        ("claude", None, ("claude-opus-4-5", "claude-mythos-5-1", "claude-haiku-5-5")),
        ("codex", None, ("gpt-6-astra", "gpt-6-luna")),
    ],
)
def test_alias_and_default_model_use_the_most_expensive_candidate(
    spending: payg_spending.Spending, engine: str, model: str | None, candidates: tuple[str, ...]
) -> None:
    estimate = spending.estimate_usd(engine, model, "delegate")
    prices = [model_pricing.response_price(name, payg_spending.ASSUMED_TURN_TOKENS) for name in candidates]
    assert estimate is not None
    assert estimate >= max(price for price in prices if price is not None)


def test_estimate_uses_history_maximum_then_falls_back_to_pricing(
    spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    priced = model_pricing.response_price("claude-opus-5-5", payg_spending.ASSUMED_TURN_TOKENS)
    assert priced is not None
    assert spending.estimate_usd("claude", "claude-opus-5-5", "delegate") == priced
    actuals = iter((1.0, 4.0, 2.0))
    _answer(monkeypatch, clock, lambda _session: next(actuals))
    for launch in ("a", "b", "c"):
        turn = spending.open(_status(), launch=launch, turn="1", model="claude-opus-5-5", role="delegate", session_id=launch)
        spending.end(turn, "finished")
        spending.refresh("claude")
    assert spending.estimate_usd("claude", "claude-opus-5-5", "delegate") == 4.0
    assert spending.estimate_usd("claude", "claude-opus-5-5", "review") == priced


def test_budget_zero_refuses_and_releases_nothing_twice(
    spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    _open(spending, "ten", "before-zero")
    with pytest.raises(payg_spending.Refused):
        _open(spending, "ten", "after-zero", budget=0.0)
    assert spending.reserved_usd("claude") == 10.0


def test_delay_margin_uses_recent_speed_and_refreshes(spending, monkeypatch):
    monotonic = [100.0]
    monkeypatch.setattr(payg_budget, "_spend_cache", {})
    monkeypatch.setattr(payg_budget, "monotonic", lambda: monotonic[0])
    used = [20.0]
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", lambda *a, **kw: used[0])

    def observe():
        return payg_budget.check_payg_budget("claude", "100", account="shared")

    assert observe().used_usd == 20
    monotonic[0] += 60
    used[0] = 80
    _fixed_estimates(monkeypatch, spending, {"running": 10, "fits": 5, "too": 6})
    spending.open(observe(), launch="active", turn="1", model="running", role="delegate")
    monotonic[0] += 5
    with pytest.raises(payg_spending.Refused):
        spending.open(observe(), launch="too", turn="1", model="too", role="delegate")
    spending.open(observe(), launch="fits", turn="1", model="fits", role="delegate")
    assert not spending.with_reservations(observe()).allowed
    monotonic[0] += 60
    used[0] = 101
    assert not observe().allowed


@pytest.mark.parametrize("field", ["shared_hosts", "missing_hosts"])
def test_no_independent_issuance_for_shared_or_unknown_wallet(tmp_path, clock, field):
    for host, peer in (("a", "b"), ("b", "a")):
        local = payg_spending.Spending(tmp_path / host, host, clock=clock)
        status = dataclasses.replace(_status(), **{field: (peer,)})
        with pytest.raises(payg_spending.Refused):
            local.open(status, launch=host, turn="1", model="sonnet", role="delegate")
        assert not local.with_reservations(status).allowed
        local.open(dataclasses.replace(_status(), account="solo"), launch=host, turn="1", model="sonnet", role="delegate")


@pytest.mark.parametrize(("seq", "detail", "expected"), [(1, True, 0), (2, True, 0), (1, False, 10)])
def test_restart_settles_a_completed_conversation_only_with_its_charges(
    spending, clock, tmp_path, monkeypatch, seq, detail, expected
):
    _fixed_estimates(monkeypatch, spending, {"ten": 10})
    spending.open(_status(), launch="s", turn="1", model="ten", role="delegate", session_id="s")
    clock.now += datetime.timedelta(seconds=30)
    state = tmp_path / "state"
    legacy_registry.publish(
        "s",
        engine="claude",
        cwd=str(tmp_path),
        turn_seq=seq,
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        state_root=state,
        session_updated_at=clock.now.isoformat(),
    )
    _answer(monkeypatch, clock, lambda _session: 0.004 if detail else None)
    restarted = payg_spending.Spending(tmp_path / "wallet", "host-a", clock=clock, state_root=state)
    restarted.refresh("claude")
    clock.now += datetime.timedelta(days=7)
    assert restarted.reserved_usd("claude") == pytest.approx(expected, abs=0.01)


@pytest.mark.parametrize(
    ("turn", "state_name", "expected"),
    [
        ("2", "done", 0),
        pytest.param("1", "done", 0, id="crashed-turn-is-recorded-under-the-next-number"),
        pytest.param("5f0c", "done", 0, id="steered-turn-is-named-by-its-message"),
        ("2", "active", 10),
    ],
)
def test_restart_settles_a_turn_ended_after_the_conversation_moved_to_a_runner(
    spending, clock, tmp_path, monkeypatch, turn, state_name, expected
):
    _fixed_estimates(monkeypatch, spending, {"ten": 10})
    state = tmp_path / "state"
    legacy_registry.publish(
        "s",
        engine="claude",
        cwd=str(tmp_path),
        turn_seq=1,
        state=legacy_registry.PublicationState.RESULT_COMPLETED,
        state_root=state,
    )
    legacy_registry.release("s", reason="stopped", state_root=state)
    row = {"engine": "claude", "cwd": str(tmp_path), "status": "completed", "launch_kind": "delegate"}
    unset = dict.fromkeys(("model", "effort", "model_type"))
    with agents_db.connect(state) as connection:
        agents_db.adopt(
            connection,
            "s",
            caller={},
            resume={},
            row={**row, **unset, "turn_seq": 2, "session_updated_at": (clock.now + datetime.timedelta(seconds=30)).isoformat()},
            owner_root="root",
            owner_writer="root.json",
            cwd=str(tmp_path),
            plugin_root="/",
        )
        connection.execute("UPDATE agents SET state=?", (state_name,))
    spending.open(_status(), launch="s", turn=turn, model="ten", role="delegate", session_id="s")
    clock.now += datetime.timedelta(seconds=30)
    _answer(monkeypatch, clock, lambda _session: 0.004)
    restarted = payg_spending.Spending(tmp_path / "wallet", "host-a", clock=clock, state_root=state)
    restarted.refresh("claude")
    clock.now += datetime.timedelta(days=7)
    assert restarted.reserved_usd("claude") == pytest.approx(expected, abs=0.01)


def test_local_retry_checks_current_capacity(spending, monkeypatch):
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    first = _open(spending, "ten", "session", peers=90)
    with pytest.raises(payg_spending.Refused):
        _open(spending, "ten", "session", peers=90, budget=99)
    assert _open(spending, "ten", "session", peers=90) == first


def _write_claude_record(
    root: pathlib.Path, session_id: str, moments: list[datetime.datetime], *, untimed_cost: float | None = None, name: str = ""
) -> pathlib.Path:
    """`untimed_cost`は実機と同じ時刻なしの`cost-state`を末尾に置く。 pyfltr: allow-comment(外部制約)"""
    path = root / "claude" / "projects" / "work" / f"{name or session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, object]] = [
        {
            "type": "assistant",
            "timestamp": moment.isoformat(),
            "message": {"id": f"{session_id}-{index}", "model": "claude-opus-5-5", "usage": {"input_tokens": 1_000_000}},
        }
        for index, moment in enumerate(moments)
    ]
    if untimed_cost is not None:
        entries.append(session_tree.cost_state(untimed_cost, moments[0].isoformat()))
    path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")
    return path


@pytest.mark.parametrize("defect", ["model", "usage", "tokens", "mixed"])
@pytest.mark.parametrize("late", [False, True])
def test_incomplete_charges_hold_the_rest_of_the_estimate(tmp_path, spending, clock, monkeypatch, defect, late):
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    turn = _open(spending, "ten", "partial")
    record = _write_claude_record(tmp_path, "partial", [clock.now, clock.now])
    first, second = map(json.loads, record.read_text(encoding="utf-8").splitlines())
    original = record.read_text(encoding="utf-8")
    spending.end(turn, "finished", session_id="partial")
    if late:
        record.write_text(json.dumps(first), encoding="utf-8")
        assert spending.refresh("claude")
        assert spending.reserved_usd("claude") == 0
    if defect == "mixed":
        second["message"]["usage"] = {"input_tokens": 3_000_000, "output_tokens": None}
    elif defect == "tokens":
        second["message"]["usage"] = {"output_tokens": None}
    else:
        second["message"][defect] = "unpriced" if defect == "model" else None
    record.write_text("\n".join(map(json.dumps, [first, second])), encoding="utf-8")
    monkeypatch.setattr(payg_spending, "_default", spending)
    status = payg_budget.check_payg_budget("claude", "100", now=clock.now)
    assert status.used_usd == _unit() * (4 if defect == "mixed" else 1)
    assert spending.reserved_usd("claude") == max(0, 10 - status.used_usd)
    assert payg_budget.display_fields(status, key_configured=True)["usage_state"] == "unknown"
    record.write_text(original, encoding="utf-8")
    assert spending.refresh("claude")
    assert spending.reserved_usd("claude") == 0


def _unit() -> float:
    unit = model_pricing.response_price("claude-opus-5-5", {"input_tokens": 1_000_000})
    assert unit is not None
    return unit


def test_failed_turns_before_output_are_not_estimate_samples(
    spending: payg_spending.Spending, clock: _Clock, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actuals = iter((4.0, 4.0, 4.0, 0.1, 0.1, 0.1))
    _answer(monkeypatch, clock, lambda _session: next(actuals))
    for index, outcome in enumerate(("finished",) * 3 + ("failed",) * 3):
        turn = spending.open(
            _status(), launch=f"l{index}", turn="1", model="claude-opus-5-5", role="delegate", session_id=f"l{index}"
        )
        clock.now += datetime.timedelta(minutes=1)
        spending.end(turn, cast(payg_spending.Outcome, outcome))
        spending.refresh("claude")
    assert spending.estimate_usd("claude", "claude-opus-5-5", "delegate") == 4.0
    assert spending.reserved_usd("claude") == 0.0


def test_delegate_leaves_room_for_recent_orchestrator_on_a_different_model(spending, clock, monkeypatch):
    actuals = iter((2.0, 6.0, 4.0))
    _answer(monkeypatch, clock, lambda _session: next(actuals))
    for session in ("first", "second", "third"):
        turn = spending.open(
            _status(), launch=session, turn="1", model="claude-opus-5-5", role="orchestrate", session_id=session
        )
        clock.now += datetime.timedelta(minutes=1)
        spending.end(turn, "finished")
        spending.refresh("claude")
    _open(spending, "claude-sonnet-5-5", "worker")
    estimate = spending.estimate_usd("claude", "claude-sonnet-5-5", "delegate")
    assert spending.reserved_usd("claude") == estimate
    with pytest.raises(payg_spending.Refused, match=r"取り置き\$6\.00"):
        _open(spending, "claude-sonnet-5-5", "over", budget=18.0 + estimate)


@pytest.mark.parametrize(
    ("engine", "used", "exhausted"),
    [("codex", 84.0, False), ("codex", 86.0, True), ("codex", 96.0, True), ("claude", 74.0, False), ("claude", 76.0, True)],
    ids=["次のターンが収まる", "収まらない", "余裕に届いた", "取り置きも収まる", "取り置きが収まらない"],
)
def test_budget_is_exhausted_when_the_next_turn_no_longer_fits(
    spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch, engine: str, used: float, exhausted: bool
) -> None:
    monkeypatch.setattr(spending, "estimate_usd", lambda *_: 10.0)
    status = dataclasses.replace(_status(budget=100.0), engine=engine, used_usd=used, margin_usd=5.0, reserved_usd=50.0)
    assert spending.exhausted(status) is exhausted


@pytest.mark.parametrize("loss", ["none", "missing", "broken", "before-first-read"])
@pytest.mark.parametrize("finish", ["finished", "failed", "stopped", "switched", "unknown"])
def test_judged_amount_is_the_itemized_total_and_the_running_turns(
    tmp_path: pathlib.Path,
    spending: payg_spending.Spending,
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    finish: str,
    loss: str,
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 50.0})
    minute = datetime.timedelta(minutes=1)
    before, inside, late = clock.now - 30 * minute, clock.now + minute / 2, clock.now + 6 * minute
    turn = spending.open(_status(budget=1000.0), launch="s", turn="1", model="ten", role="delegate", session_id="s")
    spending.open(_status(budget=1000.0), launch="r", turn="1", model="ten", role="delegate", session_id="r")
    record = _write_claude_record(tmp_path, "s", [before, inside], untimed_cost=999.0)
    (record.parent / "s" / "subagents").mkdir(parents=True)
    _write_claude_record(tmp_path, "agent-1", [before, inside], name="s/subagents/agent-1")
    _write_claude_record(tmp_path, "r", [inside])
    clock.now += minute
    assert (spending.refresh("claude"), spending.balance("claude")) == (
        True,
        (payg_spending._micro(3 * _unit()), payg_spending._micro(100.0 - 3 * _unit())),
    ), "動いている間は、記録された額と見込みの残りを足す"
    if finish == "stopped":
        monkeypatch.setattr(payg_spending.session_registry, "resolve_conversation", _stopped_at(clock.now))
    elif finish == "switched":
        spending.leave("s")
    elif finish != "unknown":
        spending.end(turn, cast(payg_spending.Outcome, finish))
    clock.now += datetime.timedelta(seconds=payg_spending.LATE_RESPONSE_SECONDS)
    if loss != "before-first-read":
        _write_claude_record(tmp_path, "s", [before, inside, late])
        spending.refresh("claude")
    if loss == "broken":
        record.write_text(record.read_text(encoding="utf-8").splitlines()[0] + "\n{", encoding="utf-8")
    elif loss != "none":
        record.unlink()
    complete = spending.refresh("claude")
    counted = 2 if finish == "switched" or loss == "before-first-read" else 3
    held = (50.0 - counted * _unit() if finish == "unknown" or loss == "before-first-read" else 0.0) + 50.0 - _unit()
    assert complete is (loss == "none")
    assert spending.balance("claude") == (
        payg_spending._micro((counted + 1) * _unit()),
        payg_spending._micro(held),
    )


def _stopped_at(moment: datetime.datetime) -> Callable[..., session_registry.SessionResolution]:
    def resolve(session_id: str, **_kwargs: object) -> session_registry.SessionResolution:
        if session_id != "s":
            return session_registry.SessionResolution(session_registry.Resolution.MISSING)
        return session_registry.SessionResolution(
            session_registry.Resolution.RELEASED, released_reason="stopped", released_at=moment.isoformat()
        )

    return resolve


def test_consecutive_turns_and_copied_records_count_each_response_once(
    tmp_path: pathlib.Path, spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    moments: list[datetime.datetime] = []
    for name in ("1", "2"):
        spending.open(_status(budget=1000.0), launch="s", turn=name, model="ten", role="delegate", session_id="s")
        moments.append(clock.now + datetime.timedelta(seconds=5))
        clock.now += datetime.timedelta(minutes=1)
    _write_claude_record(tmp_path, "s", moments)
    copied = _write_claude_record(tmp_path, "s", moments).read_text(encoding="utf-8")
    (tmp_path / "claude" / "projects" / "copy").mkdir()
    (tmp_path / "claude" / "projects" / "copy" / "s.jsonl").write_text(copied, encoding="utf-8")
    spending.refresh("claude")
    assert spending.balance("claude") == (
        payg_spending._micro(2 * _unit()),
        payg_spending._micro(10.0 - _unit()),
    ), "終了の記録がなくても、次の仕事が始まった方の見込みは外す"


@pytest.mark.parametrize("start", [_NOW, _SUNDAY - datetime.timedelta(minutes=5)], ids=["same-week", "across-weeks"])
@pytest.mark.parametrize("following", [False, True], ids=["grace-expired", "next-turn"])
@pytest.mark.parametrize("unpriced", [False, True], ids=["no-response", "unknown-price"])
def test_failed_turn_releases_only_without_a_response(tmp_path, spending, clock, monkeypatch, start, following, unpriced):
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    clock.now = start
    turn = _open(spending, "ten", "s", now=start)
    clock.now += datetime.timedelta(minutes=3)
    if unpriced:
        record = _write_claude_record(tmp_path, "s", [clock.now])
        entry = json.loads(record.read_text(encoding="utf-8"))
        entry["message"]["model"] = "unpriced"
        record.write_text(json.dumps(entry), encoding="utf-8")
    clock.now += datetime.timedelta(minutes=4)
    spending.end(turn, "failed", session_id="s")
    clock.now += datetime.timedelta(minutes=1 if following else 35)
    if following:
        spending.open(_status(), launch="s", turn="2", model="ten", role="delegate", session_id="s")
    spending.refresh("claude")
    assert spending.reserved_usd("claude") == (10 if following else 0) + (10 if unpriced else 0)


def test_unmeasured_previous_week_is_not_zero_cost_history(tmp_path, spending, clock):
    clock.now = _SUNDAY - datetime.timedelta(minutes=5)
    model = "claude-opus-5-5"
    estimate = spending.estimate_usd("claude", model, "delegate")
    turns = {name: _open(spending, model, name, now=clock.now) for name in ("a", "b", "c")}
    for name, turn in turns.items():
        _write_claude_record(tmp_path, name, [clock.now])
        spending.end(turn, "finished", session_id=name)
    clock.now = _SUNDAY + datetime.timedelta(minutes=35)
    assert spending.refresh("claude")
    assert spending.reserved_usd("claude") == 0
    assert spending.estimate_usd("claude", model, "delegate") == estimate
    with spending._read() as db:
        assert db is not None
        assert [row[0] for row in db.execute("SELECT actual FROM payg_turn")] == [-1, -1, -1]


def test_a_finished_turn_without_any_record_is_held_only_during_its_week(
    spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    for launch, outcome in (("finished", "finished"), ("failed", "failed")):
        turn = spending.open(_status(), launch=launch, turn="1", model="ten", role="delegate", session_id=launch)
        spending.end(turn, cast(payg_spending.Outcome, outcome))
    clock.now += datetime.timedelta(seconds=payg_spending.LATE_RESPONSE_SECONDS)
    spending.refresh("claude")
    assert spending.reserved_usd("claude") == 10.0
    clock.now += datetime.timedelta(days=7)
    spending.refresh("claude")
    assert spending.reserved_usd("claude") == 0.0


def test_a_turn_across_the_week_boundary_is_split_by_week(
    tmp_path: pathlib.Path, spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 50.0})
    boundary = _SUNDAY + datetime.timedelta(days=7)
    second = datetime.timedelta(seconds=1)
    clock.now = boundary - 10 * second
    turn = spending.open(_status(now=clock.now), launch="s", turn="1", model="ten", role="delegate", session_id="s")
    _write_claude_record(tmp_path, "s", [boundary - 5 * second])
    clock.now = boundary - second
    spending.refresh("claude")
    assert spending.balance("claude").used_usd == pytest.approx(_unit())
    _write_claude_record(tmp_path, "s", [boundary - 5 * second, boundary, boundary + second])
    clock.now = boundary + 2 * second
    spending.refresh("claude")
    assert spending.balance("claude") == (payg_spending._micro(2 * _unit()), payg_spending._micro(50.0 - 3 * _unit()))
    spending.end(turn, "finished")
    spending.refresh("claude")
    assert spending.balance("claude") == (payg_spending._micro(2 * _unit()), 0)


def test_turns_started_by_an_older_version_do_not_stay_held(
    tmp_path: pathlib.Path, spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    inside = clock.now + datetime.timedelta(seconds=5)
    minute = datetime.timedelta(minutes=1)
    with usage_observation.allocation_database(tmp_path / "wallet", write=True) as db:
        assert db is not None
        db.execute(
            "CREATE TABLE payg_turn(request TEXT PRIMARY KEY NOT NULL, engine TEXT NOT NULL, account TEXT NOT NULL,"
            " launch TEXT NOT NULL, turn TEXT NOT NULL, attempt INTEGER NOT NULL, model TEXT NOT NULL, role TEXT NOT NULL,"
            " session_id TEXT, started_at REAL NOT NULL, ended_at REAL, outcome TEXT, actual INTEGER, settled_until REAL)"
        )
        for name, ended, actual in (("settled", True, 5_000_000), ("ended", True, None), ("running", False, None)):
            row = (name, "claude", "", name, "1", 1, "ten", "delegate", name, clock.now.timestamp())
            end = (clock.now + minute).timestamp() if ended else None
            db.execute(
                "INSERT INTO payg_turn VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (*row, end, "finished" if ended else None, actual, None),
            )
            _write_claude_record(tmp_path, name, [inside, inside + 120 * minute] if ended else [inside])
    clock.now += 180 * minute
    spending.refresh("claude")
    assert spending.balance("claude") == (payg_spending._micro(3 * _unit()), payg_spending._micro(10.0 - _unit()))
    clock.now += datetime.timedelta(days=7)
    spending.refresh("claude")
    assert spending.balance("claude") == (0, 0)


def test_an_earlier_measurement_does_not_overwrite_a_later_one(
    spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    spending.open(_status(), launch="s", turn="1", model="ten", role="delegate", session_id="s")
    amounts = [5.0, 7.0]

    def charges(*_args: object, **_kwargs: object) -> dict[str, payg_ledgers.Charges]:
        usd = amounts.pop(0)
        if amounts:
            spending.refresh("claude")
        return {"s": payg_ledgers.Charges({"r": (clock.now.timestamp(), usd)}, True)}

    monkeypatch.setattr(payg_ledgers, "session_charges", charges)
    spending.refresh("claude")
    assert spending.balance("claude") == (7_000_000, 3_000_000)


@pytest.mark.parametrize("next_turn", ["payg", "other-connection"])
def test_a_turn_begun_while_the_record_is_read_is_not_added_to_the_previous_one(
    spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch, next_turn: str
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    status = _status(budget=1000.0)
    spending.end(spending.open(status, launch="s", turn="1", model="ten", role="delegate", session_id="s"), "finished")
    begun = clock.now.timestamp()
    responses = {"first": (begun, 1.0)}
    interrupt = [True]

    def charges(*_args: object, **_kwargs: object) -> dict[str, payg_ledgers.Charges]:
        if interrupt.pop() if interrupt else False:
            clock.now += datetime.timedelta(minutes=1)
            if next_turn == "payg":
                spending.open(status, launch="s", turn="2", model="ten", role="delegate", session_id="s")
            else:
                spending.leave("s")
            responses["second"] = (clock.now.timestamp() + 5, 10.0)
        return {"s": payg_ledgers.Charges(dict(responses), True)}

    monkeypatch.setattr(payg_ledgers, "session_charges", charges)
    spending.refresh("claude")
    clock.now += datetime.timedelta(minutes=1)
    spending.refresh("claude")
    assert spending.balance("claude").used == (11_000_000 if next_turn == "payg" else 1_000_000)
    with spending._read() as db:
        assert db is not None
        assert db.execute("SELECT actual FROM payg_turn WHERE turn='1'").fetchone()[0] == 1_000_000


def test_a_shared_turn_that_ends_while_being_confirmed_is_not_reopened_without_its_estimate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(payg_spending.Spending, "estimate_usd", lambda *_: 5.0)
    status = dataclasses.replace(_status(budget=9.0), shared_hosts=("peer",), wallet_protocol=True)
    host = payg_spending.Spending(tmp_path / "a", "a", clock=_Clock())
    asked: list[int] = []

    def reserve(_status: payg_budget.PaygBudgetStatus, amount: int, margin: int) -> str:
        if asked:
            host.end(first, "failed")
        asked.append(amount)
        nonce = host.claim("claude", _MEMBERS, amount, margin)
        assert host.issue(nonce, _MEMBERS, (host.observe(status, "a", _MEMBERS),))
        return nonce

    def start() -> payg_spending.Turn:
        return host.open(status, launch="a", turn="1", model="m", role="r", reserve_shared=reserve)

    first = start()
    with pytest.raises(payg_spending.Refused, match="終わった"):
        start()
    assert asked == [5_000_000, 0]


def test_observed_budget_equals_the_amount_judged_on_a_single_host(spending: payg_spending.Spending) -> None:
    assert spending.observe(_status(budget=2.01), "a", _MEMBERS).budget == 2_010_000


def test_start_is_allowed_exactly_while_the_shown_room_covers_it(
    tmp_path: pathlib.Path, spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0, "over": 10.01})
    turn = spending.open(_status(budget=1000.0), launch="s", turn="1", model="ten", role="delegate", session_id="s")
    _write_claude_record(tmp_path, "s", [clock.now + datetime.timedelta(seconds=5)])
    clock.now += datetime.timedelta(minutes=1)
    spending.end(turn, "finished")
    spending.refresh("claude")
    used = spending.balance("claude").used_usd
    status = dataclasses.replace(_status(budget=used + 10.0), used_usd=used)
    assert spending.fits(status, "ten", "delegate") and not spending.fits(status, "over", "delegate")
    with pytest.raises(payg_spending.Refused) as refused:
        _open(spending, "over", "over", budget=used + 10.0)
    for part in ("使用額$", "未計上の見込み$0.00", "今回の見込み$10.01", "週予算$"):
        assert part in str(refused.value)
    _open(spending, "ten", "fits", budget=used + 10.0)
    assert not spending.fits(status, "ten", "delegate")


def _orders(left: tuple[str, ...], right: tuple[str, ...]) -> Iterator[tuple[tuple[str, str], ...]]:
    """代表は観測と判定を1件ずつ行うため、`observe`から`issue`までに相手の同じ区間を挟まない。
    pyfltr: allow-comment(外部制約)
    """
    for places in itertools.combinations(range(len(left) + len(right)), len(left)):
        steps = {"a": iter(left), "b": iter(right)}
        order = tuple(
            (host, next(steps[host])) for host in ("a" if i in places else "b" for i in range(len(left) + len(right)))
        )
        holder = None
        for host, step in order:
            if step in ("observe-a", "observe-b", "issue") and holder not in (None, host):
                break
            holder = host if step.startswith("observe") else None if step == "issue" else holder
        else:
            yield order


_MEMBERS = ("a", "b")
_STEPS = ("claim", "observe-a", "observe-b", "issue", "finish")


@pytest.mark.cpu_limit(4.0, reason="2端末の操作の全順序を実DBで確かめる。負荷の高いホストで最大3.04秒。")
@pytest.mark.parametrize("finish", ["started", "lost-reply", "crashed"])
def test_every_order_of_two_hosts_stays_within_the_shared_budget(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, finish: str
) -> None:
    monkeypatch.setattr(payg_spending.Spending, "estimate_usd", lambda *_: 5.0)
    status = dataclasses.replace(_status(budget=9.0), shared_hosts=("peer",), wallet_protocol=True)
    orders = list(_orders(_STEPS, _STEPS))
    assert len(orders) > 20
    for number, order in enumerate(orders):
        clock = _Clock()
        hosts = {host: payg_spending.Spending(tmp_path / f"{number}{host}", host, clock=clock) for host in _MEMBERS}
        nonces: dict[str, str] = {}
        seen: dict[str, list[payg_spending.Observation]] = {"a": [], "b": []}
        accepted: dict[str, bool] = {}
        for host, step in order:
            match step:
                case "claim":
                    nonces[host] = hosts[host].claim("claude", _MEMBERS, 5_000_000, 0)
                case "observe-a" | "observe-b":
                    seen[host].append(hosts[step[-1]].observe(status, step[-1], _MEMBERS))
                case "issue":
                    accepted[host] = hosts["a"].issue(nonces[host], _MEMBERS, tuple(seen[host]))
                case _ if not accepted[host] or (host == "b" and finish == "lost-reply"):
                    hosts[host].withdraw(nonces[host])
                case _ if host == "a" or finish == "started":
                    nonce = nonces[host]
                    hosts[host].open(
                        status, launch=host, turn="1", model="m", role="r", reserve_shared=lambda *_, nonce=nonce: nonce
                    )
        started = [host for host in _MEMBERS if hosts[host].reserved_usd("claude")]
        assert len(started) <= 1 and any(accepted.values()), order
        assert finish != "started" or len(started) == 1, order
        clock.now += datetime.timedelta(seconds=payg_spending.CLAIM_SECONDS)
        with pytest.raises(payg_spending.Refused, match="期限"):
            hosts["b"].open(
                status, launch="b", turn="late", model="m", role="r", reserve_shared=lambda *_, nonce=nonces["b"]: nonce
            )


def test_a_claim_for_another_membership_is_counted_until_it_starts(
    tmp_path: pathlib.Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(payg_spending.Spending, "estimate_usd", lambda *_: 5.0)
    status = _status(budget=9.0)
    member, representative = (payg_spending.Spending(tmp_path / host, host, clock=clock) for host in ("b", "0"))
    member.claim("claude", ("a", "b"), 5_000_000, 0)
    group = ("0", "a", "b")
    nonce = representative.claim("claude", group, 5_000_000, 0)

    def observed() -> tuple[payg_spending.Observation, ...]:
        return representative.observe(status, "0", group), member.observe(status, "b", group)

    assert not representative.issue(nonce, group, observed())
    clock.now += datetime.timedelta(seconds=payg_spending.CLAIM_SECONDS)
    nonce = representative.claim("claude", group, 5_000_000, 0)
    assert representative.issue(nonce, group, observed())
