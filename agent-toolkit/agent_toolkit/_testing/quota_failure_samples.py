"""利用上限・残高不足の失敗の`error`を、agents_serverの生成コード（`resume_waits.begin_usage_limit_wait`）で作る試験補助。

process-loopのスーパーバイザーと判定の試験は、手で組んだ`error`ではなくこの補助の値を入力にする。
文言は2026-12-08に観測したオーケストレーターの失敗（第39〜41世代、AWI 20261208-093446-001.md）に合わせる。
pyfltr: allow-comment
"""

from __future__ import annotations

import datetime
import pathlib
from typing import Any

import pytest

from agent_toolkit._agents_server import resume_waits, state
from agent_toolkit._atk import claude_connection
from agent_toolkit._common import quota_failure
from agent_toolkit._common.claude_usage_limit import UsageLimitState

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
"""`resets Dec 13, 2am (Asia/Tokyo)`の時刻。  pyfltr: allow-comment"""


def _connections(*kinds: str) -> claude_connection.Candidates:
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
    policy: str = "five-hour",
    subscription_first: bool = True,
) -> dict[str, Any]:
    """週次の上限（サブスクリプション）と残高不足（クレジット）が続いた、Claudeの全接続候補の不成立の`error`。

    `subscription_first`なら観測どおりサブスクリプションが先に失敗し、429は`connectionFailures`の文字列にだけ残る。
    偽ならクレジットが先に失敗し、429は`cause`に残る。
    `policy`は失敗した接続のアカウントの`claude_usage_limit_wait`で、生成側が失敗の時点で待機を判断する。
    pyfltr: allow-comment
    """
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_USAGE_LIMIT_WAIT", policy)
    order = ("subscription", "credits") if subscription_first else ("credits", "subscription")
    monkeypatch.setattr(claude_connection, "candidates", lambda *_args, **_kwargs: _connections(*order))
    session = state.SessionState("orchestrator", str(cwd), engine="claude", claude_connection=order[0])
    session.availability_checked = True
    session.usage_limit = UsageLimitState("rejected", "seven_day", WEEKLY_RESETS_AT)
    weekly = {"message": WEEKLY_LIMIT_MESSAGE, "apiErrorStatus": 429}
    credit = {"message": CREDIT_SHORTAGE_MESSAGE, "apiErrorStatus": 400}
    first, second = (weekly, credit) if subscription_first else (credit, weekly)
    assert resume_waits.begin_usage_limit_wait(session, {"status": "failed", "error": first, "agent_message": ""})
    assert session.claude_connection == order[1]
    result = {"status": "failed", "error": second, "agent_message": ""}
    assert not resume_waits.begin_usage_limit_wait(session, result)
    error = result["error"]
    assert isinstance(error, dict) and "connectionFailures" in error
    return error


def unrelated_error(monkeypatch: pytest.MonkeyPatch, cwd: pathlib.Path, message: str, status: int) -> dict[str, Any]:
    """利用上限・残高不足と無関係な失敗。生成側は接続を切り替えず、`error`をそのまま残す。  pyfltr: allow-comment"""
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
    """`compound_error`と同じ形で、サブスクリプションの接続のアカウントが週次の上限も待つ設定（`always`）だった失敗。

    生成側はこの設定ではturnを失敗させずに自ら解除を待つため、全不成立の`error`の接続ごとの判定だけを
    失敗の時点の判断（`resume_waits._connection_detail`）で作り直す。待つ上限が残高不足と同居する場合の読取側の試験に使う。
    pyfltr: allow-comment
    """
    error = compound_error(monkeypatch, cwd)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_USAGE_LIMIT_WAIT", "always")
    limit = UsageLimitState("rejected", "seven_day", resets_at)
    details = dict(error[quota_failure.CONNECTION_DETAILS_KEY])
    details["subscription"] = resume_waits._connection_detail(  # pylint: disable=protected-access
        "usage_limit", limit, {"message": WEEKLY_LIMIT_MESSAGE, "apiErrorStatus": 429}
    )
    assert details["subscription"]["waits"] is True
    return {**error, quota_failure.CONNECTION_DETAILS_KEY: details}


def waiting_quota(
    monkeypatch: pytest.MonkeyPatch, cwd: pathlib.Path, *, resets_at: int | None = WEEKLY_RESETS_AT
) -> quota_failure.Failure:
    failure = quota_failure.classify(waiting_error(monkeypatch, cwd, resets_at=resets_at), engine="claude")
    assert failure is not None and failure.waits
    return failure


def rejecting_quota(monkeypatch: pytest.MonkeyPatch, cwd: pathlib.Path) -> quota_failure.Failure:
    """待たない上限と残高不足だけの失敗（観測した形）の判定。  pyfltr: allow-comment"""
    failure = quota_failure.classify(compound_error(monkeypatch, cwd), engine="claude")
    assert failure is not None and not failure.waits
    return failure
