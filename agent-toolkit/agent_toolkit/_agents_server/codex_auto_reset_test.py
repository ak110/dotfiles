from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from agent_toolkit._agents_server import backends, codex, codex_auto_reset, codex_weekly_reserve, launch_admission, turn_state
from agent_toolkit._atk import config, usage_refresh
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import codex_memory_app_server as harness
from agent_toolkit._testing import legacy_registry, limit_policies
from agent_toolkit._testing.codex_backend_support import _completed_turn
from agent_toolkit._testing.codex_provider_support import ProviderClient, backend_with_client, set_connections

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")

_EMAIL = "example@example.invalid"
_ACCOUNT = usage_refresh.codex_permission_account({"account": {"email": _EMAIL}})


class _Account:
    def __init__(self, *, used: float = 100, credits: int = 1) -> None:
        self.used = used
        self.credits = credits
        self.resets_at = 1900000000
        self.redeemed: set[str] = set()
        self.consumed = 0
        self.weekly_position = "secondary"

    def limits(self) -> dict[str, Any]:
        return {
            "rateLimits": {
                "limitId": "codex",
                self.weekly_position: {"usedPercent": self.used, "windowDurationMins": 10080, "resetsAt": self.resets_at},
            },
            "rateLimitResetCredits": {"availableCount": self.credits},
        }

    def consume(self, key: str) -> str:
        if key in self.redeemed:
            return "alreadyRedeemed"
        if self.used < 100:
            return "nothingToReset"
        if not self.credits:
            return "noCredit"
        self.credits -= 1
        self.consumed += 1
        self.redeemed.add(key)
        self.used = 0
        self.resets_at += 7 * 86400
        return "reset"


def _terminal(account: _Account, *, after_first_read: asyncio.Barrier | None = None):
    reads = 0

    async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal reads
        if method == "account/read":
            return {"account": {"type": "chatgpt", "email": _EMAIL, "planType": "promax"}}
        if method == "account/rateLimits/read":
            snapshot = account.limits()
            reads += 1
            if reads == 1 and after_first_read is not None:
                await after_first_read.wait()
            return snapshot
        assert method == "account/rateLimitResetCredit/consume"
        await asyncio.sleep(0)
        return {"outcome": account.consume(params["idempotencyKey"])}

    return request


@pytest.mark.parametrize("length", [{"windowDurationMins": None}, {}], ids=["null", "missing"])
@pytest.mark.asyncio
async def test_reset_followed_by_a_window_of_unknown_length_is_not_confirmed(length) -> None:
    account = _Account()
    account.weekly_position = "primary"
    terminal = _terminal(account)

    async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        response = await terminal(method, params)
        if method == "account/rateLimits/read":
            response["rateLimits"]["secondary"] = {"usedPercent": 0, "resetsAt": 1900000000} | length
        return response

    result = await codex_auto_reset.reset_if_exhausted(request)
    assert (result.recovered, result.outcome, account.consumed) == (False, "reset", 1)


@pytest.mark.parametrize("after", ["secondary", "primary"])
@pytest.mark.asyncio
async def test_reset_consumes_once_and_confirms_recovery(after) -> None:
    account = _Account()
    terminal = _terminal(account)

    async def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if account.consumed:
            account.weekly_position = after
        return await terminal(method, params)

    result = await codex_auto_reset.reset_if_exhausted(request)
    assert result == codex_auto_reset.Result(True, "reset")
    assert (account.consumed, account.credits) == (1, 0)


@pytest.mark.parametrize(("used", "credits", "recovered"), [(100, 0, False), (99, 1, True)])
@pytest.mark.asyncio
async def test_reset_is_not_sent_without_stock_or_exhaustion(used, credits, recovered) -> None:
    account = _Account(used=used, credits=credits)
    result = await codex_auto_reset.reset_if_exhausted(_terminal(account))
    assert result.recovered is recovered and result.outcome is None
    assert account.consumed == 0 and not account.redeemed


