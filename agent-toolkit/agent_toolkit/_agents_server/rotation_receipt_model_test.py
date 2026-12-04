from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace

import pytest

_OWNERS = ("launcher", "first-owner", "second-owner")
_ACTORS = (*_OWNERS, "legitimate-successor", "unrelated")
_RESERVATIONS = ("candidate-a", "candidate-b")


@dataclass(frozen=True)
class State:
    transfers: int = 0
    reserved: tuple[str, ...] = ()
    reservations: int = 0
    ended: bool = False
    notified: bool = False
    stored: bool = False
    cancelled: bool = False
    commits: int = 0
    pending_reply: str = ""
    lost: bool = False
    deliveries: int = 0


def _step(state: State, operation: tuple[str, ...], defect: str) -> tuple[State, str]:
    name, *args = operation
    if name == "transfer" and state.transfers < 2:
        return replace(state, transfers=state.transfers + 1), "transferred"
    if name == "inspect":
        return state, "inspected"
    if name == "reserve":
        actor, candidate = args
        owner = _OWNERS[0 if defect == "physical-owner-only" else state.transfers]
        if actor != owner and actor != "legitimate-successor":
            return state, "denied"
        if state.reserved and not (defect == "replace-reservation" and state.reserved != (candidate,)):
            return state, "already-reserved"
        return replace(state, reserved=(candidate,), reservations=state.reservations + 1), "reserved"
    if name == "complete" and not state.ended:
        return replace(state, ended=True), "ended"
    if name == "publish" and state.ended and not state.stored:
        return replace(state, stored=True), "saved"
    if name == "notify" and not state.notified:
        return replace(state, notified=True), "notified"
    if name == "observe":
        return state, "ended" if state.ended else "running"
    if name == "read-unavailable" and state.ended:
        return state, "unavailable"
    if name == "cancel" and state.commits == 0 and not state.cancelled:
        return replace(state, cancelled=True), "cancelled"
    if name in {"collect", "recover"} and state.stored:
        repeat_commit = defect == "double-after-cancel" and state.cancelled and state.commits == 1 and name == "recover"
        if state.commits == 0 or repeat_commit:
            return replace(state, commits=state.commits + 1, pending_reply=name), "accepted"
        duplicate = defect == "duplicate-delivery" and name == "recover" and state.cancelled
        return replace(state, pending_reply=name if not state.deliveries or duplicate else ""), "replayed"
    if name == "lose-reply" and state.pending_reply and not state.lost:
        return replace(state, lost=True, pending_reply="", stored=defect != "lost-after-commit"), "lost"
    if name == "deliver" and state.pending_reply == args[0]:
        return replace(state, pending_reply="", deliveries=state.deliveries + 1), "delivered"
    return state, "not-applicable"


_OPERATIONS = (
    ("transfer",),
    ("inspect",),
    *(("reserve", actor, candidate) for actor in _ACTORS for candidate in _RESERVATIONS),
    ("complete",),
    ("publish",),
    ("notify",),
    ("observe",),
    ("read-unavailable",),
    ("cancel",),
    ("collect",),
    ("lose-reply",),
    ("recover",),
    ("deliver", "collect"),
    ("deliver", "recover"),
)


def _contract(state: State, operation: tuple[str, ...], new: State, answer: str) -> str | None:
    if operation[0] == "reserve":
        actual_owner = _OWNERS[state.transfers]
        lawful = {actual_owner, "legitimate-successor"}
        if (operation[1] not in lawful) != (answer == "denied"):
            return "owner"
        if new.reservations > 1 or (state.reserved and state.reserved != new.reserved):
            return "one-successor"
    if operation[0] == "observe" and state.ended and answer == "running":
        return "terminal-status"
    if operation[0] in {"inspect", "observe"} and state != new:
        return "read-only"
    if new.commits > 1:
        return "once"
    if new.commits and not new.stored:
        return "recoverable"
    if new.deliveries > 1:
        return "one-delivery"
    if new.deliveries and not new.commits:
        return "receipt-before-acceptance"
    return None


