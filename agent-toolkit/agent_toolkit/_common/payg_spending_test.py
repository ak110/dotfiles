from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import cast

import pytest

from agent_toolkit._common import (
    agents_db,
    model_pricing,
    payg_budget,
    payg_spending,
    payg_wallet,
    session_registry,
    state_paths,
    usage_observation,
)
from agent_toolkit._testing import legacy_registry

_SUNDAY = datetime.datetime(2026, 12, 6, tzinfo=payg_budget.JST)
_NOW = _SUNDAY + datetime.timedelta(days=2, hours=10)


class _Clock:
    def __init__(self, now: datetime.datetime = _NOW) -> None:
        self.now = now

    def __call__(self) -> datetime.datetime:
        return self.now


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
    assert spending.reserved_usd("claude", "shared") == 20.0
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
    assert spending.reserved_usd("claude", "shared") == 10.0


def test_resend_of_an_active_request_reserves_once(spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    first = _open(spending, "ten", "session")
    again = _open(spending, "ten", "session")
    assert again.receipt == first.receipt
    assert spending.reserved_usd("claude", "shared") == 10.0


def test_launch_failure_releases_and_allows_a_new_attempt(
    spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"sixty": 60.0})
    first = _open(spending, "sixty", "session")
    with pytest.raises(payg_spending.Refused):
        _open(spending, "sixty", "other")
    spending.end(first, "launch_failed")
    retry = _open(spending, "sixty", "session")
    assert retry.receipt != first.receipt
    assert spending.reserved_usd("claude", "shared") == 60.0


def test_unknown_end_keeps_the_estimate_until_reported(
    spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"sixty": 60.0})
    _open(spending, "sixty", "crashed")
    clock.now = _SUNDAY + datetime.timedelta(days=13)
    with pytest.raises(payg_spending.Refused):
        _open(spending, "sixty", "next-week", now=clock.now)
    assert spending.reserved_usd("claude", "shared") == 60.0


def test_unknown_estimate_is_refused_not_zero(spending: payg_spending.Spending) -> None:
    with pytest.raises(payg_spending.Refused):
        _open(spending, "vendor-unknown-model", "session")
    assert spending.reserved_usd("claude", "shared") == 0.0
    _open(spending, "vendor-unknown-model", "unlimited", budget=None)
    assert spending.reserved_usd("claude", "shared") == spending.estimate_usd("claude", None, "delegate")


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
    spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch
) -> None:
    priced = model_pricing.response_price("claude-opus-5-5", payg_spending.ASSUMED_TURN_TOKENS)
    assert priced is not None
    assert spending.estimate_usd("claude", "claude-opus-5-5", "delegate") == priced
    actuals = iter((1.0, 4.0, 2.0))
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *_args, **_kwargs: {_SUNDAY.date(): next(actuals)})
    for launch in ("a", "b", "c"):
        turn = spending.open(_status(), launch=launch, turn="1", model="claude-opus-5-5", role="delegate", session_id=launch)
        spending.end(turn, "finished")
        spending.settle()
    assert spending.estimate_usd("claude", "claude-opus-5-5", "delegate") == 4.0
    assert spending.estimate_usd("claude", "claude-opus-5-5", "review") == priced


def test_settled_overrun_stops_paid_starts_but_not_other_products(
    spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *_args, **_kwargs: {_SUNDAY.date(): 101.0})
    turn = spending.open(_status(), launch="s", turn="1", model="ten", role="delegate", session_id="s")
    spending.end(turn, "finished")
    spending.settle()
    assert spending.reserved_usd("claude", "shared") == 0.0
    with pytest.raises(payg_spending.Refused):
        _open(spending, "ten", "after-overrun")
    _open(spending, "ten", "codex-session", engine="codex")
    assert spending.reserved_usd("codex", "shared") == 10.0