@pytest.mark.parametrize("terminals", [2, 3])
@pytest.mark.asyncio
async def test_terminals_reaching_the_limit_together_consume_one_reset(terminals) -> None:
    account = _Account(credits=3)
    barrier = asyncio.Barrier(terminals)
    results = await asyncio.gather(
        *(codex_auto_reset.reset_if_exhausted(_terminal(account, after_first_read=barrier)) for _ in range(terminals))
    )
    assert account.consumed == 1 and account.credits == 2
    assert all(result.recovered for result in results)
    outcomes = [result.outcome for result in results]
    assert outcomes.count("reset") == 1 and outcomes.count("alreadyRedeemed") == terminals - 1


@pytest.mark.asyncio
async def test_terminal_reading_after_another_reset_does_not_consume() -> None:
    account = _Account(credits=2)
    first = await codex_auto_reset.reset_if_exhausted(_terminal(account))
    second = await codex_auto_reset.reset_if_exhausted(_terminal(account))
    assert first.outcome == "reset" and second == codex_auto_reset.Result(True, diagnostic=second.diagnostic)
    assert account.consumed == 1


def _settings(auto_reset: bool) -> None:
    row = {"codex_auto_reset": "true"} if auto_reset else {}
    config.save_mutable_settings({"account_settings": json.dumps({f"codex:{_ACCOUNT}": row})})


def _record(percent: float) -> None:
    now = time.time()
    bucket = {
        "limitId": "codex",
        "planType": "promax",
        "secondary": {"usedPercent": percent, "windowDurationMins": 10080, "resetsAt": int(now) + 7 * 86400 + 3600},
    }
    usage_refresh.record_codex({"rateLimits": bucket}, account=_ACCOUNT, contract="promax", observed_at=now)


def _count(client: harness.MemoryAppServer, method: str) -> int:
    return sum(name == method for name, _ in client.requests)


@pytest.mark.parametrize("auto_reset", [False, True])
@pytest.mark.asyncio
async def test_reserve_threshold_stops_only_accounts_without_auto_reset(monkeypatch, auto_reset) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=5)
    _settings(auto_reset)
    _record(99.0)
    if auto_reset:
        await codex_weekly_reserve.check_start("execute")
        await launch_admission.check_reply(subscription=True)
    else:
        with pytest.raises(backends.StartCandidateUnavailable, match="閾値=95%"):
            await codex_weekly_reserve.check_start("execute")
        with pytest.raises(ActionableError, match="新しいターンを開始していない"):
            await launch_admission.check_reply(subscription=True)


@pytest.mark.parametrize(("credits", "consumed"), [(1, 1), (0, 0)])
@pytest.mark.asyncio
async def test_next_turn_uses_a_reset_at_the_weekly_limit(tmp_path, monkeypatch, credits, consumed) -> None:
    _settings(True)
    async with harness.environment(tmp_path, monkeypatch) as (_owner, backend, clients):
        session = await backend.start("作業", str(tmp_path))
        [client] = clients
        client.emit("turn/completed", _completed_turn(session)["params"])
        await harness.until(backend, lambda: session.turn_completed)
        _record(100.0)
        client.weekly_usage, client.reset_credits = 100, credits
        response = await backend.send_message(session, "続き")
        assert response["delivery"] == "reply_started"
        assert _count(client, "turn/start") == 2
        assert _count(client, "account/rateLimitResetCredit/consume") == consumed
        assert client.reset_credits == 0 and client.weekly_usage == (0 if consumed else 100)


@pytest.mark.asyncio
async def test_new_start_uses_a_reset_before_the_first_turn(tmp_path, monkeypatch) -> None:
    _settings(True)
    original = harness.MemoryAppServer.start

    async def start(self: harness.MemoryAppServer) -> None:
        self.weekly_usage, self.reset_credits = 100, 1
        await original(self)

    monkeypatch.setattr(harness.MemoryAppServer, "start", start)
    async with harness.environment(tmp_path, monkeypatch) as (_owner, backend, clients):
        _record(100.0)
        session = await backend.start("作業", str(tmp_path))
        [client] = clients
        methods = [name for name, _ in client.requests]
        assert methods.count("account/rateLimitResetCredit/consume") == 1
        assert methods.index("account/rateLimitResetCredit/consume") < methods.index("turn/start")
        assert session.status == "running" and client.weekly_usage == 0


def _limit_failure(session) -> dict[str, Any]:
    params = _completed_turn(session)["params"]
    params["turn"] = {**params["turn"], "status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded"}}
    return params


