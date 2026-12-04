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
    published: bool = False
    queued: bool = False
    taking: bool = False
    journaled: bool = False
    announcements: int = 0
    lost: bool = False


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
    if name == "publish" and state.ended and not state.published:
        return replace(state, published=True, queued=True), "saved"
    if name == "notify" and not state.notified:
        return replace(state, notified=True), "notified"
    if name == "observe":
        return state, "ended" if state.ended else "running"
    if name == "read-unavailable" and state.ended and not state.published:
        return state, "unavailable"
    if name == "take" and state.queued:
        return replace(state, queued=False, taking=defect != "take-without-stash"), "taken"
    if name == "announce":
        if state.taking and not state.journaled:
            return replace(state, taking=False, journaled=True, announcements=state.announcements + 1), "announced"
        if state.taking:
            return replace(state, taking=False), "discarded"
        if state.journaled and defect == "re-announce":
            return replace(state, announcements=state.announcements + 1), "announced"
        return state, "blocked"
    if name == "lose-output" and state.announcements and not state.lost:
        return replace(state, lost=True, journaled=state.journaled and defect != "drop-journal"), "lost"
    if name == "read-journal" and state.lost:
        return state, "recovered" if state.journaled else "missing"
    if name == "crash-after-journal" and state.taking and not state.journaled:
        return replace(state, journaled=True, announcements=state.announcements + 1), "journaled"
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
    ("take",),
    ("crash-after-journal",),
    ("announce",),
    ("lose-output",),
    ("read-journal",),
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
    if new.announcements > 1:
        return "once"
    if new.announcements and not new.journaled:
        return "recoverable"
    if new.published and not (new.queued or new.taking or new.journaled):
        return "lost-before-announce"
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
            if operation[0] in {"announce", "read-journal", "lose-output", "take", "crash-after-journal"}:
                covered.add((state.transfers, operation[0], answer))
            if state.ended and not state.published and answer == "unavailable":
                covered.add((state.transfers, "unpublished", "unavailable"))
            if new not in visited:
                visited.add(new)
                queue.append((new, (*trace, operation)))
    return len(visited), covered, None


def test_ownership_and_announcement_model() -> None:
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
        (2, "unpublished", "unavailable"),
        (2, "take", "taken"),
        (2, "announce", "announced"),
        (2, "announce", "discarded"),
        (2, "announce", "blocked"),
        (2, "crash-after-journal", "journaled"),
        (2, "lose-output", "lost"),
        (2, "read-journal", "recovered"),
    } <= reached


@pytest.mark.parametrize(
    ("defect", "violation"),
    [
        ("physical-owner-only", "owner"),
        ("replace-reservation", "one-successor"),
        ("re-announce", "once"),
        ("drop-journal", "recoverable"),
        ("take-without-stash", "lost-before-announce"),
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