def test_budget_zero_refuses_and_releases_nothing_twice(
    spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    _open(spending, "ten", "before-zero")
    with pytest.raises(payg_spending.Refused):
        _open(spending, "ten", "after-zero", budget=0.0)
    assert spending.reserved_usd("claude", "shared") == 10.0


def test_sunday_boundary_counts_each_week_once(
    spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"forty": 40.0})
    saturday = _SUNDAY + datetime.timedelta(days=6, hours=23, minutes=50)
    following = _SUNDAY + datetime.timedelta(days=7)
    clock.now = saturday
    monkeypatch.setattr(
        payg_budget,
        "session_charges_usd",
        lambda *_args, **_kwargs: {_SUNDAY.date(): 30.0, following.date(): 30.0},
    )
    turn = spending.open(_status(now=saturday), launch="s", turn="1", model="forty", role="delegate", session_id="s")
    clock.now = following + datetime.timedelta(minutes=10)
    spending.end(turn, "finished")
    spending.settle()
    _open(spending, "forty", "sunday-1", now=clock.now)
    with pytest.raises(payg_spending.Refused):
        _open(spending, "forty", "sunday-2", now=clock.now)


def test_session_charges_split_by_week_and_exclude_outside_window(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "claude" / "projects" / "work"
    project.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    saturday = datetime.datetime(2026, 12, 12, 23, 59, tzinfo=payg_budget.JST)
    sunday = saturday + datetime.timedelta(minutes=2)
    moments = (saturday - datetime.timedelta(hours=1), saturday, sunday)
    entries = [
        {
            "type": "assistant",
            "timestamp": moment.isoformat(),
            "message": {"id": f"m{index}", "model": "claude-opus-5-5", "usage": {"input_tokens": 1_000_000}},
        }
        for index, moment in enumerate(moments)
    ]
    (project / "session.jsonl").write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")
    unit = model_pricing.response_price("claude-opus-5-5", {"input_tokens": 1_000_000})
    charges = payg_budget.session_charges_usd(
        "claude", "session", saturday - datetime.timedelta(minutes=1), sunday + datetime.timedelta(minutes=1)
    )
    assert charges == {_SUNDAY.date(): unit, (_SUNDAY + datetime.timedelta(days=7)).date(): unit}
    assert payg_budget.session_charges_usd("claude", "missing", saturday, sunday) is None


@pytest.mark.parametrize(("other", "posted", "room"), [(80, 10, 10), (0, 85, 15), (80, 3, 10)])
def test_running_usage_and_unposted_difference(spending, clock, monkeypatch, other, posted, room):
    _fixed_estimates(monkeypatch, spending, {"running": 10, "fits": room, "too": room + 1})
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *a, **kw: {_SUNDAY.date(): posted})
    status = _status(peers=other)
    turn = spending.open(status, launch="active", turn="1", model="running", role="delegate", session_id="active")
    clock.now += datetime.timedelta(seconds=1)
    observed = dataclasses.replace(status, used_usd=other + posted, own_used_usd=posted)
    adjusted = spending.with_reservations(observed)
    assert adjusted.allowed and adjusted.reserved_usd == max(0, 10 - posted)
    with pytest.raises(payg_spending.Refused):
        spending.open(adjusted, launch="too", turn="1", model="too", role="delegate")
    spending.open(adjusted, launch="fits", turn="1", model="fits", role="delegate")
    assert not spending.with_reservations(observed).allowed
    spending.end(turn, "finished")
    spending.settle()
    spending.settle()
    assert spending.with_reservations(observed).reserved_usd == room