@pytest.mark.parametrize("auto_reset", [False, True])
@pytest.mark.asyncio
async def test_turn_stopped_at_the_limit_continues_after_a_reset(tmp_path, monkeypatch, auto_reset) -> None:
    _settings(auto_reset)
    async with harness.environment(tmp_path, monkeypatch) as (owner, backend, clients):
        _record(10.0)
        session = await backend.start("作業", str(tmp_path))
        [client] = clients
        client.weekly_usage, client.reset_credits = 100, 1
        client.emit("turn/completed", _limit_failure(session))
        if not auto_reset:
            await harness.until(backend, lambda: session.result_available)
            assert session.status == "failed" and session.error["codexErrorInfo"] == "usageLimitExceeded"
            assert _count(client, "account/rateLimitResetCredit/consume") == 0
            return
        await harness.until(
            backend,
            lambda: (
                session.usage_limit_resume_at is not None and session.usage_limit_resume_at <= asyncio.get_running_loop().time()
            ),
        )
        assert _count(client, "account/rateLimitResetCredit/consume") == 1
        await owner._process_auto_resume()
        assert _count(client, "turn/start") == 2
        assert session.status == "running" and not session.result_available


@pytest.mark.asyncio
async def test_turn_stopped_without_stock_returns_the_limit(tmp_path, monkeypatch) -> None:
    _settings(True)
    async with harness.environment(tmp_path, monkeypatch) as (_owner, backend, clients):
        _record(10.0)
        session = await backend.start("作業", str(tmp_path))
        [client] = clients
        client.weekly_usage, client.reset_credits = 100, 0
        client.emit("turn/completed", _limit_failure(session))
        await harness.until(backend, lambda: session.result_available)
        assert session.status == "failed" and session.error["codexErrorInfo"] == "usageLimitExceeded"
        assert "usageLimit" in session.error
        assert _count(client, "account/rateLimitResetCredit/consume") == 0
        assert _count(client, "turn/start") == 1


@pytest.mark.parametrize("credits", [0, 1])
@pytest.mark.asyncio
async def test_limit_without_wait_is_not_published_while_a_child_is_running(tmp_path, monkeypatch, credits) -> None:
    _settings(True)
    async with harness.environment(tmp_path, monkeypatch) as (owner, backend, clients):
        _record(10.0)
        session = await backend.start("作業", str(tmp_path))
        session.availability_checked = True
        [client] = clients
        client.weekly_usage, client.reset_credits = 100, credits
        session.record_child_activity("child-thread")
        client.emit("turn/completed", _limit_failure(session))
        await harness.until(backend, lambda: session.turn_completed and (session.awaiting_auto_resume or session.terminal))
        assert isinstance(session.hold, turn_state.BackgroundWait) and session.live_child_session_ids == {"child-thread"}
        assert _count(client, "account/rateLimitResetCredit/consume") == 0

        _record(100.0)
        legacy_registry.publish(
            "child-thread", state=legacy_registry.PublicationState.RESULT_COMPLETED, engine="codex", cwd=str(tmp_path)
        )
        await owner._process_auto_resume()
        assert _count(client, "turn/start") == 2
        assert _count(client, "account/rateLimitResetCredit/consume") == credits
        if not credits:
            client.emit("turn/completed", _limit_failure(session))
            await harness.until(backend, lambda: session.result_available)
            assert session.status == "failed" and session.error["codexErrorInfo"] == "usageLimitExceeded"


class _ExhaustedProviderClient(ProviderClient):
    def __init__(self) -> None:
        super().__init__()
        self.used = 100
        self.credits = 1

    async def request(self, method: str, params: Any = None, **kwargs: Any) -> dict[str, Any]:
        if method == "account/rateLimits/read":
            self.requests.append((method, params))
            return {
                "accountId": self.snapshot_id,
                "ordinaryUsageAllowed": self.used < 100,
                "rateLimits": {
                    "limitId": "codex",
                    "secondary": {"usedPercent": self.used, "resetsAt": 1900000000, "windowDurationMins": 10080},
                },
                "rateLimitResetCredits": {"availableCount": self.credits},
            }
        if method == "account/rateLimitResetCredit/consume":
            self.requests.append((method, params))
            self.credits -= 1
            self.used = 0
            return {"outcome": "reset"}
        return await super().request(method, params, **kwargs)

    quota_generation = 0

    async def request_reset(self, method: str, params: Any, *, generation: int, **kwargs: Any) -> dict[str, Any]:
        assert generation == self.quota_generation
        return await self.request(method, params, **kwargs)


