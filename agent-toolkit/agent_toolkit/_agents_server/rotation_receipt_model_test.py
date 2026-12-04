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
    stash: int | None = None
    """取り出した原本を置く所有者別の退避先。旧設計（`private-stash`）だけが使う。  pyfltr: allow-comment"""
    reading: tuple[int, bool] | None = None
    """待ち行列を読んだ待機の所有者と、案内を記録済みか。停止すると消える。  pyfltr: allow-comment"""
    journals: frozenset[int] = frozenset()
    announcements: tuple[int, ...] = (0, 0, 0)
    lost: bool = False


def _seen(state: State, owner: int) -> bool:
    """待機が案内済みと見る記録。自分の記録と、移譲前の経路（最初の所有者）の記録。  pyfltr: allow-comment"""
    return bool(state.journals & {owner, 0})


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
    owner = state.transfers
    if name == "read" and state.reading is None:
        if defect == "private-stash":
            if state.queued:
                return replace(state, queued=False, stash=owner, reading=(owner, False)), "read"
            if state.stash == owner:
                return replace(state, reading=(owner, False)), "read"
            return state, "not-applicable"
        if not state.queued:
            return state, "not-applicable"
        if _seen(state, owner) and defect != "re-announce":
            return replace(state, queued=False), "discarded"
        return replace(state, reading=(owner, False)), "read"
    if name == "record" and state.reading is not None and not state.reading[1]:
        reader = state.reading[0]
        announcements = tuple(count + (index == reader) for index, count in enumerate(state.announcements))
        answer = "announced" if reader == owner else "announced-by-predecessor"
        return replace(state, journals=state.journals | {reader}, announcements=announcements, reading=(reader, True)), answer
    if name == "delete" and state.reading is not None:
        if not state.reading[1] and defect != "delete-before-journal":
            return state, "blocked"
        return replace(state, queued=False, stash=None, reading=None), "deleted"
    if name == "stop" and state.reading is not None:
        return replace(state, reading=None), "stopped"
    if name == "lose-output" and any(state.announcements) and not state.lost:
        return replace(state, lost=True, journals=frozenset() if defect == "drop-journal" else state.journals), "lost"
    if name == "read-journal" and state.lost:
        return state, "recovered" if state.journals else "missing"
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
    ("read",),
    ("record",),
    ("delete",),
    ("stop",),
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
    if any(count > 1 for count in new.announcements):
        return "once"
    if any(count and index not in new.journals for index, count in enumerate(new.announcements)):
        return "recoverable"
    reachable = new.queued or new.stash == new.transfers or new.reading is not None
    if new.published and not new.journals and not reachable:
        return "stranded"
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
            if operation[0] in {"read", "record", "delete", "stop", "lose-output", "read-journal"}:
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
        (2, "read", "read"),
        (2, "read", "discarded"),
        (2, "record", "announced"),
        (1, "record", "announced-by-predecessor"),
        (2, "delete", "deleted"),
        (2, "delete", "blocked"),
        (2, "stop", "stopped"),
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
        ("delete-before-journal", "stranded"),
        ("private-stash", "stranded"),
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