@pytest.mark.parametrize("missing", ["user", "before", "partial", "read", "empty"])
def test_unconfirmed_usage_waits_for_measured_zero(tmp_path, spending, clock, monkeypatch, missing):
    path = tmp_path / "claude/projects/work/session.jsonl"
    path.parent.mkdir(parents=True)

    def line(when, usage):
        return json.dumps(
            {"type": "assistant", "timestamp": when.isoformat(), "message": {"model": "claude-opus-5-5", "usage": usage}}
        )

    measured = line(_NOW, {"input_tokens": 0})
    path.write_text(
        {
            "user": '{"type":"user"}',
            "before": line(_NOW - datetime.timedelta(seconds=1), {"input_tokens": 10}),
            "partial": measured + '\n{"type":',
            "read": measured,
            "empty": line(_NOW, {}),
        }[missing],
        encoding="utf-8",
    )
    _fixed_estimates(monkeypatch, spending, {"running": 10})
    turn = spending.open(_status(), launch="s", turn="1", model="running", role="delegate", session_id="session")
    clock.now += datetime.timedelta(seconds=1)
    spending.end(turn, "finished")
    original = pathlib.Path.open

    def read(p, *args, **kwargs):
        if p == path:
            raise OSError
        return original(p, *args, **kwargs)

    with monkeypatch.context() as patch:
        if missing == "read":
            patch.setattr(pathlib.Path, "open", read)
        spending.settle()
    assert spending.reserved_usd("claude", "shared") == 10
    tokens = 0 if missing == "empty" else 1_000_000
    path.write_text(line(_NOW, {"input_tokens": tokens}), encoding="utf-8")
    spending.settle()
    spending.settle()
    assert spending.reserved_usd("claude", "shared") == 0
    assert spending.with_reservations(_status()).used_usd == model_pricing.response_price(
        "claude-opus-5-5", {"input_tokens": tokens}
    )


def test_restart_after_end_reconciles_once(tmp_path, spending, clock, monkeypatch):
    clock.now = _SUNDAY + datetime.timedelta(days=7, seconds=-1)
    _fixed_estimates(monkeypatch, spending, {"running": 10})
    turn = spending.open(_status(now=clock.now), launch="s", turn="1", model="running", role="delegate", session_id="s")
    clock.now += datetime.timedelta(seconds=2)

    def restart():
        return payg_spending.Spending(tmp_path / "wallet", "host-a", clock=clock)

    again = restart()
    again.settle()
    assert again.reserved_usd("claude", "shared") == 10
    again.end(turn, "finished")
    after = restart()
    after.settle()
    assert after.reserved_usd("claude", "shared") == 10
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *a, **kw: {_SUNDAY.date(): 81, clock.now.date(): 15})
    after.settle()
    after.settle()
    assert after.reserved_usd("claude", "shared") == 0
    _fixed_estimates(monkeypatch, after, {"fits": 85, "too": 86})
    with pytest.raises(payg_spending.Refused):
        _open(after, "too", "too", now=clock.now)
    _open(after, "fits", "fits", now=clock.now)


def test_settlement_cut_off_between_the_wallet_and_the_turn_is_redone(spending, monkeypatch):
    """atk serveの停止は精算の終わりを待たないため、途中で終わった精算は次の精算でやり直す。  pyfltr: allow-comment"""
    _fixed_estimates(monkeypatch, spending, {"cut": 10})
    turn = spending.open(_status(), launch="s", turn="1", model="cut", role="delegate", session_id="s")
    spending.end(turn, "finished")
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *a, **kw: {_SUNDAY.date(): 7})

    def cut_off(*_args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(spending, "_record_actual", cut_off)
        with pytest.raises(KeyboardInterrupt):
            spending.settle()
    assert spending.reserved_usd("claude", "shared") == 10
    spending.settle()
    assert spending.reserved_usd("claude", "shared") == 0
    with usage_observation.allocation_database(spending._root, write=False) as db:
        assert db is not None
        assert [row["actual"] for row in db.execute("SELECT actual FROM payg_turn")] == [7 * payg_spending.MICRO_USD]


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
    turn = spending.open(observe(), launch="fits", turn="1", model="fits", role="delegate")
    assert turn.receipt.request.margin == 5_000_000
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


def test_codex_measured_zero_is_not_missing(tmp_path):
    path = tmp_path / "archived_sessions/rollout-example-a-b-c-d-e.jsonl"
    path.parent.mkdir()

    def read(usage):
        path.write_text(
            json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": _NOW.isoformat(),
                    "payload": {"type": "token_count", "info": {"last_token_usage": usage}},
                }
            ),
            encoding="utf-8",
        )
        return payg_budget.session_charges_usd(
            "codex", "a-b-c-d-e", _NOW, _NOW + datetime.timedelta(seconds=1), codex_home=tmp_path
        )

    assert read({}) is None
    assert read({"input_tokens": 0, "output_tokens": 0}) == {_SUNDAY.date(): 0.0}