@pytest.mark.parametrize(("auto_reset", "cutover"), [(False, False), (True, False), (True, True)])
@pytest.mark.asyncio
async def test_managed_start_at_the_weekly_limit_uses_a_reset(monkeypatch, tmp_path, provider_environment, auto_reset, cutover):
    del provider_environment
    set_connections(monkeypatch, "subscription")
    if cutover:
        from agent_toolkit._atk import usage_control
        from agent_toolkit._common import usage_allocation

        moved = usage_allocation.Cutover(source_revision="fixture", generation=1, members=("local",))
        assert usage_control.local_store().update_permissions(0, lambda _: (moved, ()))
    limit_policies.use(monkeypatch, "codex", wait="five-hour")
    row = {"codex_auto_reset": "true"} if auto_reset else {}
    config.save_mutable_settings({"account_settings": json.dumps({"codex:current-account": row})})
    client = _ExhaustedProviderClient()
    async with backend_with_client(monkeypatch, client) as backend:
        if not auto_reset:
            with pytest.raises(codex.StartCandidateUnavailable, match="ordinaryUsageAllowed=false"):
                await backend.start("上限時の起動", str(tmp_path))
            assert client.credits == 1
            return
        session = await backend.start("上限時の起動", str(tmp_path))
    methods = [method for method, _ in client.requests]
    assert methods.count("account/rateLimitResetCredit/consume") == 1
    assert methods.index("account/rateLimitResetCredit/consume") < methods.index("thread/start")
    assert session.codex_subscription_provider == "openai" and client.credits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["earliest", "expired", "other", "lost", "mismatch", "five-hour"])
async def test_expiring_right_requires_valid_week_and_observed_recovery(case):
    account = _Account()
    sent = []
    now = time.time()

    async def rpc(method, params):
        if method == "account/read":
            return {"account": {"type": "chatgpt", "planType": "business"}, "workspaceRouting": {"chatgptAccountId": "known"}}
        if method == "account/rateLimits/read":
            raw = account.limits()
            raw.update(accountId="wrong" if case == "mismatch" else "known", ordinaryUsageAllowed=account.used < 100)
            if case == "five-hour":
                raw["rateLimits"]["secondary"]["windowDurationMins"] = 300
            items = [
                {
                    "id": "early",
                    "status": "available",
                    "resetType": "other" if case == "other" else "codexRateLimits",
                    "expiresAt": now - 5 if case == "expired" else now + 60,
                }
            ]
            if case in ("earliest", "lost"):
                items.insert(0, items[0] | {"expiresAt": now + 120, "id": "late"})
                items.insert(0, items[0] | {"expiresAt": None, "id": "unknown"})
            raw["rateLimitResetCredits"]["credits"] = items
            return raw
        assert method == "account/rateLimitResetCredit/consume"
        sent.append(params["creditId"])
        result = account.consume(params["idempotencyKey"])
        if case == "lost":
            raise TimeoutError
        return {"outcome": result}

    result = await codex_auto_reset.reset_if_exhausted(rpc)
    expected = case in ("earliest", "lost")
    assert result.recovered == expected
    assert sent == (["early"] if expected else [])
    assert account.consumed == int(expected)


@pytest.mark.parametrize(
    ("observed", "authenticated", "consumed"), [("true", "false", 0), ("false", "true", 1), ("true", "true", 1)]
)
@pytest.mark.asyncio
async def test_reset_permission_follows_the_authenticated_account(monkeypatch, observed, authenticated, consumed):
    from agent_toolkit._atk import config_resolution

    rows = {"codex:observed": {"codex_auto_reset": observed}, "codex:authenticated": {"codex_auto_reset": authenticated}}
    config.save_mutable_settings({"account_settings": json.dumps(rows)})
    monkeypatch.setattr(config_resolution, "current_account", lambda engine: f"{engine}:observed")
    assert config.codex_auto_reset_enabled() is (observed == "true")
    account = _Account()

    async def rpc(method, params):
        if method == "account/read":
            routing = {"chatgptAccountId": "authenticated"}
            return {"account": {"type": "chatgpt", "planType": "business"}, "workspaceRouting": routing}
        if method == "account/rateLimits/read":
            return account.limits() | {"accountId": "authenticated", "ordinaryUsageAllowed": account.used < 100}
        assert method == "account/rateLimitResetCredit/consume"
        return {"outcome": account.consume(params["idempotencyKey"])}

    result = await codex_auto_reset.reset_if_exhausted(rpc, verify_permission=True)
    assert account.consumed == consumed and result.recovered is bool(consumed)


