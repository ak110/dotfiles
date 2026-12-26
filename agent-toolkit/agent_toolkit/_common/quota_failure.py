from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from typing import Final, Literal, NotRequired, TypedDict, cast

from agent_toolkit._common import display_time

USAGE_LIMIT: Final = "usage_limit"
CREDIT_SHORTAGE: Final = "api_credits"
AUTHENTICATION: Final = "authentication"
CODEX_UNAUTHORIZED = "unauthorized"
_AUTHENTICATION_STATUS = frozenset({401, 403})
_AUTHENTICATION_MARKERS = ("authentication_error", "invalid_api_key", "not logged in")
_AUTHENTICATION_REASON_MARKERS = (*_AUTHENTICATION_MARKERS, "unauthorized")
REASONS = frozenset({USAGE_LIMIT, CREDIT_SHORTAGE, AUTHENTICATION})

JOURNAL_KEY: Final = "quota_failure"
CONNECTION_DETAILS_KEY = "connectionDetails"

CREDIT_SHORTAGE_MARKERS = (
    "credit balance is too low",
    "credit balance too low",
    "billing_error",
    "insufficient credits",
)
_USAGE_LIMIT_PATTERN = re.compile(r"usage ?limit|usage_limit|hit your (?:[a-z-]+ )?limit|out of usage credits")
"""一時的な流量制限の429（`rate_limit_error`など）はこの印を持たないため、利用上限と分類しない。
pyfltr: allow-comment(判断の理由)
"""


type FailureKind = Literal["usage_limit", "api_credits"]
type ConnectionReason = FailureKind | Literal["authentication"]


class PublicConnection(TypedDict):
    reason: ConnectionReason
    waits: bool
    limit_type: NotRequired[str]
    resets_at: NotRequired[str]
    api_error_status: NotRequired[int]


class PublicFailure(TypedDict):
    kind: FailureKind
    waits: bool
    limit_type: NotRequired[str]
    resets_at: NotRequired[str]
    engine: NotRequired[str]
    connections: NotRequired[dict[str, PublicConnection]]


class Authentication(TypedDict):
    kind: Literal["authentication"]


class StatusField(TypedDict):
    quota_failure: NotRequired[PublicFailure | Authentication]


@dataclasses.dataclass(frozen=True)
class Connection:
    reason: ConnectionReason
    waits: bool = False
    limit_type: str | None = None
    resets_at: str | None = None
    api_error_status: int | None = None

    def public(self) -> PublicConnection:
        value: PublicConnection = {"reason": self.reason, "waits": self.waits}
        if self.limit_type is not None:
            value["limit_type"] = self.limit_type
        if self.resets_at is not None:
            value["resets_at"] = self.resets_at
        if self.api_error_status is not None:
            value["api_error_status"] = self.api_error_status
        return value


@dataclasses.dataclass(frozen=True)
class Failure:
    kind: FailureKind
    waits: bool = False
    limit_type: str | None = None
    resets_at: str | None = None
    connections: Mapping[str, Connection] = dataclasses.field(default_factory=dict)
    engine: str | None = None

    def public(self) -> PublicFailure:
        value: PublicFailure = {"kind": self.kind, "waits": self.waits}
        if self.engine is not None:
            value["engine"] = self.engine
        if self.limit_type is not None:
            value["limit_type"] = self.limit_type
        if self.resets_at is not None:
            value["resets_at"] = self.resets_at
        if self.connections:
            value["connections"] = {name: item.public() for name, item in self.connections.items()}
        return value

    def retry_at(self, now: float, default_seconds: float) -> float:
        def until(stamp: str | None) -> float:
            value = _epoch(stamp)
            return value if value is not None and value > now else now + default_seconds

        items = self._limiting()
        if not items:
            return until(self.resets_at)
        return min(until(item.resets_at) for item in items)

    def resets(self) -> float | None:
        items = self._limiting()
        stamps = [_epoch(item.resets_at) for item in items] if items else [_epoch(self.resets_at)]
        return min((stamp for stamp in stamps if stamp is not None), default=None)

    def _limiting(self) -> list[Connection]:
        items = [item for item in self.connections.values() if item.reason in (USAGE_LIMIT, CREDIT_SHORTAGE)]
        if self.waits:
            items = [item for item in items if item.waits]
        return items


def classify(error: object, *, engine: str | None = None) -> Failure | None:
    if not isinstance(error, Mapping):
        return None
    details = error.get(CONNECTION_DETAILS_KEY)
    if isinstance(details, Mapping) and details:
        connections = {str(name): item for name, raw in details.items() if (item := _detail(raw)) is not None}
        return _combine(connections, engine)
    failures = error.get("connectionFailures")
    if isinstance(failures, Mapping) and failures:
        cause = _single(error.get("cause"))
        connections = {}
        for name, text in failures.items():
            reason = _text_reason(str(text))
            if reason is None:
                continue
            same = cause if cause is not None and cause.kind == reason else None
            connections[str(name)] = Connection(
                reason,
                limit_type=same.limit_type if same is not None else None,
                resets_at=same.resets_at if same is not None else None,
                api_error_status=_status_in_text(str(text)),
            )
        if connections:
            return _combine(connections, engine)
        return dataclasses.replace(cause, engine=engine) if cause is not None else None
    single = _single(error)
    return dataclasses.replace(single, engine=engine) if single is not None else None


