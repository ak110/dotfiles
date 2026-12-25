from __future__ import annotations

import dataclasses
import datetime
import json
from collections.abc import Iterable
from typing import Any

from agent_toolkit._common import display_time

REPORT_WINDOWS = {
    "five_hour": ("session", "all"),
    "seven_day": ("weekly_all", "all"),
    "seven_day_opus": ("weekly_scoped", "model:opus"),
    "seven_day_sonnet": ("weekly_scoped", "model:sonnet"),
}
FIVE_HOUR_WINDOW_IDS = ("five_hour", REPORT_WINDOWS["five_hour"][0])
FIVE_HOUR_SECONDS = 5 * 3600
WAIT_LIMIT_TYPES = frozenset(REPORT_WINDOWS)
RECHECK_SECONDS = 300.0
_REJECTED = "rejected"


def report_window(kind: str, scope: str) -> tuple[str, str]:
    if kind in REPORT_WINDOWS:
        return REPORT_WINDOWS[kind]
    if kind in {"session", "weekly_all"}:
        return kind, "all"
    if kind == "weekly_scoped" and scope.startswith("{"):
        try:
            parts = json.loads(scope)
        except ValueError:
            return kind, scope
        model = parts.get("model") if isinstance(parts, dict) else None
        if isinstance(model, dict):
            model = model.get("display_name")
        if isinstance(model, str):
            family = next((part for part in ("opus", "sonnet") if part in model.lower()), "")
            if family:
                return kind, f"model:{family}"
    return kind, scope


@dataclasses.dataclass(frozen=True)
class UsageLimitState:
    status: str
    limit_type: str | None
    resets_at: int | None

    @property
    def is_wait_target(self) -> bool:
        return self.status == _REJECTED and self.limit_type in WAIT_LIMIT_TYPES

    def delay_seconds(self, now: float) -> float:
        if self.resets_at is not None and self.resets_at > now:
            return float(self.resets_at) - now
        return RECHECK_SECONDS

    def resets_at_iso(self) -> str | None:
        if self.resets_at is None:
            return None
        return datetime.datetime.fromtimestamp(self.resets_at).astimezone().isoformat()

    def describe(self) -> str:
        resets = display_time.format_display_time(self.resets_at, unknown="不明（一定間隔で確認する）")
        return f"Claude Codeの利用上限（{self.limit_type}）の解除待ち。解除予定: {resets}"


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return None


def from_info(info: Any) -> UsageLimitState | None:
    if info is None:
        return None
    if isinstance(info, dict):
        status = info.get("status")
        limit_type = info.get("rateLimitType", info.get("rate_limit_type"))
        resets_at = info.get("resetsAt", info.get("resets_at"))
    else:
        status = getattr(info, "status", None)
        limit_type = getattr(info, "rate_limit_type", None)
        resets_at = getattr(info, "resets_at", None)
    if not isinstance(status, str) or not status:
        return None
    return UsageLimitState(status, limit_type if isinstance(limit_type, str) else None, _int_or_none(resets_at))


def from_event(event: Any) -> UsageLimitState | None:
    if isinstance(event, dict):
        if event.get("type") != "rate_limit_event":
            return None
        return from_info(event.get("rate_limit_info"))
    return from_info(getattr(event, "rate_limit_info", None))


def from_stream_lines(lines: Iterable[str]) -> UsageLimitState | None:
    latest: UsageLimitState | None = None
    for line in lines:
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            event = json.loads(text)
        except ValueError:
            continue
        state = from_event(event) if isinstance(event, dict) else None
        if state is not None:
            latest = state
    return latest
