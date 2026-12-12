from __future__ import annotations

import dataclasses
import enum
import math


class Payment(enum.StrEnum):
    SUBSCRIPTION = "subscription"
    CREDITS = "credits"
    PAYG = "payg"


@dataclasses.dataclass(frozen=True)
class Account:
    product: str
    identity: str | None


@dataclasses.dataclass(frozen=True)
class PaygPermission:
    """週予算のNoneはunlimited、財布のNoneは未確認、空文字列は自ホスト分を表す。pyfltr: allow-comment"""

    wallet: str | None
    weekly_budget_usd: float | None


@dataclasses.dataclass(frozen=True)
class Permissions:
    account: Account
    subscription: bool | None = None
    credits: bool | None = None
    payg: PaygPermission | None = PaygPermission(wallet=None, weekly_budget_usd=0.0)


@dataclasses.dataclass(frozen=True)
class Route:
    """同一アカウント内の経路。枯渇後の空タプルは停止、Noneは経路・課金先の未確認を表す。pyfltr: allow-comment"""

    account: Account
    initial: Payment | None
    after_exhaustion: tuple[Payment, ...] | None
    payg_wallet: str | None = None


class Reason(enum.StrEnum):
    ACCOUNT_UNKNOWN = "account_unknown"
    ACCOUNT_MISMATCH = "account_mismatch"
    PAYMENT_UNKNOWN = "payment_unknown"
    CONTINUATION_UNKNOWN = "continuation_unknown"
    PERMISSION_UNKNOWN = "permission_unknown"
    FORBIDDEN = "forbidden"
    BUDGET_ZERO = "budget_zero"
    BUDGET_INVALID = "budget_invalid"
    WALLET_UNKNOWN = "wallet_unknown"
    WALLET_MISMATCH = "wallet_mismatch"


@dataclasses.dataclass(frozen=True)
class Denial:
    reason: Reason
    payment: Payment | None = None


def _payg_denial(permission: PaygPermission | None, wallet: str | None) -> Reason | None:
    if permission is None:
        return Reason.PERMISSION_UNKNOWN
    budget = permission.weekly_budget_usd
    if budget is not None:
        if not math.isfinite(budget) or budget < 0:
            return Reason.BUDGET_INVALID
        if budget == 0:
            return Reason.BUDGET_ZERO
    if permission.wallet is None or wallet is None:
        return Reason.WALLET_UNKNOWN
    if permission.wallet != wallet:
        return Reason.WALLET_MISMATCH
    return None


def _payment_denial(payment: Payment | None, route: Route, permissions: Permissions) -> Reason | None:
    match payment:
        case Payment.PAYG:
            return _payg_denial(permissions.payg, route.payg_wallet)
        case Payment.SUBSCRIPTION:
            allowed = permissions.subscription
        case Payment.CREDITS:
            allowed = permissions.credits
        case _:
            return Reason.PAYMENT_UNKNOWN
    if allowed is None:
        return Reason.PERMISSION_UNKNOWN
    return None if allowed else Reason.FORBIDDEN


def check_route(route: Route, permissions: Permissions) -> Denial | None:
    """最新の許可を渡して判定する。残枠と従量の見込み額は判定しない。pyfltr: allow-comment"""
    if (
        not route.account.identity
        or not permissions.account.identity
        or route.account.identity == "unknown"
        or route.account.identity.startswith("unknown:")
    ):
        return Denial(Reason.ACCOUNT_UNKNOWN)
    if route.account != permissions.account:
        return Denial(Reason.ACCOUNT_MISMATCH)
    if reason := _payment_denial(route.initial, route, permissions):
        return Denial(reason, route.initial)
    if route.after_exhaustion is None:
        return Denial(Reason.CONTINUATION_UNKNOWN)
    for payment in route.after_exhaustion:
        if reason := _payment_denial(payment, route, permissions):
            return Denial(reason, payment)
    return None