@pytest.mark.parametrize(("seq", "detail", "expected"), [(1, True, 0), (2, True, 10), (1, False, 10)])
def test_restart_requires_completion_of_same_turn_and_charges(spending, clock, tmp_path, monkeypatch, seq, detail, expected):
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
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *a, **kw: {_SUNDAY.date(): 0.004} if detail else None)
    restarted = payg_spending.Spending(tmp_path / "wallet", "host-a", clock=clock, state_root=state)
    restarted.settle()
    clock.now += datetime.timedelta(days=7)
    assert restarted.reserved_usd("claude", "shared") == expected


def test_restart_settles_a_turn_completed_after_the_conversation_moved_to_a_runner(spending, clock, tmp_path, monkeypatch):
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
    spending.open(_status(), launch="s", turn="2", model="ten", role="delegate", session_id="s")
    clock.now += datetime.timedelta(seconds=30)
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *a, **kw: {_SUNDAY.date(): 0.004})
    restarted = payg_spending.Spending(tmp_path / "wallet", "host-a", clock=clock, state_root=state)
    restarted.settle()
    clock.now += datetime.timedelta(days=7)
    assert restarted.reserved_usd("claude", "shared") == 0


def test_local_retry_checks_current_capacity(spending, monkeypatch):
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    first = _open(spending, "ten", "session", peers=90)
    with pytest.raises(payg_spending.Refused):
        _open(spending, "ten", "session", peers=90, budget=99)
    assert _open(spending, "ten", "session", peers=90).receipt == first.receipt


def _write_claude_record(
    root: pathlib.Path, session_id: str, moments: list[datetime.datetime], *, untimed_cost: float | None = None, name: str = ""
) -> pathlib.Path:
    """Claude Codeの会話の記録を書く。`untimed_cost`は実機と同じ時刻なしの`cost-state`を末尾に置く。 pyfltr: allow-comment"""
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
        entries.append({"type": "cost-state", "totalCostUSD": untimed_cost})
    path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")
    return path


def _unit() -> float:
    unit = model_pricing.response_price("claude-opus-5-5", {"input_tokens": 1_000_000})
    assert unit is not None
    return unit


