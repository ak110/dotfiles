"""文言は2026-12-08に観測したオーケストレーターの失敗（第39〜41世代、AWI 20261208-093446-001.md）に合わせる。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import datetime
import pathlib
import time
from typing import Any

import pytest

from agent_toolkit._agents_server import resume_waits, state
from agent_toolkit._atk import claude_connection, claude_connection_plan
from agent_toolkit._common import quota_failure
from agent_toolkit._common.claude_usage_limit import UsageLimitState
from agent_toolkit._testing import limit_policies

WEEKLY_LIMIT_MESSAGE = "You've hit your weekly limit · resets Dec 13, 2am (Asia/Tokyo) · out of usage credits"
CREDIT_SHORTAGE_MESSAGE = (
    'API Error: 400 {"type":"error","error":{"type":"invalid_request_error",'
    '"message":"Your credit balance is too low to access the Anthropic API."}}'
)
RATE_LIMIT_MESSAGE = (
    'API Error: 429 {"type":"error","error":{"type":"rate_limit_error",'
    '"message":"Number of request tokens has exceeded your per-minute rate limit"}}'
)
INVALID_REQUEST_MESSAGE = (
    'API Error: 400 {"type":"error","error":{"type":"invalid_request_error","message":"prompt is too long"}}'
)
WEEKLY_RESETS_AT = int(datetime.datetime(2026, 12, 12, 17, tzinfo=datetime.UTC).timestamp())


def _connections(*kinds: claude_connection.ConnectionKind) -> claude_connection.Candidates:
    return claude_connection.Candidates(
        tuple(
            claude_connection.Connection(kind)
            if kind == "subscription"
            else claude_connection.Connection(kind, f"{kind}.env", (f"{kind}.env",))
            for kind in kinds
        )
    )


def compound_error(
    monkeypatch: pytest.MonkeyPatch,
    cwd: pathlib.Path,
    *,
    subscription_first: bool = True,
) -> dict[str, Any]:
    order = ("subscription", "credits") if subscription_first else ("credits", "subscription")
    monkeypatch.setattr(claude_connection, "candidates", lambda *_args, **_kwargs: _connections(*order))
    session = state.SessionState("orchestrator", str(cwd), engine="claude", claude_connection=order[0])
    session.availability_checked = True
    session.usage_limit = UsageLimitState("rejected", "seven_day", WEEKLY_RESETS_AT)
    weekly = {"message": WEEKLY_LIMIT_MESSAGE, "apiErrorStatus": 429}
    credit = {"message": CREDIT_SHORTAGE_MESSAGE, "apiErrorStatus": 400}
    first, second = (weekly, credit) if subscription_first else (credit, weekly)
    for kind, failure in zip(order, (first, second), strict=True):
        reason = "usage_limit" if kind == "subscription" else "api_credits"
        limit = session.usage_limit
        session.claude_blocks[kind] = claude_connection_plan.refused(
            kind, reason, time.time(), limit=limit, error=failure, text=str(failure)
        )
    fields = resume_waits._connection_failure_fields(session)
    for detail in fields["connectionDetails"].values():
        detail["waits"] = False
    error = {"message": "Claude接続候補が全て不成立", "cause": second, **fields}
    return error


def unrelated_error(monkeypatch: pytest.MonkeyPatch, cwd: pathlib.Path, message: str, status: int) -> dict[str, Any]:
    monkeypatch.setattr(claude_connection, "candidates", lambda *_args, **_kwargs: _connections("subscription", "credits"))
    session = state.SessionState("orchestrator", str(cwd), engine="claude", claude_connection="subscription")
    session.availability_checked = True
    error = {"message": message, "apiErrorStatus": status}
    result = {"status": "failed", "error": error, "agent_message": ""}
    assert not resume_waits.begin_usage_limit_wait(session, result)
    return result["error"]


def waiting_error(
    monkeypatch: pytest.MonkeyPatch, cwd: pathlib.Path, *, resets_at: int | None = WEEKLY_RESETS_AT
) -> dict[str, Any]:
    error = compound_error(monkeypatch, cwd)
    limit_policies.use(monkeypatch, "claude", wait="always")
    limit = UsageLimitState("rejected", "seven_day", resets_at)
    details = dict(error[quota_failure.CONNECTION_DETAILS_KEY])
    failure = {"message": WEEKLY_LIMIT_MESSAGE, "apiErrorStatus": 429}
    detail = claude_connection_plan.refused("subscription", "usage_limit", time.time(), limit=limit, error=failure).detail()
    assert detail is not None and detail["waits"] is True
    details["subscription"] = dict(detail)
    return {**error, quota_failure.CONNECTION_DETAILS_KEY: details}


def waiting_quota(
    monkeypatch: pytest.MonkeyPatch, cwd: pathlib.Path, *, resets_at: int | None = WEEKLY_RESETS_AT
) -> quota_failure.Failure:
    failure = quota_failure.classify(waiting_error(monkeypatch, cwd, resets_at=resets_at), engine="claude")
    assert failure is not None and failure.waits
    return failure