@pytest.mark.parametrize(
    "weekly_only", [(False, False), (True, True), (False, True)], ids=["both-windows", "weekly-only", "becomes-weekly-only"]
)
@pytest.mark.parametrize("recovered", [False, True], ids=["still-exhausted", "early-recovery"])
@pytest.mark.asyncio
async def test_early_recovery_releases_the_wait_without_using_a_right(tmp_path, monkeypatch, recovered, weekly_only) -> None:
    from agent_toolkit._common import codex_usage_limit

    _settings(False)
    limit_policies.use(monkeypatch, "codex", wait="always")
    scheduled = int(time.time()) + 3 * 86400
    monkeypatch.setattr(
        codex_usage_limit, "from_thread", lambda *_a, **_kw: codex_usage_limit.UsageLimitState(scheduled, "seven_day")
    )
    async with harness.environment(tmp_path, monkeypatch) as (owner, backend, clients):
        _record(10.0)
        session = await backend.start("作業", str(tmp_path))
        [client] = clients
        client.weekly_usage, client.weekly_resets_at, client.reset_credits = 100, scheduled, 1
        client.weekly_only = weekly_only[0]
        client.emit("turn/completed", _limit_failure(session))
        loop = asyncio.get_running_loop()
        await harness.until(backend, lambda: session.usage_limit_resume_at is not None)
        resume_at = session.usage_limit_resume_at
        assert resume_at is not None and resume_at > loop.time() + 86400
        client.weekly_only = weekly_only[1]
        if recovered:
            client.weekly_usage, client.weekly_resets_at = 0, scheduled + 4 * 86400
        earlier = set(backend._background_tasks)
        await owner._process_auto_resume()
        (recheck,) = backend._background_tasks - earlier
        await recheck
        assert _count(client, "account/rateLimitResetCredit/consume") == 0
        assert client.reset_credits == 1, "権利の在庫は変わらない"
        released = session.usage_limit_resume_at is not None and session.usage_limit_resume_at <= loop.time()
        assert released is recovered
        reads = _count(client, "account/rateLimits/read")
        await owner._process_auto_resume()
        assert _count(client, "account/rateLimits/read") == reads, "照会は鮮度の間隔ごとに1回"
        if recovered:
            await owner._process_auto_resume()
            assert _count(client, "turn/start") == 2
            assert session.status == "running"


@pytest.mark.asyncio
async def test_five_hour_exhaustion_alone_does_not_use_the_weekly_reset(tmp_path, monkeypatch) -> None:
    from agent_toolkit._common import codex_usage_limit

    _settings(True)
    limit_policies.use(monkeypatch, "codex", wait="never")
    monkeypatch.setattr(
        codex_usage_limit,
        "from_thread",
        lambda *_a, **_kw: codex_usage_limit.UsageLimitState(int(time.time()) + 3600, "five_hour"),
    )
    async with harness.environment(tmp_path, monkeypatch) as (_owner, backend, clients):
        _record(10.0)
        session = await backend.start("作業", str(tmp_path))
        [client] = clients
        client.weekly_usage, client.reset_credits = 50, 1
        client.emit("turn/completed", _limit_failure(session))
        await harness.until(backend, lambda: session.result_available)
        assert session.error["usageLimit"]["type"] == "five_hour"
        assert _count(client, "account/rateLimitResetCredit/consume") == 0
        assert client.reset_credits == 1

    account = _Account(used=50)
    sent: list[str] = []

    async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "account/rateLimits/read":
            raw = account.limits()
            raw["rateLimits"]["primary"] = {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1899990000}
            return raw
        sent.append(method)
        return await _terminal(account)(method, params)

    result = await codex_auto_reset.reset_if_exhausted(rpc)
    assert "account/rateLimitResetCredit/consume" not in sent and account.consumed == 0
    assert not result.recovered and result.outcome is None


