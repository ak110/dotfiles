"""Claudeの会話が次に使う接続を、開始・追送・再開・待機のどの場面でも同じ判定で選ぶ。

場面ごとに決めると、ほかの場面に同じ不具合が残り、残高のない接続で始めたり、枠が戻った後も課金を続けたりする。
場面の側は、答えを実行するだけにする。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._atk import claude_connection, usage_limit_policy
from agent_toolkit._common import claude_usage_limit, display_time, quota_failure
from agent_toolkit._common.usage_observation import CREDIT_SHORTAGE_TTL_SECONDS

type Reason = quota_failure.ConnectionReason | Literal["payg_budget"]

CHECK_SECONDS = 300.0
PAYG_FAILED_SECONDS = 1800.0
UNOBSERVABLE_LIMIT_SECONDS = 1800.0

_LIMITED_KINDS = frozenset({"subscription", "inherit"})
_PAYG_PREFIX = "payg:"
SUBSCRIPTION_HELD_DIAGNOSTIC = "subscription: Claudeの週の利用枠の保護により抑止した"


class Detail(TypedDict):
    reason: quota_failure.ConnectionReason
    waits: bool
    apiErrorStatus: NotRequired[int]
    limitType: NotRequired[str | None]
    resetsAt: NotRequired[str | None]


@dataclasses.dataclass(frozen=True)
class Block:
    reason: Reason
    since: float
    retry_at: float | None
    text: str = ""
    limit: claude_usage_limit.UsageLimitState | None = None
    http_status: int | None = None
    postponed: bool = False

    def active(self, now: float) -> bool:
        return self.retry_at is None or now < self.retry_at

    @property
    def waits(self) -> bool:
        return self.reason == "usage_limit" and self.limit is not None

    def detail(self) -> Detail | None:
        if self.reason == "payg_budget":
            return None
        detail: Detail = {"reason": self.reason, "waits": self.waits and self.limit is not None and self.limit.is_wait_target}
        if self.http_status is not None:
            detail["apiErrorStatus"] = self.http_status
        if self.reason == "usage_limit" and self.limit is not None:
            detail["limitType"] = self.limit.limit_type
            detail["resetsAt"] = self.limit.resets_at_iso()
        return detail

    def saved(self) -> dict[str, Any]:
        """失敗の本文は、秘匿値を含みうるため保存しない。 pyfltr: allow-comment(判断の理由)"""
        return {**dataclasses.asdict(self), "text": ""}

    @classmethod
    def restored(cls, saved: Mapping[str, Any]) -> Block:
        fields: dict[str, Any] = dict(saved)
        if (limit := fields["limit"]) is not None:
            fields["limit"] = claude_usage_limit.UsageLimitState(**limit)
        return cls(**fields)


type Blocks = Mapping[str, Block]

_REASON_TEXT: dict[Reason, str] = {
    "usage_limit": "利用上限",
    "api_credits": "APIの残高不足か利用上限",
    "authentication": "認証の失敗",
    "payg_budget": "週予算の不足",
}


def describe(blocks: Blocks, now: float) -> str:
    def next_try(block: Block) -> str:
        if block.retry_at is None:
            return "この会話では試さない"
        return f"次に試す時刻 {display_time.format_display_time(max(now, block.retry_at))}"

    return "、".join(f"{kind}（{_REASON_TEXT[block.reason]}。{next_try(block)}）" for kind, block in blocks.items())


def refused(
    kind: str,
    reason: Reason,
    now: float,
    *,
    limit: claude_usage_limit.UsageLimitState | None = None,
    error: Any = None,
    text: str = "",
) -> Block:
    status = error.get("apiErrorStatus") if isinstance(error, dict) else None
    limit = limit if reason == "usage_limit" else None
    return Block(
        reason,
        now,
        _next_try(kind, reason, limit, now),
        text,
        limit,
        status if isinstance(status, int) and not isinstance(status, bool) else None,
    )


def _next_try(kind: str, reason: Reason, limit: claude_usage_limit.UsageLimitState | None, now: float) -> float | None:
    if reason == "authentication":
        return None
    if reason == "payg_budget":
        return now + CHECK_SECONDS
    if limit is not None:
        return now + (limit.delay_seconds(now) if limit.is_wait_target else UNOBSERVABLE_LIMIT_SECONDS)
    return now + (CREDIT_SHORTAGE_TTL_SECONDS if kind == "credits" else PAYG_FAILED_SECONDS)


@dataclasses.dataclass(frozen=True)
class Situation:
    current: str
    order: tuple[claude_connection.Connection, ...]
    blocks: Blocks
    now: float
    payg_fits: Callable[[], bool]
    other_candidate: Callable[[], bool]
    subscription_held: Callable[[], bool] = lambda: False
    started: bool = False
    diagnostics: tuple[str, ...] = ()

    def blocked(self, kind: str) -> bool:
        block = self.blocks.get(kind)
        return block is not None and block.active(self.now)

    def connection(self, kind: str) -> claude_connection.Connection | None:
        return next((item for item in self.order if item.kind == kind), None)


@dataclasses.dataclass(frozen=True)
class Stay:
    pass


@dataclasses.dataclass(frozen=True)
class Move:
    connection: claude_connection.Connection
    last_resort: bool = False


@dataclasses.dataclass(frozen=True)
class Wait:
    kind: str
    block: Block
    payg_reason: str


@dataclasses.dataclass(frozen=True)
class HandOff:
    kind: str
    block: Block


@dataclasses.dataclass(frozen=True)
class Fail:
    payg_reason: str
    diagnostics: tuple[str, ...] = ()


type Decision = Stay | Move | Wait | HandOff | Fail


def decide(situation: Situation) -> Decision:
    if not situation.blocked(situation.current):
        released = _released_subscription(situation)
        return Stay() if released is None else Move(released)
    limited = _awaited_limit(situation)
    routes: tuple[usage_limit_policy.Route, ...] = ("connection",)
    if limited is not None:
        assert limited[1].limit is not None
        routes = usage_limit_policy.routes("claude", limited[1].limit.limit_type) or ("connection", "wait")
    payg_reason = "" if "connection" in routes else "期間配分の方針が、別の接続へ移らずに解除を待つ"
    subscription_held = False
    for route in routes:
        if route == "connection":
            following, payg_reason, subscription_held = _following(situation)
            if following is not None:
                return Move(following)
        elif route == "candidate" and limited is not None and situation.other_candidate():
            return HandOff(*limited)
    if limited is not None:
        return Wait(*limited, payg_reason)
    subscription = situation.connection("subscription")
    if situation.started and subscription is not None and not situation.blocked("subscription"):
        # 枠の保護で避けた接続でも、断られれば依頼を会話に残して解除を待てる。 pyfltr: allow-comment(判断の理由)
        return Move(subscription, last_resort=True)
    own = situation.blocks[situation.current]
    if own.retry_at is not None and {item.kind for item in situation.order} == {situation.current}:
        # 課金先の観測を取り直せない間は、ほかの接続が候補に出ない。 pyfltr: allow-comment(判断の理由)
        unconfirmed = "サブスクリプションの課金先を確認できない。確認できれば残高を待たずに続ける"
        return Wait(situation.current, own, unconfirmed)
    diagnostics = (*situation.diagnostics, SUBSCRIPTION_HELD_DIAGNOSTIC) if subscription_held else situation.diagnostics
    return Fail(payg_reason, diagnostics)


def _released_subscription(situation: Situation) -> claude_connection.Connection | None:
    limit = situation.blocks.get("subscription")
    kinds = [item.kind for item in situation.order]
    if (
        situation.current not in claude_connection.API_KINDS
        or limit is None
        or not limit.waits
        or limit.active(situation.now)
        or "subscription" not in kinds
        or situation.current in kinds
        and kinds.index(situation.current) < kinds.index("subscription")
    ):
        return None
    return situation.connection("subscription")


def _awaited_limit(situation: Situation) -> tuple[str, Block] | None:
    limited = "subscription" if "subscription" in situation.blocks else "inherit"
    kind = situation.current if situation.current in _LIMITED_KINDS else limited
    block = situation.blocks.get(kind)
    usable = bool(situation.order) if kind == situation.current else situation.connection(kind) is not None
    if block is None or not block.waits or not block.active(situation.now) or not usable:
        return None
    return kind, block


def _following(situation: Situation) -> tuple[claude_connection.Connection | None, str, bool]:
    reason = next((text for text in situation.diagnostics if text.startswith(_PAYG_PREFIX)), "")
    held = False
    for item in situation.order:
        if item.kind == situation.current or situation.blocked(item.kind):
            continue
        if item.kind == "subscription" and situation.current == "credits" and situation.subscription_held():
            held = True
        elif item.kind != "payg":
            return item, "", held
        elif held and situation.other_candidate():
            reason = "同じ工程に従量課金なしで起動できる別候補がある"
        elif not situation.payg_fits():
            reason = "従量課金の見込み額が週予算の残りに収まらない"
        else:
            return item, "", held
    block = situation.blocks.get("payg")
    if block is not None and block.active(situation.now):
        reason = block.text if block.reason == "payg_budget" else "従量課金の接続も失敗した"
    return None, reason or "許可済みの従量課金接続が候補にない", held
