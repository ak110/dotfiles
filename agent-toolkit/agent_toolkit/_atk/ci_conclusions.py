from __future__ import annotations

import enum


class State(enum.StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    HELD = "held"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    RUNNING = "running"
    UNREGISTERED = "unregistered"
    UNKNOWN = "unknown"


_CONCLUSIONS = {
    "success": State.SUCCESS,
    "failure": State.FAILURE,
    "timed_out": State.FAILURE,
    "startup_failure": State.FAILURE,
    "stale": State.FAILURE,
    "action_required": State.HELD,
    "cancelled": State.CANCELLED,
    "skipped": State.SKIPPED,
    "neutral": State.SKIPPED,
}


def conclusion_state(conclusion: object) -> State:
    return _CONCLUSIONS.get(conclusion, State.UNKNOWN) if isinstance(conclusion, str) else State.UNKNOWN
