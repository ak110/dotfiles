from __future__ import annotations

import itertools

import pytest

from agent_toolkit._atk import claude_connection, claude_connection_plan
from agent_toolkit._atk.claude_connection_plan import Block, Fail, HandOff, Move, Situation, Stay, Wait
from agent_toolkit._common.claude_usage_limit import UsageLimitState
from agent_toolkit._testing import limit_policies

_NOW = 1_800_000_000.0
_WEEK = UsageLimitState("rejected", "seven_day", int(_NOW) + 3 * 86400)
_KINDS: tuple[claude_connection.ConnectionKind, ...] = ("credits", "subscription", "payg")


def _failed(kind: str, *, ago: float = 0.0) -> Block:
    if kind == "subscription":
        limit = UsageLimitState("rejected", "seven_day", int(_NOW) - 60) if ago else _WEEK
        return claude_connection_plan.refused(kind, "usage_limit", _NOW - ago, limit=limit)
    return claude_connection_plan.refused(kind, "api_credits", _NOW - ago)


def _decide(
    current: str,
    blocks: dict[str, Block],
    *,
    order: tuple[claude_connection.ConnectionKind, ...] = _KINDS,
    fits: bool = True,
    other: bool = False,
    held: bool = False,
    started: bool = False,
) -> claude_connection_plan.Decision:
    connections = tuple(claude_connection.Connection(kind) for kind in order)
    situation = Situation(
        current,
        connections,
        blocks,
        _NOW,
        payg_fits=lambda: fits,
        other_candidate=lambda: other,
        subscription_held=lambda: held,
        started=started,
    )
    return claude_connection_plan.decide(situation)


def _name(decision: claude_connection_plan.Decision) -> str:
    return decision.connection.kind if isinstance(decision, Move) else type(decision).__name__


@pytest.mark.parametrize(
    ("current", "failed", "fits", "other", "expected"),
    [
        ("credits", "", True, True, "Stay"),
        ("credits", "credits", True, True, "subscription"),
        ("credits", "credits subscription", True, True, "payg"),
        ("credits", "credits subscription", False, True, "Wait"),
        ("subscription", "subscription", True, True, "credits"),
        ("subscription", "credits subscription", True, True, "payg"),
        ("subscription", "credits subscription payg", True, True, "Wait"),
        ("payg", "credits subscription", True, True, "Stay"),
        ("payg", "credits subscription payg", True, True, "Wait"),
        ("payg", "payg", True, True, "credits"),
    ],
)
def test_next_connection_without_a_saved_policy(current: str, failed: str, fits: bool, other: bool, expected: str) -> None:
    assert _name(_decide(current, {kind: _failed(kind) for kind in failed.split()}, fits=fits, other=other)) == expected


@pytest.mark.parametrize("policy", [None, ("always", None), ("never", "connection"), ("never", "candidate")])
def test_every_state_starts_only_on_a_usable_connection(
    monkeypatch: pytest.MonkeyPatch, policy: tuple[str, str | None] | None
) -> None:
    if policy is not None:
        limit_policies.use(monkeypatch, "claude", wait=policy[0], continue_with=policy[1])
    orders = [order for size in (1, 2, 3) for order in itertools.combinations(_KINDS, size)]
    conditions_of = itertools.product(("open", "failed", "ended"), repeat=3)
    flags = itertools.product((False, True), repeat=4)
    seen: set[str] = set()
    for (order, current, conditions), (fits, other, held, started) in itertools.product(
        itertools.product(orders, _KINDS, conditions_of), flags
    ):
        blocks: dict[str, Block] = {
            kind: _failed(kind, ago=7200.0 if condition == "ended" else 0.0)
            for kind, condition in zip(_KINDS, conditions, strict=True)
            if condition != "open"
        }
        case = (order, current, conditions, fits, other, held, started)
        decision = _decide(current, blocks, order=order, fits=fits, other=other, held=held, started=started)
        seen.add(type(decision).__name__)
        blocked = {kind for kind, condition in zip(_KINDS, conditions, strict=True) if condition == "failed"}
        used = current if isinstance(decision, Stay) else decision.connection.kind if isinstance(decision, Move) else None
        assert used is None or used not in blocked, f"使えないと分かっている接続で始めた: {case}"
        if isinstance(decision, Move):
            assert decision.connection.kind in order and decision.connection.kind != current, case
            assert decision.connection.kind != "payg" or fits, f"週予算に収まらない従量課金で始めた: {case}"
        returns = "subscription" in order and conditions[1] == "ended" and current == "payg"
        assert not (returns and used == "payg"), f"枠が戻った後も従量課金を続けた: {case}"
        if isinstance(decision, Wait):
            assert decision.kind in blocked and decision.block.retry_at is not None and decision.block.retry_at > _NOW, case
        if isinstance(decision, HandOff):
            assert other and policy is not None and policy[0] == "never", case
        if isinstance(decision, Fail):
            free = {kind for kind in order if kind not in blocked and kind != current and (kind != "payg" or fits)}
            kept = {"subscription"} if held and current == "credits" and not started else set()
            assert current in blocked and not free - {"payg"} - kept, f"使える接続があるのに失敗にした: {case}"
    expected = {"Stay", "Move", "Wait", "Fail"} | ({"HandOff"} if policy is not None and policy[0] == "never" else set())
    assert seen == expected


def test_next_try_is_decided_by_the_reason() -> None:
    unobservable = UsageLimitState("rejected", "seven_day_overage_included", None)
    cases: dict[tuple[str, claude_connection_plan.Reason, UsageLimitState | None], int | None] = {
        ("subscription", "usage_limit", _WEEK): 3 * 86400,
        ("subscription", "usage_limit", unobservable): 1800,
        ("credits", "api_credits", None): 3600,
        ("payg", "api_credits", None): 1800,
        ("payg", "payg_budget", None): 300,
        ("credits", "authentication", None): None,
    }
    for (kind, reason, limit), seconds in cases.items():
        block = claude_connection_plan.refused(kind, reason, _NOW, limit=limit, text="応答の本文")
        assert block.retry_at == (None if seconds is None else _NOW + seconds), (kind, reason)
        saved = block.saved()
        assert "応答の本文" not in str(saved)
        restored = Block.restored(saved)
        assert (restored.reason, restored.retry_at, restored.limit) == (block.reason, block.retry_at, block.limit)


@pytest.mark.parametrize(
    ("order", "held", "other", "fits"),
    [
        (("credits", "subscription"), True, False, False),
        (("credits", "subscription", "payg"), True, True, True),
        (("credits", "subscription", "payg"), True, False, False),
        (("credits", "subscription"), False, False, False),
    ],
)
def test_fail_records_when_subscription_was_held_by_weekly_guard(
    order: tuple[claude_connection.ConnectionKind, ...], held: bool, other: bool, fits: bool
) -> None:
    blocks = {"credits": _failed("credits")}
    if not held:
        blocks["subscription"] = claude_connection_plan.refused("subscription", "authentication", _NOW)
    decision = _decide("credits", blocks, order=order, fits=fits, other=other, held=held, started=False)
    assert isinstance(decision, Fail)
    assert (claude_connection_plan.SUBSCRIPTION_HELD_DIAGNOSTIC in decision.diagnostics) is held
