"""引き取り・後任予約・待機の案内の有界モデル。  pyfltr: allow-comment

案内の保証は「失わない（at-least-once）」である。
全宛先を通じて、公開した結果を現在の所有者へ1回以上案内するか、現在の所有者が読める待ち行列に残すことを性質とする。
重複は、出力の後・記録の前に止まった待機がある順序に限って許し、到達した重複の数を別に数えて出力する。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace

import pytest

from agent_toolkit._testing import interleaving_mutants

_OWNERS = ("launcher", "first-owner", "second-owner")
_ACTORS = (*_OWNERS, "legitimate-successor", "unrelated")
_RESERVATIONS = ("candidate-a", "candidate-b")
_ORDER = {"": ("print", "record"), "record-before-print": ("record", "print")}
"""ロックの下で所有と記録を確かめてから進む2段の順序。既定は出力してから記録する。  pyfltr: allow-comment"""
_KNOWN_REGRESSIONS = (
    ("physical-owner-only", "owner"),
    ("replace-reservation", "one-successor"),
    ("per-recipient-journal", "once-unless-crashed"),
    ("no-owner-check", "lost"),
    ("unlocked", "once-unless-crashed"),
    ("record-before-print", "lost"),
    ("delete-before-journal", "lost"),
)
"""既知の誤り（負の対照）と、それが破る性質。

pyfltr: allow-comment
"""
_MUTANT = interleaving_mutants.selected(
    "AGENT_TOOLKIT_ROTATION_RECEIPT_INTERLEAVINGS_MUTANT", tuple(defect for defect, _violation in _KNOWN_REGRESSIONS)
)
"""主検査を既知の誤りの版で探索する。内容は`.claude/skills/rotation-receipt-interleavings/SKILL.md`「検査が働く証拠」にある。