def _save_hold(window_end: float | None, *, account: str = "known") -> None:
    from agent_toolkit._atk import usage_control
    from agent_toolkit._common import usage_allocation

    store = usage_control.local_store()
    hold = usage_allocation.ResetHold(account=account, window_end=window_end) if window_end is not None else None
    decision = usage_allocation.Decision(reason="fixture", next_review_at=time.time() + 600, reset_hold=hold)
    store.commit(decision)


@pytest.mark.parametrize(
    ("case", "consumed"),
    [
        ("hold", 0),
        ("hold_with_jittered_window", 0),
        ("hold_after_observation_changed", 0),
        ("hold_after_review_expired", 0),
        ("other_window", 1),
        ("other_account", 1),
        ("replaced_without_hold", 1),
        ("none", 1),
    ],
)
@pytest.mark.asyncio
async def test_hold_keeps_the_right_for_the_same_weekly_window(monkeypatch, case, consumed):
    from agent_toolkit._atk import usage_control
    from agent_toolkit._common import usage_allocation

    config.save_mutable_settings({"account_settings": json.dumps({"codex:known": {"codex_auto_reset": "true"}})})
    account = _Account()
    if case != "none":
        window_end = account.resets_at + {"other_window": 86400, "hold_with_jittered_window": 1}.get(case, 0)
        _save_hold(window_end, account="other" if case == "other_account" else "known")
    if case == "hold_after_observation_changed":
        store = usage_control.local_store()
        row = usage_allocation.Observation(engine="codex", account="known", observed_at=time.time())
        limit_policies.seed(store, permissions=(), observations=(row,))
    if case == "hold_after_review_expired":
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + 3600)
    if case == "replaced_without_hold":
        _save_hold(None)
    sent = []

    async def rpc(method, params):
        if method == "account/read":
            return {"account": {"type": "chatgpt", "planType": "business"}, "workspaceRouting": {"chatgptAccountId": "known"}}
        if method == "account/rateLimits/read":
            return account.limits() | {"accountId": "known", "ordinaryUsageAllowed": account.used < 100}
        assert method == "account/rateLimitResetCredit/consume"
        sent.append(params)
        return {"outcome": account.consume(params["idempotencyKey"])}

    result = await codex_auto_reset.reset_if_exhausted(rpc, verify_permission=True)
    assert len(sent) == consumed
    assert result.recovered is bool(consumed)
    if not consumed:
        assert "温存" in result.diagnostic


@pytest.mark.parametrize("jitter", [1, -1])
def test_idempotency_key_ignores_jitter_of_the_same_window(jitter):
    resets_at = 1_799_193_339 - 1_799_193_339 % 3600 + 600
    key = codex_auto_reset.idempotency_key("known", resets_at)
    assert codex_auto_reset.idempotency_key("known", resets_at + jitter) == key
    assert codex_auto_reset.idempotency_key("known", resets_at + 86400) != key
    assert codex_auto_reset.idempotency_key("other", resets_at) != key


@pytest.mark.parametrize(("limit_type", "ended"), [("five_hour", True), ("seven_day", False)])
@pytest.mark.asyncio
async def test_child_completion_ends_a_turn_stopped_by_a_limit_without_reset(
    tmp_path, monkeypatch, limit_type: str, ended: bool
) -> None:
    from agent_toolkit._common import codex_usage_limit

    _settings(True)
    limit_policies.use(monkeypatch, "codex", wait="never")
    limit = codex_usage_limit.UsageLimitState(int(time.time()) + 3600, limit_type)
    monkeypatch.setattr(codex_usage_limit, "from_thread", lambda *_a, **_kw: limit)
    async with harness.environment(tmp_path, monkeypatch) as (_owner, backend, clients):
        _record(10.0)
        session = await backend.start("作業", str(tmp_path))
        error = {"codexErrorInfo": "usageLimitExceeded"}
        session.hold_result(
            turn_state.BackgroundWait({"status": "failed", "agent_message": "途中の応答", "error": error}, None)
        )
        assert await backend.ended_by_connection(session) is ended
        session.clear_hold()
        del clients