def _explore(defect: str) -> tuple[int, set[tuple[int, str, str]], tuple[str, tuple[tuple[str, ...], ...]] | None]:
    start = State()
    queue: deque[tuple[State, tuple[tuple[str, ...], ...]]] = deque([(start, ())])
    visited = {start}
    covered: set[tuple[int, str, str]] = set()
    while queue:
        state, trace = queue.popleft()
        for operation in _OPERATIONS:
            new, answer = _step(state, operation, defect)
            if error := _contract(state, operation, new, answer):
                return len(visited), covered, (error, (*trace, operation))
            key = operation[1] if operation[0] == "reserve" else operation[0]
            covered.add((state.transfers, key, answer))
            if operation[0] == "inspect":
                covered.add((state.transfers, "reserved-inspect" if state.reserved else "empty-inspect", answer))
            if operation[0] == "reserve" and len(new.reserved) == 1:
                covered.add((state.transfers, new.reserved[0], answer))
            if state.reserved and operation == ("transfer",) and answer == "transferred":
                covered.add((state.transfers, "transfer-after-reserve", answer))
            if state.notified and operation == ("observe",):
                covered.add((state.transfers, "observe-with-notice", answer))
            if state.cancelled and operation == ("recover",) and answer == "replayed":
                covered.add((state.transfers, "after-cancel", "replayed"))
            if state.deliveries and operation == ("recover",) and answer == "replayed":
                covered.add((state.transfers, "previously-received", "replayed"))
            if state.lost and operation == ("recover",) and answer == "replayed":
                covered.add((state.transfers, "after-loss", "replayed"))
            if operation[0] == "deliver":
                covered.add((state.transfers, operation[1] + "-route", answer))
            if state.ended and not state.stored and answer == "unavailable":
                covered.add((state.transfers, "unpublished", "unavailable"))
            if new not in visited:
                visited.add(new)
                queue.append((new, (*trace, operation)))
    return len(visited), covered, None


def test_ownership_and_receipt_model() -> None:
    states, reached, counterexample = _explore("")
    print(f"共通モデルの到達状態: {states}")
    assert states > 1 and counterexample is None
    assert {
        (0, "launcher", "reserved"),
        (2, "second-owner", "reserved"),
        (2, "launcher", "denied"),
        (2, "first-owner", "denied"),
        (2, "unrelated", "denied"),
        (2, "legitimate-successor", "reserved"),
        (2, "second-owner", "already-reserved"),
        (2, "empty-inspect", "inspected"),
        (2, "reserved-inspect", "inspected"),
        (2, "candidate-a", "already-reserved"),
        (2, "candidate-b", "already-reserved"),
        (1, "transfer-after-reserve", "transferred"),
        (2, "observe-with-notice", "ended"),
        (2, "observe-with-notice", "running"),
        (2, "after-cancel", "replayed"),
        (2, "previously-received", "replayed"),
        (2, "unpublished", "unavailable"),
        (2, "cancel", "cancelled"),
        (2, "lose-reply", "lost"),
        (2, "after-loss", "replayed"),
        (2, "deliver", "delivered"),
        (2, "collect-route", "delivered"),
        (2, "recover-route", "delivered"),
    } <= reached


@pytest.mark.parametrize(
    ("defect", "violation"),
    [
        ("physical-owner-only", "owner"),
        ("replace-reservation", "one-successor"),
        ("double-after-cancel", "once"),
        ("duplicate-delivery", "one-delivery"),
        ("lost-after-commit", "recoverable"),
    ],
)
def test_model_rejects_known_regression(defect: str, violation: str) -> None:
    _, _, counterexample = _explore(defect)
    assert counterexample is not None and counterexample[0] == violation
    print(f"負の対照 {defect}: {counterexample}")


def test_two_transfers_replace_both_previous_owners() -> None:
    one, _ = _step(State(), ("transfer",), "")
    two, _ = _step(one, ("transfer",), "")
    first_candidate = ("reserve", "first-owner", "candidate-a")
    current_candidate = ("reserve", "second-owner", "candidate-b")
    assert _step(one, first_candidate, "")[1] == "reserved"
    assert _step(two, first_candidate, "") == (two, "denied")
    current, answer = _step(two, current_candidate, "")
    assert answer == "reserved" and current.reserved == ("candidate-b",)
    old_route, old_answer = _step(two, current_candidate, "physical-owner-only")
    assert _contract(two, current_candidate, old_route, old_answer) == "owner"