def test_untimed_cost_state_and_subagents_are_itemized(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """20261216-013328-001の完成条件1・5: 時刻なしの`cost-state`があっても期間内の明細で出す。

    サブエージェントの応答も数える。 pyfltr: allow-comment
    """
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    start = _NOW - datetime.timedelta(hours=1)
    parent = _write_claude_record(tmp_path, "parent", [start - datetime.timedelta(hours=1), _NOW], untimed_cost=999.0)
    subagents = parent.parent / "parent" / "subagents"
    subagents.mkdir(parents=True)
    _write_claude_record(tmp_path, "agent-1", [_NOW], name="parent/subagents/agent-1")
    charges = payg_budget.session_charges_usd("claude", "parent", start, _NOW + datetime.timedelta(minutes=1))
    assert charges == {_SUNDAY.date(): pytest.approx(2 * _unit())}, "期間外の応答と累計は数えず、親と子の期間内の応答を数える"
    assert (
        payg_budget.session_charges_usd(
            "claude", "parent", _NOW + datetime.timedelta(hours=1), _NOW + datetime.timedelta(hours=2)
        )
        == {}
    )


def _settled_turn(
    spending: payg_spending.Spending,
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    outcome: payg_spending.Outcome = "finished",
) -> payg_spending.Turn:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    turn = spending.open(_status(), launch="s", turn="1", model="ten", role="delegate", session_id="s")
    clock.now += datetime.timedelta(minutes=1)
    spending.end(turn, outcome)
    return turn


@pytest.mark.parametrize("late", [None, 5])
def test_turn_without_responses_waits_for_late_responses_then_settles(
    spending: payg_spending.Spending, clock: _Clock, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, late: int | None
) -> None:
    """完成条件2・4: 応答の無いturnは0ドルで精算する。

    終了の記録の後に届いた応答は、そのturnの実績に数える。 pyfltr: allow-comment
    """
    _settled_turn(spending, clock, monkeypatch)
    moments = [] if late is None else [clock.now + datetime.timedelta(minutes=late)]
    _write_claude_record(tmp_path, "s", moments or [_NOW - datetime.timedelta(days=1)])
    spending.settle()
    assert spending.reserved_usd("claude", "shared") == 10.0, "終了の直後は後から届く応答を待つ"
    clock.now += datetime.timedelta(seconds=payg_spending.LATE_RESPONSE_SECONDS)
    spending.settle()
    assert spending.reserved_usd("claude", "shared") == 0.0
    with usage_observation.allocation_database(tmp_path / "wallet", write=False) as db:
        assert db is not None
        (actual,) = db.execute("SELECT actual FROM payg_turn").fetchone()
    assert actual == (0 if late is None else payg_spending._micro(_unit()))


def test_unreadable_turn_is_not_settled_as_zero(
    spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完成条件2: 記録を読めないturnは0ドルにせず、仮計上のまま残す。 pyfltr: allow-comment"""
    _settled_turn(spending, clock, monkeypatch)
    clock.now += datetime.timedelta(seconds=payg_spending.LATE_RESPONSE_SECONDS)
    spending.settle()
    assert spending.reserved_usd("claude", "shared") == 10.0


def test_stale_reservations_are_settled_before_judging_and_refusal_explains(
    spending: payg_spending.Spending, clock: _Clock, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完成条件3: 終わったturnの仮計上が多数残っても、実額が予算内なら新しいturnが始まる。

    超える時は内訳を示して拒否する。 pyfltr: allow-comment
    """
    _fixed_estimates(monkeypatch, spending, {"thirty": 30.0})
    for launch in ("a", "b", "c"):
        turn = spending.open(_status(), launch=launch, turn="1", model="thirty", role="delegate", session_id=launch)
        spending.end(turn, "finished")
        _write_claude_record(tmp_path, launch, [_NOW - datetime.timedelta(days=1)], untimed_cost=50.0)
    clock.now += datetime.timedelta(seconds=payg_spending.LATE_RESPONSE_SECONDS)
    spending.open(_status(), launch="d", turn="1", model="thirty", role="delegate")
    with pytest.raises(payg_spending.Refused) as refused:
        spending.open(_status(budget=50.0), launch="e", turn="1", model="thirty", role="delegate")
    for part in ("確定額$", "仮計上$30.00", "今回の見込み$30.00", "週予算$50.00"):
        assert part in str(refused.value)


def test_failed_turns_before_output_are_not_estimate_samples(
    spending: payg_spending.Spending, clock: _Clock, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完成条件6: 起動直後に失敗したturnは精算するが、見込み額の標本に入れない。 pyfltr: allow-comment"""
    actuals = iter((4.0, 4.0, 4.0, 0.1, 0.1, 0.1))
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *_args, **_kwargs: {_SUNDAY.date(): next(actuals)})
    for index, outcome in enumerate(("finished",) * 3 + ("failed",) * 3):
        turn = spending.open(
            _status(), launch=f"l{index}", turn="1", model="claude-opus-5-5", role="delegate", session_id=f"l{index}"
        )
        clock.now += datetime.timedelta(minutes=1)
        spending.end(turn, cast(payg_spending.Outcome, outcome))
        spending.settle()
    assert spending.estimate_usd("claude", "claude-opus-5-5", "delegate") == 4.0
    assert spending.reserved_usd("claude", "shared") == 0.0


def test_delegate_leaves_room_for_recent_orchestrator_on_a_different_model(spending, clock, monkeypatch):
    actuals = iter((2.0, 6.0, 4.0))
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *_args, **_kwargs: {_SUNDAY.date(): next(actuals)})
    for session in ("first", "second", "third"):
        turn = spending.open(
            _status(), launch=session, turn="1", model="claude-opus-5-5", role="orchestrate", session_id=session
        )
        clock.now += datetime.timedelta(minutes=1)
        spending.end(turn, "finished")
        spending.settle()
    turn = _open(spending, "claude-sonnet-5-5", "worker")
    assert turn.receipt.request.margin == 6_000_000
    assert spending.reserved_usd("claude", "shared") == turn.receipt.request.estimate / payg_spending.MICRO_USD


def _publish(tmp_path: pathlib.Path, session_id: str, connection: str = "payg") -> pathlib.Path:
    state = tmp_path / "state"
    legacy_registry.publish(
        session_id,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd=str(tmp_path),
        state_root=state,
        claude_connection=connection,
    )
    return session_registry.registry_directory(state) / f"{session_id}.json"


def _confirmed(spending: payg_spending.Spending, clock: _Clock) -> float:
    wallet = payg_spending.topology("claude", "shared", "host-a")
    return spending._confirmed(wallet, payg_budget.week_start_jst(clock.now), "", clock.now)[0] / payg_spending.MICRO_USD


def _judged(spending: payg_spending.Spending, clock: _Clock) -> float:
    """判定に使う合計（確定額と実績）。  pyfltr: allow-comment"""
    wallet = payg_spending.topology("claude", "shared", "host-a")
    confirmed = _confirmed(spending, clock)
    return confirmed + spending._ledger().totals(wallet, _SUNDAY.date())[0] / payg_spending.MICRO_USD


def _usage(tmp_path: pathlib.Path, clock: _Clock) -> float:
    return payg_budget.weekly_payg_spend_usd("claude", now=clock.now, state_root=tmp_path / "state")


@pytest.mark.parametrize("cumulative", [False, True], ids=["itemized", "cost-state"])
@pytest.mark.parametrize("late_bind", [False, True], ids=["bound", "late-bind"])
def test_settled_turns_are_counted_once(
    tmp_path: pathlib.Path,
    spending: payg_spending.Spending,
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    cumulative: bool,
    late_bind: bool,
) -> None:
    """精算済みのturnを持つ週で、判定の合計がusageの推定使用額と一致する。  pyfltr: allow-comment

    時刻のない累計額だけを持つ会話でも、会話IDを結び付ける前に観測した額も、実績と重ねない。
    """
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    untracked = clock.now - datetime.timedelta(minutes=30)
    turn = spending.open(
        _status(budget=1000.0), launch="l", turn="1", model="ten", role="delegate", session_id=None if late_bind else "s"
    )
    _publish(tmp_path, "s")
    moments = [untracked, clock.now + datetime.timedelta(seconds=5)]
    _write_claude_record(tmp_path, "s", moments, untimed_cost=2 * _unit() if cumulative else None)
    clock.now += datetime.timedelta(minutes=1)
    _confirmed(spending, clock)
    if late_bind:
        spending.bind(turn, "s")
    assert _judged(spending, clock) == pytest.approx(_usage(tmp_path, clock)), "実行中"
    spending.end(turn, "finished")
    spending.settle()
    assert _judged(spending, clock) == pytest.approx(_usage(tmp_path, clock)) == pytest.approx(2 * _unit())


@pytest.mark.parametrize("cumulative", ["none", "untimed", "timed"])
def test_subagent_responses_are_counted_once_in_usage_and_in_the_judgement(
    tmp_path: pathlib.Path,
    spending: payg_spending.Spending,
    clock: _Clock,
    monkeypatch: pytest.MonkeyPatch,
    cumulative: str,
) -> None:
    """サブエージェントを使った会話でも、判定の合計がusageの推定使用額と一致する。  pyfltr: allow-comment

    `cost-state`の累計はサブエージェント分を含むため、累計より前の子の応答は重ねず、後の応答は足す。
    """
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    turn = spending.open(_status(budget=1000.0), launch="l", turn="1", model="ten", role="delegate", session_id="s")
    _publish(tmp_path, "s")
    before = clock.now - datetime.timedelta(minutes=30)
    inside, later = (clock.now + datetime.timedelta(seconds=offset) for offset in (5, 20))
    parent = _write_claude_record(tmp_path, "s", [before, inside], untimed_cost=4 * _unit() if cumulative != "none" else None)
    if cumulative == "timed":
        *entries, last = parent.read_text(encoding="utf-8").splitlines()
        stamped = {**json.loads(last), "timestamp": inside.isoformat()}
        parent.write_text("\n".join([*entries, json.dumps(stamped)]), encoding="utf-8")
    (parent.parent / "s" / "subagents").mkdir(parents=True)
    _write_claude_record(tmp_path, "agent-1", [before, inside], name="s/subagents/agent-1")
    clock.now += datetime.timedelta(minutes=1)
    assert _usage(tmp_path, clock) == pytest.approx(4 * _unit()), "親2件と子2件を1回ずつ数える"
    if cumulative != "timed":
        # 時刻のある累計からはturnの分を分けられず、実績を計上しないまま確定額で数える。  pyfltr: allow-comment
        spending.end(turn, "finished")
        spending.settle()
    assert _judged(spending, clock) == pytest.approx(4 * _unit())
    _write_claude_record(tmp_path, "agent-1", [before, inside, later], name="s/subagents/agent-1")
    assert _usage(tmp_path, clock) == pytest.approx(5 * _unit()), "累計より後の子の応答は足す"


def test_uncounted_part_of_a_turn_stays_confirmed(
    tmp_path: pathlib.Path, spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """実績へ未計上の分と、実績だけに含まれるサブエージェント分で、確定額を引きすぎない。  pyfltr: allow-comment"""
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    _publish(tmp_path, "s")
    before = clock.now - datetime.timedelta(minutes=30)
    turn = spending.open(_status(budget=1000.0), launch="l", turn="1", model="ten", role="delegate", session_id="s")
    inside = clock.now + datetime.timedelta(seconds=5)
    parent = _write_claude_record(tmp_path, "s", [before, inside])
    clock.now += datetime.timedelta(minutes=1)
    with monkeypatch.context() as patch:
        patch.setattr(payg_budget, "session_charges_usd", lambda *_a, **_kw: None)
        assert _judged(spending, clock) == pytest.approx(2 * _unit()), "実績を読めない間は確定額に残す"
    (parent.parent / "s" / "subagents").mkdir(parents=True)
    _write_claude_record(tmp_path, "agent-1", [inside, inside, inside], name="s/subagents/agent-1")
    spending.end(turn, "finished")
    spending.settle()
    assert _judged(spending, clock) == pytest.approx(5 * _unit()), "仮計上していない1件と、turnの親1件・子3件"


@pytest.mark.parametrize("loss", ["registry", "record", "broken-line", "connection"])
def test_confirmed_spend_is_kept_when_a_session_becomes_unreadable(
    tmp_path: pathlib.Path, spending: payg_spending.Spending, clock: _Clock, loss: str
) -> None:
    entry = _publish(tmp_path, "s")
    _publish(tmp_path, "other")
    record = _write_claude_record(tmp_path, "s", [clock.now, clock.now])
    (record.parent / "s" / "subagents").mkdir(parents=True)
    _write_claude_record(tmp_path, "agent-1", [clock.now], name="s/subagents/agent-1")
    _write_claude_record(tmp_path, "other", [clock.now])
    assert _confirmed(spending, clock) == pytest.approx(4 * _unit())
    match loss:
        case "registry":
            entry.write_text("{", encoding="utf-8")
        case "record":
            record.unlink()
        case "broken-line":
            record.write_text(record.read_text(encoding="utf-8").splitlines()[0] + "\n{", encoding="utf-8")
        case "connection":
            _publish(tmp_path, "s", "subscription")
    clock.now += datetime.timedelta(minutes=1)
    assert _confirmed(spending, clock) == pytest.approx(4 * _unit())


@pytest.mark.parametrize("readable", [False, True])
def test_confirmed_spend_of_an_older_version_is_replaced_only_by_a_complete_measurement(
    tmp_path: pathlib.Path, spending: payg_spending.Spending, clock: _Clock, readable: bool
) -> None:
    wallet = payg_spending.topology("claude", "shared", "host-a")
    assert spending._ledger().register(wallet, approved=True)
    old = payg_wallet.Policy(
        week=_SUNDAY.date(), revision=1, budget=None, other_confirmed=90 * payg_spending.MICRO_USD, valid_until=0.0
    )
    assert spending._ledger().record_policy(wallet, old)
    _publish(tmp_path, "s")
    broken = _publish(tmp_path, "broken")
    _write_claude_record(tmp_path, "s", [clock.now])
    _write_claude_record(tmp_path, "broken", [clock.now])
    if not readable:
        broken.write_text("{", encoding="utf-8")
    expected = 2 * _unit() if readable else 90.0
    assert _confirmed(spending, clock) == pytest.approx(expected)
    assert _confirmed(spending, clock) == pytest.approx(expected)


def test_an_earlier_measurement_does_not_lower_a_later_one(
    spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """先に測り始めた低い値が後から書かれても、後で測った値を下げない。次の実測では下げられる。  pyfltr: allow-comment"""
    amounts = [20.0, 5.0]

    def spend(*_args: object, untracked: payg_budget.UntrackedSpend, **_kwargs: object) -> float:
        if len(amounts) == 2:
            later = amounts.pop(0)
            nested.append(later)
            assert _confirmed(spending, clock) == later
            amount = amounts[0]
        else:
            amount = nested[0]
        untracked.groups.append(payg_budget.SessionSpend(("s",), amount, True))
        untracked.complete = True
        return amount

    nested: list[float] = []
    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", spend)
    assert _confirmed(spending, clock) == 20.0
    nested[0] = 5.0
    assert _confirmed(spending, clock) == 5.0


def test_confirmed_spend_starts_again_in_the_next_week(
    tmp_path: pathlib.Path, spending: payg_spending.Spending, clock: _Clock
) -> None:
    _publish(tmp_path, "s")
    _write_claude_record(tmp_path, "s", [clock.now])
    assert _confirmed(spending, clock) == pytest.approx(_unit())
    clock.now += datetime.timedelta(days=7)
    assert _confirmed(spending, clock) == 0.0


def test_turn_without_a_recorded_end_stops_at_the_next_turn(
    tmp_path: pathlib.Path, spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    _publish(tmp_path, "s")
    moments: list[datetime.datetime] = []
    for name in ("1", "2"):
        spending.open(_status(budget=1000.0), launch="s", turn=name, model="ten", role="delegate", session_id="s")
        moments.append(clock.now + datetime.timedelta(seconds=5))
        _write_claude_record(tmp_path, "s", moments)
        clock.now += datetime.timedelta(minutes=1)
        assert _judged(spending, clock) == pytest.approx(len(moments) * _unit())
    spending.settle()
    assert _judged(spending, clock) == pytest.approx(2 * _unit())
    assert spending.reserved_usd("claude", "shared") == pytest.approx(10.0 - _unit()), "次のturnが始まった方は精算する"


def test_start_is_allowed_while_the_shown_room_covers_the_estimate(
    tmp_path: pathlib.Path, spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    _publish(tmp_path, "s")
    turn = spending.open(_status(budget=1000.0), launch="s", turn="1", model="ten", role="delegate", session_id="s")
    _write_claude_record(tmp_path, "s", [clock.now + datetime.timedelta(seconds=5)], untimed_cost=_unit())
    clock.now += datetime.timedelta(minutes=1)
    spending.end(turn, "finished")
    used = _usage(tmp_path, clock)
    status = dataclasses.replace(_status(budget=used + 10.0), used_usd=used)
    assert spending.fits(status, "ten", "delegate")
    _open(spending, "ten", "fits", budget=used + 10.0)
    assert not spending.fits(status, "ten", "delegate")


@pytest.mark.parametrize(
    ("engine", "used", "exhausted"),
    [("codex", 84.0, False), ("codex", 86.0, True), ("codex", 96.0, True), ("claude", 74.0, False), ("claude", 76.0, True)],
    ids=["次のturnが収まる", "収まらない", "余裕に届いた", "取り置きも収まる", "取り置きが収まらない"],
)
def test_budget_is_exhausted_when_the_next_turn_no_longer_fits(
    spending: payg_spending.Spending, monkeypatch: pytest.MonkeyPatch, engine: str, used: float, exhausted: bool
) -> None:
    monkeypatch.setattr(spending, "estimate_usd", lambda *_: 10.0)
    status = dataclasses.replace(_status(budget=100.0), engine=engine, used_usd=used, margin_usd=5.0, reserved_usd=50.0)
    assert spending.exhausted(status) is exhausted
