from __future__ import annotations

import dataclasses
import enum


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
