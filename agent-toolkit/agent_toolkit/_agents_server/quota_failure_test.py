from __future__ import annotations

import datetime
import pathlib
import time

import pytest

from agent_toolkit._agents_server import engine_availability, state
from agent_toolkit._atk import claude_connection_plan
from agent_toolkit._common import quota_failure
from agent_toolkit._common.claude_usage_limit import UsageLimitState
from agent_toolkit._testing import limit_policies
from agent_toolkit._testing import quota_failure_samples as samples

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_WEEKLY_ISO = UsageLimitState("rejected", "seven_day", samples.WEEKLY_RESETS_AT).resets_at_iso()
_NOW = samples.WEEKLY_RESETS_AT - 4 * 86400.0


def _legacy(error: dict) -> dict:
    return {key: value for key, value in error.items() if key != quota_failure.CONNECTION_DETAILS_KEY}


@pytest.mark.parametrize("structured", [True, False], ids=["structured", "legacy-text"])
@pytest.mark.parametrize("subscription_first", [True, False], ids=["429-in-connection-failures", "429-in-cause"])
def test_compound_failure_is_classified_per_connection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, structured: bool, subscription_first: bool
) -> None:
    error = samples.compound_error(monkeypatch, tmp_path, subscription_first=subscription_first)
    nested = {key: value for key, value in error.items() if key not in ("apiErrorStatus", "usageLimit")}
    assert quota_failure.classify(error, engine="claude") == quota_failure.classify(nested, engine="claude")
    failure = quota_failure.classify(nested if structured else _legacy(nested), engine="claude")
    assert failure is not None
    assert (failure.kind, failure.waits, failure.engine) == (quota_failure.USAGE_LIMIT, False, "claude")
    assert {name: item.reason for name, item in failure.connections.items()} == {
        "subscription": quota_failure.USAGE_LIMIT,
        "credits": quota_failure.CREDIT_SHORTAGE,
    }
    subscription = failure.connections["subscription"]
    assert subscription.api_error_status == 429 and failure.connections["credits"].api_error_status == 400
    if structured:
        assert (subscription.limit_type, subscription.resets_at) == ("seven_day", _WEEKLY_ISO)
        assert failure.limit_type == "seven_day"
    else:
        assert (subscription.limit_type, subscription.resets_at) == (None, None)
    assert failure.retry_at(_NOW, 1800) == _NOW + 1800


