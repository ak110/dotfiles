from __future__ import annotations

import dataclasses
import itertools
from unittest.mock import Mock

import pytest

from agent_toolkit._common import usage_permissions as policy

_PAYMENT = policy.Payment
_REASON = policy.Reason
_ACCOUNT = policy.Account("claude", "test-account")
_WALLET = "test-wallet"


def test_every_reachable_payment_requires_permission() -> None:
    payments = tuple(_PAYMENT)
    for grants in itertools.product((True, False, None), repeat=len(payments)):
        status = dict(zip(payments, grants, strict=True))
        payg = {True: policy.PaygPermission(_WALLET, 10.0), False: policy.PaygPermission(_WALLET, 0.0), None: None}
        permissions = policy.Permissions(
            _ACCOUNT, status[_PAYMENT.SUBSCRIPTION], status[_PAYMENT.CREDITS], payg[status[_PAYMENT.PAYG]]
        )
        for length in range(1, len(payments) + 1):
            for initial, *rest in itertools.permutations(payments, length):
                route = policy.Route(_ACCOUNT, initial, tuple(rest), _WALLET)
                assert (policy.check_route(route, permissions) is None) == all(
                    status[payment] is True for payment in (initial, *rest)
                ), (status, route)


@pytest.mark.parametrize(
    ("fallthrough", "expected"),
    [
        ((), None),
        (None, policy.Denial(_REASON.CONTINUATION_UNKNOWN)),
        ((_PAYMENT.CREDITS,), policy.Denial(_REASON.FORBIDDEN, _PAYMENT.CREDITS)),
        ((_PAYMENT.PAYG,), policy.Denial(_REASON.BUDGET_ZERO, _PAYMENT.PAYG)),
    ],
    ids=("stops", "unknown", "credits", "payg"),
)
def test_subscription_uses_only_a_confirmed_allowed_route(fallthrough, expected) -> None:
    route = policy.Route(_ACCOUNT, _PAYMENT.SUBSCRIPTION, fallthrough)
    permissions = policy.Permissions(_ACCOUNT, subscription=True, credits=False)
    start_double = Mock()
    denial = policy.check_route(route, permissions)
    if denial is None:
        start_double(route)
    assert denial == expected
    if expected is None:
        start_double.assert_called_once_with(route)
    else:
        start_double.assert_not_called()


def test_unknown_initial_payment_cannot_inherit_credit_permission() -> None:
    route = policy.Route(_ACCOUNT, None, ())
    permissions = policy.Permissions(_ACCOUNT, subscription=True, credits=True)
    assert policy.check_route(route, permissions) == policy.Denial(_REASON.PAYMENT_UNKNOWN)


@pytest.mark.parametrize(
    ("account", "expected"),
    [
        (policy.Account("codex", "test-account"), _REASON.ACCOUNT_MISMATCH),
        (policy.Account("claude", "other-account"), _REASON.ACCOUNT_MISMATCH),
        (policy.Account("claude", None), _REASON.ACCOUNT_UNKNOWN),
        (policy.Account("claude", ""), _REASON.ACCOUNT_UNKNOWN),
    ],
    ids=("different-product", "different-account", "unknown", "empty"),
)
def test_subscription_permission_cannot_cross_account_or_product(account, expected) -> None:
    route = policy.Route(account, _PAYMENT.SUBSCRIPTION, ())
    assert policy.check_route(route, policy.Permissions(_ACCOUNT, subscription=True)) == policy.Denial(expected)


@pytest.mark.parametrize(
    ("effective_payg", "wallet", "expected"),
    [
        (policy.PaygPermission(_WALLET, 0.0), _WALLET, _REASON.BUDGET_ZERO),
        (None, _WALLET, _REASON.PERMISSION_UNKNOWN),
        (policy.PaygPermission(_WALLET, 5.0), "other-wallet", _REASON.WALLET_MISMATCH),
        (policy.PaygPermission(_WALLET, None), "other-wallet", _REASON.WALLET_MISMATCH),
        (policy.PaygPermission(_WALLET, 5.0), None, _REASON.WALLET_UNKNOWN),
        (policy.PaygPermission(None, 5.0), None, _REASON.WALLET_UNKNOWN),
        (policy.PaygPermission(_WALLET, 5.0), _WALLET, None),
        (policy.PaygPermission(_WALLET, None), _WALLET, None),
        (policy.PaygPermission("", 5.0), "", None),
        (policy.PaygPermission(_WALLET, -1.0), _WALLET, _REASON.BUDGET_INVALID),
        (policy.PaygPermission(_WALLET, float("nan")), _WALLET, _REASON.BUDGET_INVALID),
        (policy.PaygPermission(_WALLET, float("inf")), _WALLET, _REASON.BUDGET_INVALID),
    ],
    ids=(
        "zero",
        "unknown",
        "other-wallet",
        "unlimited-other-wallet",
        "wallet-unobserved",
        "both-wallets-unobserved",
        "finite",
        "unlimited",
        "host-local",
        "negative",
        "nan",
        "infinity",
    ),
)
def test_payg_requires_positive_or_unlimited_budget_and_matching_wallet(effective_payg, wallet, expected) -> None:
    route = policy.Route(_ACCOUNT, _PAYMENT.PAYG, (), wallet)
    permissions = policy.Permissions(_ACCOUNT, payg=effective_payg)
    assert policy.check_route(route, permissions) == (None if expected is None else policy.Denial(expected, _PAYMENT.PAYG))


@pytest.mark.parametrize(
    ("patch", "expected"),
    [
        ({"credits": False}, policy.Denial(_REASON.FORBIDDEN, _PAYMENT.CREDITS)),
        ({"credits": None}, policy.Denial(_REASON.PERMISSION_UNKNOWN, _PAYMENT.CREDITS)),
        ({"payg": policy.PaygPermission(_WALLET, 0.0)}, policy.Denial(_REASON.BUDGET_ZERO, _PAYMENT.PAYG)),
    ],
    ids=("credits-revoked", "credits-unobserved", "payg-revoked"),
)
def test_rechecking_the_same_candidate_uses_changed_permission(patch, expected) -> None:
    route = policy.Route(_ACCOUNT, _PAYMENT.SUBSCRIPTION, (_PAYMENT.CREDITS, _PAYMENT.PAYG), _WALLET)
    effective = policy.Permissions(_ACCOUNT, subscription=True, credits=True, payg=policy.PaygPermission(_WALLET, 5.0))
    assert policy.check_route(route, effective) is None
    assert policy.check_route(route, dataclasses.replace(effective, **patch)) == expected
