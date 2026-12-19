from __future__ import annotations

import dataclasses
import datetime
import json
import os
import pathlib
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import cast

import pytest

from agent_toolkit._common import model_pricing, payg_budget, payg_spending, session_registry, state_paths, usage_observation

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


def test_tracked_turn_windows_are_excluded_from_confirmed_spend(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    project = tmp_path / "claude" / "projects" / "work"
    project.mkdir(parents=True)
    monkeypatch.setattr(state_paths, "state_dir", lambda: state)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    moments = [_NOW - datetime.timedelta(hours=2), _NOW - datetime.timedelta(hours=1)]
    entries = [
        {
            "type": "assistant",
            "timestamp": moment.isoformat(),
            "message": {"id": f"m{index}", "model": "claude-opus-5-5", "usage": {"input_tokens": 1_000_000}},
        }
        for index, moment in enumerate(moments)
    ]
    path = project / "tracked.jsonl"
    path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")
    os.utime(path, (_NOW.timestamp(), _NOW.timestamp()))
    session_registry.publish(
        "tracked",
        state=session_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd=str(tmp_path),
        state_root=state,
        claude_connection="payg",
    )
    unit = model_pricing.response_price("claude-opus-5-5", {"input_tokens": 1_000_000})
    assert unit is not None
    whole = payg_budget.weekly_payg_spend_usd("claude", now=_NOW, state_root=state)
    window = {"tracked": ((moments[1] - datetime.timedelta(minutes=1), None),)}
    outside = payg_budget.weekly_payg_spend_usd("claude", now=_NOW, state_root=state, excluded_windows=window)
    assert (whole, outside) == pytest.approx((2 * unit, unit))


def test_lower_confirmed_observation_does_not_block_the_rest_of_the_week(
    spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    _open(spending, "ten", "with-peer", peers=80.0)
    clock.now = _NOW + datetime.timedelta(minutes=5)
    _open(spending, "ten", "peer-missing", peers=0.0)
    with pytest.raises(payg_spending.Refused):
        _open(spending, "ten", "still-counted", peers=0.0)


def test_bound_session_is_excluded_from_confirmed_spend(
    spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_estimates(monkeypatch, spending, {"ten": 10.0})
    seen: list[object] = []

    def spend(*_args: object, excluded_windows: object = None, **_kwargs: object) -> float:
        seen.append(excluded_windows)
        return 0.0

    monkeypatch.setattr(payg_budget, "weekly_payg_spend_usd", spend)
    turn = _open(spending, "ten", payg_spending.launch_id())
    spending.bind(turn, "bound-session")
    _open(spending, "ten", "next")
    assert seen[0] == {}
    assert list(cast(dict, seen[1])) == ["bound-session"]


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
    session_registry.publish(
        "s",
        engine="claude",
        cwd=str(tmp_path),
        turn_seq=seq,
        state=session_registry.PublicationState.RESULT_COMPLETED,
        state_root=state,
        session_updated_at=clock.now.isoformat(),
    )
    monkeypatch.setattr(payg_budget, "session_charges_usd", lambda *a, **kw: {_SUNDAY.date(): 0.004} if detail else None)
    restarted = payg_spending.Spending(tmp_path / "wallet", "host-a", clock=clock, state_root=state)
    restarted.settle()
    clock.now += datetime.timedelta(days=7)
    assert restarted.reserved_usd("claude", "shared") == expected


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


def test_turns_settled_before_the_boundary_column_keep_their_window(
    spending: payg_spending.Spending, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """区切りの列を足す前の版で精算した行は、確定額から外す期間を終了の記録までに保つ。 pyfltr: allow-comment"""
    turn = _settled_turn(spending, clock, monkeypatch)
    with usage_observation.allocation_database(spending._root, write=True) as db:
        assert db is not None
        db.execute("UPDATE payg_turn SET actual=0, settled_until=NULL WHERE request=?", (turn.request,))
        (ended_at,) = db.execute("SELECT ended_at FROM payg_turn").fetchone()
        windows = spending._windows(db, "claude", "shared", payg_budget.week_start_jst(clock.now))
    assert windows == {
        "s": ((turn.started_at.astimezone(datetime.UTC), datetime.datetime.fromtimestamp(ended_at, datetime.UTC)),)
    }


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