def test_public_form_round_trips_without_bodies(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    failure = quota_failure.classify(samples.compound_error(monkeypatch, tmp_path), engine="claude")
    assert failure is not None
    public = failure.public()
    assert quota_failure.from_public(public) == failure
    text = repr(public)
    assert samples.WEEKLY_LIMIT_MESSAGE not in text and "credit balance" not in text.casefold(), "本文を含めない"


def test_earliest_reset_is_chosen_across_time_zones() -> None:
    earliest = "2026-12-26T10:00:00+09:00"
    details = {
        name: {"reason": quota_failure.USAGE_LIMIT, "waits": True, "resetsAt": stamp}
        for name, stamp in (("subscription", "2026-12-26T02:00:00Z"), ("credits", earliest))
    }
    failure = quota_failure.classify({quota_failure.CONNECTION_DETAILS_KEY: details})
    assert failure is not None
    assert failure.resets_at == earliest
    assert failure.resets() == datetime.datetime.fromisoformat(earliest).timestamp()


def test_waiting_connection_decides_waiting_until_its_reset(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    failure = quota_failure.classify(samples.waiting_error(monkeypatch, tmp_path), engine="claude")
    assert failure is not None and failure.waits
    assert failure.retry_at(_NOW, 1800) == samples.WEEKLY_RESETS_AT, "待つ上限の解除予定まで待つ"


@pytest.mark.parametrize(
    ("policy", "limit_type", "waits"),
    [
        ("always", "overage", False),
        ("always", "five_hour", True),
        ("always", "seven_day", True),
        ("always", "seven_day_opus", True),
    ],
)
def test_connection_wait_is_decided_at_failure_time_by_limit_type(
    monkeypatch: pytest.MonkeyPatch, policy: str, limit_type: str, waits: bool
) -> None:
    limit_policies.use(monkeypatch, "claude", wait=policy)
    limit = UsageLimitState("rejected", limit_type, None)
    failure = {"message": "limit", "apiErrorStatus": 429}
    detail = claude_connection_plan.refused("subscription", "usage_limit", time.time(), limit=limit, error=failure).detail()
    assert detail == {"reason": "usage_limit", "waits": waits, "apiErrorStatus": 429, "limitType": limit_type, "resetsAt": None}
    shortage = {"message": "x", "apiErrorStatus": 400}
    credits = claude_connection_plan.refused("credits", "api_credits", time.time(), limit=limit, error=shortage).detail()
    assert credits == {"reason": "api_credits", "waits": False, "apiErrorStatus": 400}


@pytest.mark.parametrize(
    ("message", "status"),
    [(samples.RATE_LIMIT_MESSAGE, 429), (samples.INVALID_REQUEST_MESSAGE, 400)],
    ids=["rate-limit-429", "invalid-request-400"],
)
def test_unrelated_400_and_429_are_not_classified(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, message: str, status: int
) -> None:
    error = samples.unrelated_error(monkeypatch, tmp_path, message, status)
    assert quota_failure.classify(error) is None
    nested = {
        "message": "Claude接続候補が全て不成立。",
        "cause": error,
        "connectionFailures": {"subscription": str(error), "credits": str(error)},
    }
    assert quota_failure.classify(nested) is None, "入れ子の中の無関係な失敗も分類しない"


def test_single_failures_of_each_engine_are_classified() -> None:
    codex = quota_failure.classify({"codexErrorInfo": "usageLimitExceeded"}, engine="codex")
    assert codex is not None and (codex.kind, codex.engine, codex.waits) == (quota_failure.USAGE_LIMIT, "codex", False)
    claude = quota_failure.classify(
        {"message": "limit", "apiErrorStatus": 429, "usageLimit": {"type": "seven_day", "resetsAt": _WEEKLY_ISO}}
    )
    assert claude is not None and (claude.limit_type, claude.resets_at) == ("seven_day", _WEEKLY_ISO)
    assert quota_failure.classify({"message": samples.WEEKLY_LIMIT_MESSAGE, "apiErrorStatus": 429}) is not None
    assert quota_failure.classify({"message": "process exited 1"}) is None
    assert quota_failure.classify(None) is None


@pytest.mark.parametrize("subscription_first", [True, False])
def test_structured_details_do_not_change_engine_availability(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, subscription_first: bool
) -> None:
    error = samples.compound_error(monkeypatch, tmp_path, subscription_first=subscription_first)

    def reason(value: dict) -> tuple[str | None, bool]:
        session = state.SessionState("x", str(tmp_path), engine="claude", status="failed")
        session.error = value
        return engine_availability.unavailable_reason(session), engine_availability.waits_for_usage_limit(value)

    assert reason(error) == reason(_legacy(error))


@pytest.mark.parametrize(
    "error",
    [
        {"message": "x", "apiErrorStatus": 401},
        {"message": "x", "apiErrorStatus": 403},
        {"message": "API Error: authentication_error"},
        {"message": "Invalid auth: invalid_api_key"},
        {"message": "Not logged in"},
        {"codexErrorInfo": "unauthorized"},
        {"codexErrorInfo": {"responseStreamConnectionFailed": {"httpStatusCode": 401}}},
        {"message": "x", "cause": {"message": "y", "apiErrorStatus": 401}},
        {"message": "x", quota_failure.CONNECTION_DETAILS_KEY: {"payg": {"reason": "authentication"}}},
    ],
)
def test_authentication_failure_is_published_without_becoming_a_quota_failure(error: dict) -> None:
    field = quota_failure.status_field("failed", error, "claude")
    assert field == {quota_failure.JOURNAL_KEY: {"kind": quota_failure.AUTHENTICATION}}
    value = field[quota_failure.JOURNAL_KEY]
    assert quota_failure.is_authentication(value) and quota_failure.from_public(value) is None
    assert quota_failure.status_field("completed", error, "claude") == {}


@pytest.mark.parametrize(
    "error",
    [None, {"message": "process exited 1"}, {"message": samples.RATE_LIMIT_MESSAGE, "apiErrorStatus": 429}],
)
def test_other_failures_are_not_published(error: dict | None) -> None:
    assert quota_failure.status_field("failed", error, "claude") == {}


def test_quota_judgement_takes_precedence_over_authentication() -> None:
    error = {"message": samples.WEEKLY_LIMIT_MESSAGE, "apiErrorStatus": 429, "cause": {"apiErrorStatus": 401}}
    value = quota_failure.public_judgement(error, "claude")
    assert value is not None and value["kind"] == quota_failure.USAGE_LIMIT