pyfltr: allow-comment
"""
_COUNT_LIMIT = 3
"""案内回数を数える上限。停止と再案内を繰り返す順序でも状態を有限に保つ。  pyfltr: allow-comment"""


@dataclass(frozen=True)
class State:
    transfers: int = 0
    reserved: tuple[str, ...] = ()
    reservations: int = 0
    ended: bool = False
    notified: bool = False
    published: bool = False
    queued: bool = False
    journals: frozenset[int] = frozenset()
    """鍵を記録した記録。

    現行はrootごとに1つ（`0`）、旧設計（`per-recipient-journal`）は案内した所有者ごと。  pyfltr: allow-comment
    """
    readings: tuple[tuple[int, int], ...] = ()
    """並行する待機ごとの所有者と確定の段の進み（0は読んだだけ）。

    所有者ごとに1つまで。停止すると消える。  pyfltr: allow-comment
    """
    announcements: tuple[int, ...] = (0, 0, 0)
    """所有者へ案内した回数。所有を失った待機の出力は数えず`misdelivered`へ数える。  pyfltr: allow-comment"""
    misdelivered: int = 0
    crashed_between: bool = False
    """出力の後・記録の前に止まった待機があったか。重複はこの場合に限って許す。  pyfltr: allow-comment"""


def _journal(owner: int, defect: str) -> int:
    return owner if defect == "per-recipient-journal" else 0


def _seen(state: State, owner: int, defect: str) -> bool:
    if defect == "per-recipient-journal":
        # 旧設計は自分の記録と移譲前の経路（最初の所有者）の記録だけを見た。  # pyfltr: allow-comment
        return bool(state.journals & {owner, 0})
    return 0 in state.journals


def _locked(state: State) -> bool:
    """確定の段の途中で、記録のロックを持つ待機がいるか。移譲と他の待機の確定は同じロックを待つ。  pyfltr: allow-comment"""
    return any(progress == 1 for _reader, progress in state.readings)


def _replace_reading(state: State, index: int, reading: tuple[int, int] | None) -> tuple[tuple[int, int], ...]:
    rest = state.readings[:index] + state.readings[index + 1 :]
    return tuple(sorted((*rest, reading))) if reading is not None else rest


def _step(state: State, operation: tuple[str, ...], defect: str) -> tuple[State, str]:
    name, *args = operation
    if name == "transfer" and state.transfers < 2:
        if _locked(state) and defect != "unlocked":
            return state, "blocked"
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
    if name == "read":
        if not state.queued or any(reader == owner for reader, _progress in state.readings):
            return state, "not-applicable"
        if _seen(state, owner, defect):
            return replace(state, queued=False), "discarded"
        return replace(state, readings=_replace_reading(state, len(state.readings), (owner, 0))), "read"
    if name not in {"print", "record", "delete", "stop"} or int(args[0]) >= len(state.readings):
        return state, "not-applicable"
    index = int(args[0])
    reader, progress = state.readings[index]
    order = _ORDER.get(defect, _ORDER[""])
    if name in order:
        if order[progress : progress + 1] != (name,):
            return state, "not-applicable"
        if progress == 0:
            if _locked(state) and defect != "unlocked":
                return state, "waiting"
            if _seen(state, reader, defect):
                return replace(state, readings=_replace_reading(state, index, None)), "settled"
            if reader != owner and defect != "no-owner-check":
                return replace(state, readings=_replace_reading(state, index, None)), "withdrawn"
        if name == "record":
            new = replace(state, journals=state.journals | {_journal(reader, defect)})
        elif reader == owner:
            counts = tuple(min(_COUNT_LIMIT, count + (slot == reader)) for slot, count in enumerate(state.announcements))
            new = replace(state, announcements=counts)
        else:
            new = replace(state, misdelivered=min(_COUNT_LIMIT, state.misdelivered + 1))
        new = replace(new, readings=_replace_reading(state, index, (reader, progress + 1)))
        return new, "recorded" if name == "record" else "announced"
    if name == "delete":
        if progress < 2 and defect != "delete-before-journal":
            return state, "blocked"
        return replace(state, queued=False, readings=_replace_reading(state, index, None)), "deleted"
    between = progress == 1 and order[0] == "print"
    stopped = replace(state, readings=_replace_reading(state, index, None))
    return replace(stopped, crashed_between=state.crashed_between or between), "stopped"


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
    *((name, str(index)) for name in ("print", "record", "delete", "stop") for index in range(2)),
)


def _contract(state: State, operation: tuple[str, ...], new: State, answer: str, defect: str) -> str | None:
    if operation[0] == "reserve":
        actual_owner = _OWNERS[state.transfers]
        lawful = {actual_owner, "legitimate-successor"}
        if (operation[1] not in lawful) != (answer == "denied"):
            return "owner"
        if new.reservations > 1 or (state.reserved and state.reserved != new.reserved):
            return "one-successor"
    if sum(new.announcements) + new.misdelivered > 1 and not new.crashed_between:
        return "once-unless-crashed"
    reachable = new.queued and not _seen(new, new.transfers, defect)
    if new.published and not new.readings and not sum(new.announcements) and not reachable:
        return "lost"
    return None


def _explore(
    defect: str,
) -> tuple[int, set[tuple[int, str, str]], tuple[str, tuple[tuple[str, ...], ...]] | None, dict[int, int]]:
    start = State()
    queue: deque[tuple[State, tuple[tuple[str, ...], ...]]] = deque([(start, ())])
    visited = {start}
    covered: set[tuple[int, str, str]] = set()
    duplicates: dict[int, int] = {}
    while queue:
        state, trace = queue.popleft()
        for operation in _OPERATIONS:
            new, answer = _step(state, operation, defect)
            if error := _contract(state, operation, new, answer, defect):
                return len(visited), covered, (error, (*trace, operation)), duplicates
            key = operation[1] if operation[0] == "reserve" else operation[0]
            if operation[0] == "print" and answer == "waiting":
                covered.add((state.transfers, "concurrent-print", answer))
            covered.add((state.transfers, key, answer))
            if operation[0] == "inspect":
                covered.add((state.transfers, "reserved-inspect" if state.reserved else "empty-inspect", answer))
            if operation[0] == "reserve" and len(new.reserved) == 1:
                covered.add((state.transfers, new.reserved[0], answer))
            if state.reserved and operation == ("transfer",) and answer == "transferred":
                covered.add((state.transfers, "transfer-after-reserve", answer))
            if state.notified and operation == ("observe",):
                covered.add((state.transfers, "observe-with-notice", answer))
            if state.ended and not state.published and answer == "unavailable":
                covered.add((state.transfers, "unpublished", "unavailable"))
            if new not in visited:
                visited.add(new)
                total = sum(new.announcements) + new.misdelivered
                if total > 1:
                    duplicates[total] = duplicates.get(total, 0) + 1
                queue.append((new, (*trace, operation)))
    return len(visited), covered, None, duplicates


def test_ownership_and_announcement_model() -> None:
    if _MUTANT:
        interleaving_mutants.announce(_MUTANT)
    states, reached, counterexample, duplicates = _explore(_MUTANT)
    print(f"共通モデルの到達状態: {states}、重複した案内の状態（案内回数: 状態数）: {duplicates}")
    assert states > 1 and counterexample is None
    assert duplicates, "出力の後・記録の前の停止による重複に到達していない"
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
        (2, "print", "announced"),
        (2, "print", "settled"),
        (1, "concurrent-print", "waiting"),
        (1, "print", "withdrawn"),
        (2, "print", "withdrawn"),
        (1, "transfer", "blocked"),
        (2, "record", "recorded"),
        (2, "delete", "deleted"),
        (2, "delete", "blocked"),
        (2, "stop", "stopped"),
    } <= reached


@pytest.mark.parametrize(("defect", "violation"), _KNOWN_REGRESSIONS)
def test_model_rejects_known_regression(defect: str, violation: str) -> None:
    _, _, counterexample, _ = _explore(defect)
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
    assert _contract(two, current_candidate, old_route, old_answer, "") == "owner"