def authentication(error: object) -> bool:
    if not isinstance(error, Mapping):
        return False
    info = error.get("codexErrorInfo")
    details = error.get(CONNECTION_DETAILS_KEY)
    return (
        error.get("apiErrorStatus") in _AUTHENTICATION_STATUS
        or info == CODEX_UNAUTHORIZED
        or any(
            isinstance(item, Mapping) and item.get("httpStatusCode") in _AUTHENTICATION_STATUS
            for item in (info.values() if isinstance(info, Mapping) else ())
        )
        or any(
            isinstance(item, Mapping) and item.get("reason") == AUTHENTICATION
            for item in (details.values() if isinstance(details, Mapping) else ())
        )
        or any(marker in str(error).casefold() for marker in _AUTHENTICATION_MARKERS)
        or authentication(error.get("cause"))
    )


def public_judgement(error: object, engine: str | None = None) -> PublicFailure | Authentication | None:
    if (failure := classify(error, engine=engine)) is not None:
        return failure.public()
    return {"kind": AUTHENTICATION} if authentication(error) else None


def authentication_reason(reason: str) -> bool:
    """HTTP 401・403は理由の全体が一致する時だけとし、文中の数字には当てない。 pyfltr: allow-comment(判断の理由)"""
    stripped = reason.strip()
    if stripped in {"401", "403"}:
        return True
    lowered = stripped.casefold()
    return any(marker in lowered for marker in _AUTHENTICATION_REASON_MARKERS)


def is_authentication(value: object) -> bool:
    return isinstance(value, Mapping) and value.get("kind") == AUTHENTICATION


def status_field(status: str | None, error: object, engine: str | None) -> StatusField:
    """失敗で終わったセッションの判定を、結果の回収の後も`atk agents show`で照会できるよう状態の行へ載せる欄。

    process-loopのスーパーバイザーが本文を読まずに判定できるよう、本文を含まない判定だけを残す（`status_rows.py`が使う）。
    pyfltr: allow-comment(判断の理由)
    """
    if status != "failed":
        return {}
    judgement = public_judgement(error, engine)
    return {JOURNAL_KEY: judgement} if judgement is not None else {}


def from_public(value: object) -> Failure | None:
    if not isinstance(value, Mapping) or value.get("kind") not in (USAGE_LIMIT, CREDIT_SHORTAGE):
        return None
    raw = value.get("connections")
    connections = (
        {str(name): item for name, entry in raw.items() if (item := _public_connection(entry)) is not None}
        if isinstance(raw, Mapping)
        else {}
    )
    return Failure(
        cast(FailureKind, str(value["kind"])),
        value.get("waits") is True,
        _text(value.get("limit_type")),
        _text(value.get("resets_at")),
        connections,
        _text(value.get("engine")),
    )


def _combine(connections: Mapping[str, Connection], engine: str | None) -> Failure | None:
    quota = [item for item in connections.values() if item.reason in (USAGE_LIMIT, CREDIT_SHORTAGE)]
    if not quota:
        return None
    waiting = [item for item in quota if item.waits]
    limits = [item for item in quota if item.reason == USAGE_LIMIT]
    representative = waiting or limits
    resets = [(epoch, item.resets_at) for item in representative if (epoch := _epoch(item.resets_at)) is not None]
    return Failure(
        USAGE_LIMIT if limits else CREDIT_SHORTAGE,
        bool(waiting),
        next((item.limit_type for item in representative if item.limit_type), None),
        min(resets, key=lambda reset: reset[0])[1] if resets else None,
        dict(connections),
        engine,
    )


def _single(node: object) -> Failure | None:
    if not isinstance(node, Mapping):
        return None
    window = node.get("usageLimit")
    if isinstance(window, Mapping):
        return Failure(USAGE_LIMIT, limit_type=_text(window.get("type")), resets_at=_text(window.get("resetsAt")))
    if node.get("codexErrorInfo") == "usageLimitExceeded":
        return Failure(USAGE_LIMIT)
    message = str(node.get("message") or "")
    status = node.get("apiErrorStatus")
    if status in (429, None) and _USAGE_LIMIT_PATTERN.search(message.casefold()):
        return Failure(USAGE_LIMIT)
    if status in (400, None) and _credit_shortage(message):
        return Failure(CREDIT_SHORTAGE)
    return _single(node.get("cause"))


def _text_reason(text: str) -> FailureKind | None:
    folded = text.casefold()
    if _credit_shortage(folded):
        return CREDIT_SHORTAGE
    if _USAGE_LIMIT_PATTERN.search(folded):
        return USAGE_LIMIT
    return None


def _credit_shortage(text: str) -> bool:
    folded = text.casefold()
    return any(marker in folded for marker in CREDIT_SHORTAGE_MARKERS)


def _status_in_text(text: str) -> int | None:
    match = re.search(r"['\"]apiErrorStatus['\"]\s*:\s*(\d{3})", text)
    return int(match.group(1)) if match else None


def _detail(raw: object) -> Connection | None:
    if not isinstance(raw, Mapping) or raw.get("reason") not in REASONS:
        return None
    status = raw.get("apiErrorStatus")
    return Connection(
        cast(ConnectionReason, str(raw["reason"])),
        raw.get("waits") is True,
        _text(raw.get("limitType")),
        _text(raw.get("resetsAt")),
        status if isinstance(status, int) and not isinstance(status, bool) else None,
    )


def _public_connection(raw: object) -> Connection | None:
    if not isinstance(raw, Mapping) or raw.get("reason") not in REASONS:
        return None
    status = raw.get("api_error_status")
    return Connection(
        cast(ConnectionReason, str(raw["reason"])),
        raw.get("waits") is True,
        _text(raw.get("limit_type")),
        _text(raw.get("resets_at")),
        status if isinstance(status, int) and not isinstance(status, bool) else None,
    )


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _epoch(stamp: str | None) -> float | None:
    parsed = display_time.parse_aware(stamp)
    return None if parsed is None else parsed.timestamp()
