"""模擬RPCと専用状態領域でreset消費の境界・排他・冪等性を検証する。

RPC標本: https://learn.chatgpt.com/docs/app-server のアカウント・利用枠・earned reset節
（2026-11-05取得）。実在アカウントとcreditには接続しない。
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from agent_toolkit._agents_server import codex_auto_reset, codex_quota, codex_reset, codex_rpc, state
from agent_toolkit._agents_server.codex_auto_reset import check_auto_reset
from agent_toolkit._agents_server.codex_manager_contract import CodexManager
from agent_toolkit._common import state_paths, usage_observation


class _RPC:
    def __init__(self, used: float = 100, count: int = 1) -> None:
        self.account: dict[str, Any] = {"account": {"type": "chatgpt", "email": "example@example.invalid"}}
        self.limits: dict[str, Any] = {
            "rateLimits": {
                "limitId": "codex",
                "primary": None,
                "secondary": {"usedPercent": used, "windowDurationMins": 10080, "resetsAt": 1900000000},
            },
            "rateLimitResetCredits": {"availableCount": count, "credits": None},
        }
        self.outcomes: list[str | Exception] = ["reset"]
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.entered = asyncio.Event()
        self.release: asyncio.Event | None = None
        self.refresh_error = False
        self.refreshed = {
            "rateLimits": {
                "limitId": "codex",
                "primary": None,
                "secondary": {"usedPercent": 0, "windowDurationMins": 10080, "resetsAt": 1900000000},
            }
        }

    async def __call__(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, dict(params)))
        if method == "account/read":
            assert params == {"refreshToken": False}
            return copy.deepcopy(self.account)
        if method == "account/rateLimits/read":
            assert not params
            if self.calls[-2:][0][0] == "account/rateLimitResetCredit/consume":
                if self.refresh_error:
                    raise OSError("refresh lost")
                return copy.deepcopy(self.refreshed)
            return copy.deepcopy(self.limits)
        assert method == "account/rateLimitResetCredit/consume"
        uuid.UUID(params["idempotencyKey"])
        self.entered.set()
        if self.release is not None:
            await self.release.wait()
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return {"outcome": outcome}

    @property
    def consumptions(self) -> list[dict[str, Any]]:
        return [params for method, params in self.calls if method == "account/rateLimitResetCredit/consume"]


@pytest.fixture(autouse=True)
def _confirmed_shared_boundary(monkeypatch):
    monkeypatch.setattr(codex_auto_reset.reset_reservations, "reserve_weekly", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(codex_auto_reset.reset_reservations, "finish", lambda *_args: None)


@pytest.mark.asyncio
async def test_disabled_configuration_still_reads_limits(tmp_path):
    rpc = _RPC()
    result = await check_auto_reset(rpc, state_dir=tmp_path, configured=False, shared_notes=tmp_path)
    assert result.rate_limits == rpc.limits
    assert not result.reset_confirmed
    assert not rpc.consumptions


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.asyncio
async def test_periodic_reset_does_not_use_a_prediction_from_an_earlier_generation(tmp_path, monkeypatch, changed):
    rpc = _RPC(used=95)
    rpc.account["account"]["planType"] = "pro"
    rpc.account["workspaceRouting"] = {"chatgptAccountId": "fixture"}
    monkeypatch.setattr(codex_auto_reset.time, "time", lambda: 1_899_999_000)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    monkeypatch.setattr(codex_auto_reset, "enabled", lambda: True)
    monkeypatch.setattr(codex_auto_reset.reset_reservations, "shared_notes", lambda: tmp_path)
    monkeypatch.setattr(usage_observation, "weekly_prediction", lambda **_fields: (0.1, 0.1, 1_900_000_000))

    class Peer:
        quota_generation = 0
        quota_binding = codex_quota.Binding("fixture", "pro", codex_quota.Position(0, 0, 0), "codex:secondary")
        sequence = 0

        async def request_quota(self, method, params, *, on_sent):
            start = codex_quota.Position(self.quota_generation, self.sequence, 0)
            on_sent()
            result = await rpc(method, params)
            self.sequence += 1
            if changed and method == "account/rateLimits/read":
                self.quota_generation += 1
            return codex_quota.Read(result, start, codex_quota.Position(self.quota_generation, self.sequence, 0))

        async def request_reset(self, method, params, *, generation, on_sent):
            assert generation == self.quota_generation
            on_sent()
            return await rpc(method, params)

    class Runner(codex_reset.CodexResetMixin):
        def _owned_client(self, _session):
            return peer

        def _auto_reset_eligible(self, session):
            del session  # noqa
            return True

        @staticmethod
        def _apply_auto_reset_result(session, result):
            del session, result  # noqa

        def schedule_archive(self, _session):
            pass

        async def _notify_waiters(self):
            pass

    peer = Peer()
    runner = cast(CodexManager, Runner())
    session = state.SessionState("fixture", str(tmp_path), engine="codex")
    await runner._check_auto_reset(  # pylint: disable=protected-access
        session, cast(codex_rpc.JsonRpcProcess, peer), session.turn_seq
    )
    assert len(rpc.consumptions) == (0 if changed else 1)
    assert rpc.calls[:2] == [("account/read", {"refreshToken": False}), ("account/rateLimits/read", {})]


@pytest.mark.parametrize("active,reset", [(False, 1900000000), (True, 200)])
@pytest.mark.asyncio
async def test_idle_or_near_natural_recovery_does_not_spend(tmp_path, monkeypatch, active, reset):
    monkeypatch.setattr(codex_auto_reset.time, "time", lambda: 100.0)
    rpc = _RPC(used=100)
    rpc.limits["rateLimits"]["secondary"]["resetsAt"] = reset
    assert not (
        await check_auto_reset(rpc, state_dir=tmp_path, configured=True, shared_notes=tmp_path, active=active)
    ).reset_confirmed
    assert not rpc.consumptions


async def _check_permitted(rpc: _RPC, *, state_dir: Path, **kwargs: Any) -> codex_auto_reset.AutoResetResult:
    return await check_auto_reset(rpc, state_dir=state_dir, configured=True, shared_notes=state_dir, **kwargs)


@pytest.mark.parametrize(("used", "count", "expected"), [(89, 1, False), (99, 1, False), (100, 1, True), (100, 0, False)])
@pytest.mark.asyncio
async def test_threshold_and_inventory(tmp_path: Path, used: float, count: int, expected: bool) -> None:
    rpc = _RPC(used, count)
    result = await _check_permitted(rpc, state_dir=tmp_path)
    assert result.reset_confirmed is expected
    assert len(rpc.consumptions) == int(expected)
    assert result.rate_limits == (rpc.refreshed if expected else rpc.limits)
    if expected:
        assert rpc.calls[-1][0] == "account/rateLimits/read"


@pytest.mark.parametrize("outcome", ["nothingToReset", "noCredit"])
@pytest.mark.asyncio
async def test_definitive_non_consumption_closes_attempt(tmp_path: Path, outcome: str) -> None:
    rpc = _RPC()
    rpc.outcomes = [outcome, "reset"]
    first = await _check_permitted(rpc, state_dir=tmp_path)
    assert not first.reset_confirmed
    assert first.outcome == outcome
    second = await _check_permitted(rpc, state_dir=tmp_path)
    assert second.reset_confirmed
    assert rpc.consumptions[0]["idempotencyKey"] != rpc.consumptions[1]["idempotencyKey"]


@pytest.mark.asyncio
async def test_unknown_consumption_reuses_persisted_key_even_without_inventory(tmp_path: Path) -> None:
    rpc = _RPC()
    rpc.outcomes = [OSError("response lost"), "alreadyRedeemed"]
    with pytest.raises(OSError, match="response lost"):
        await _check_permitted(rpc, state_dir=tmp_path)
    rpc.limits["rateLimitResetCredits"]["availableCount"] = 0
    rpc.limits["rateLimits"]["secondary"]["usedPercent"] = 0
    result = await _check_permitted(rpc, state_dir=tmp_path)
    assert result.reset_confirmed
    assert result.outcome == "alreadyRedeemed"
    assert result.rate_limits == rpc.refreshed
    assert rpc.consumptions[0] == rpc.consumptions[1]


@pytest.mark.asyncio
async def test_successful_window_is_not_consumed_again_with_stale_limits(tmp_path: Path) -> None:
    rpc = _RPC()
    assert (await _check_permitted(rpc, state_dir=tmp_path)).reset_confirmed
    assert (await _check_permitted(rpc, state_dir=tmp_path)).reset_confirmed
    assert len(rpc.consumptions) == 1
    paths = list((tmp_path / "agents-server" / "codex-auto-reset").glob("*.json"))
    assert len(paths) == 1
    assert "example@example.invalid" not in paths[0].read_text(encoding="utf-8")
    assert "example" not in paths[0].name
    rpc.limits["rateLimits"]["secondary"]["resetsAt"] += 604800
    rpc.outcomes = ["reset"]
    assert (await _check_permitted(rpc, state_dir=tmp_path)).reset_confirmed
    assert rpc.consumptions[0]["idempotencyKey"] != rpc.consumptions[1]["idempotencyKey"]


@pytest.mark.asyncio
async def test_refresh_failure_preserves_success_guard(tmp_path: Path) -> None:
    rpc = _RPC()
    rpc.refresh_error = True
    result = await _check_permitted(rpc, state_dir=tmp_path)
    assert result.reset_confirmed and result.rate_limits is None
    assert "refresh lost" in result.diagnostic
    rpc.limits = rpc.refreshed
    assert (await _check_permitted(rpc, state_dir=tmp_path)).reset_confirmed
    assert len(rpc.consumptions) == 1


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.asyncio
async def test_two_servers_and_cancellation_release_lock(tmp_path: Path, cancel: bool) -> None:
    first, second = _RPC(), _RPC()
    first.release = asyncio.Event()
    task = asyncio.create_task(_check_permitted(first, state_dir=tmp_path))
    try:
        await asyncio.wait_for(first.entered.wait(), timeout=5)
        result = await _check_permitted(second, state_dir=tmp_path)
        assert not result.reset_confirmed
        assert not second.calls
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            second.outcomes = ["alreadyRedeemed"]
        else:
            first.release.set()
            assert (await task).reset_confirmed
        resumed = await _check_permitted(second, state_dir=tmp_path)
        assert resumed.reset_confirmed
        assert len(second.consumptions) == int(cancel)
        if cancel:
            assert first.consumptions == second.consumptions
    finally:
        first.release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_timeout_keeps_attempt_for_next_check(tmp_path: Path) -> None:
    rpc = _RPC()
    rpc.release = asyncio.Event()
    with pytest.raises(TimeoutError):
        await _check_permitted(rpc, state_dir=tmp_path, rpc_timeout=0.02)
    assert rpc.entered.is_set()
    rpc.release.set()
    rpc.outcomes = ["alreadyRedeemed"]
    assert (await _check_permitted(rpc, state_dir=tmp_path)).reset_confirmed
    assert rpc.consumptions[0] == rpc.consumptions[1]


@pytest.mark.parametrize("account", [None, {"type": "apiKey"}, {"type": "bedrock"}, {"type": "chatgpt", "email": None}])
@pytest.mark.asyncio
async def test_unidentified_accounts_never_consume(tmp_path: Path, account: dict[str, Any] | None) -> None:
    rpc = _RPC()
    rpc.account = {"account": account}
    result = await _check_permitted(rpc, state_dir=tmp_path)
    assert not result.reset_confirmed
    assert result.diagnostic
    assert not rpc.consumptions


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("usedPercent", True),
        ("usedPercent", -1),
        ("usedPercent", 101),
        ("usedPercent", float("nan")),
        ("usedPercent", "99"),
        ("windowDurationMins", True),
        ("resetsAt", True),
        ("resetsAt", 0),
    ],
)
@pytest.mark.asyncio
async def test_invalid_window_never_consumes(tmp_path: Path, field: str, value: Any) -> None:
    rpc = _RPC()
    rpc.limits["rateLimits"]["secondary"][field] = value
    with pytest.raises(ValidationError):
        await _check_permitted(rpc, state_dir=tmp_path)
    assert not rpc.consumptions


@pytest.mark.parametrize("count", [True, -1, "1", 1.5])
@pytest.mark.asyncio
async def test_invalid_inventory_never_consumes(tmp_path: Path, count: Any) -> None:
    rpc = _RPC()
    rpc.limits["rateLimitResetCredits"]["availableCount"] = count
    with pytest.raises(ValidationError):
        await _check_permitted(rpc, state_dir=tmp_path)
    assert not rpc.consumptions


@pytest.mark.asyncio
async def test_multi_bucket_selects_codex_and_passes_available_credit(tmp_path: Path) -> None:
    rpc = _RPC()
    codex = copy.deepcopy(rpc.limits["rateLimits"])
    rpc.limits["rateLimits"]["secondary"]["usedPercent"] = 0
    rpc.limits["rateLimitsByLimitId"] = {"codex": codex}
    rpc.limits["rateLimitResetCredits"]["credits"] = [{"id": "credit-1", "resetType": "codexRateLimits", "status": "available"}]
    assert (await _check_permitted(rpc, state_dir=tmp_path)).reset_confirmed
    assert rpc.consumptions[0]["creditId"] == "credit-1"


@pytest.mark.asyncio
async def test_unused_formats_do_not_block_selection_or_refresh(tmp_path: Path) -> None:
    rpc = _RPC()
    codex = copy.deepcopy(rpc.limits["rateLimits"])
    codex["primary"] = {"usedPercent": "unknown", "windowDurationMins": 300, "resetsAt": None}
    other = {"limitId": "other", "secondary": {"usedPercent": "n/a", "windowDurationMins": True}}
    rpc.limits = {
        "rateLimitsByLimitId": {"codex": codex, "other": other},
        "rateLimitResetCredits": {
            "availableCount": 1,
            "credits": [
                {"id": "", "resetType": "otherRateLimits", "status": "available"},
                {"id": None, "resetType": "codexRateLimits", "status": "redeemed"},
                "not a credit",
                {"id": "credit-1", "resetType": "codexRateLimits", "status": "available"},
            ],
        },
    }
    refreshed = copy.deepcopy(rpc.limits)
    refreshed["rateLimitsByLimitId"]["codex"]["secondary"]["usedPercent"] = 0
    rpc.refreshed = refreshed
    result = await _check_permitted(rpc, state_dir=tmp_path)
    assert result.reset_confirmed
    assert result.rate_limits == refreshed
    assert [params.get("creditId") for params in rpc.consumptions] == ["credit-1"]


@pytest.mark.asyncio
async def test_non_chatgpt_account_details_are_not_validated(tmp_path: Path) -> None:
    rpc = _RPC()
    rpc.account = {"account": {"type": "apiKey", "email": 123}}
    result = await _check_permitted(rpc, state_dir=tmp_path)
    assert not result.reset_confirmed and result.diagnostic
    assert not rpc.consumptions


@pytest.mark.parametrize("change", ["chatgpt_email", "selected_credit_id", "codex_window_duration", "bucket_shape", "limit_id"])
@pytest.mark.asyncio
async def test_values_used_for_selection_or_consumption_are_still_validated(tmp_path: Path, change: str) -> None:
    rpc = _RPC()
    if change == "chatgpt_email":
        rpc.account = {"account": {"type": "chatgpt", "email": 123}}
    elif change == "selected_credit_id":
        rpc.limits["rateLimitResetCredits"]["credits"] = [{"id": "", "resetType": "codexRateLimits", "status": "available"}]
    elif change == "codex_window_duration":
        rpc.limits["rateLimits"]["primary"] = {"usedPercent": 0, "windowDurationMins": "300", "resetsAt": 1}
    elif change == "bucket_shape":
        rpc.limits["rateLimitsByLimitId"] = {"codex": "not a bucket"}
    else:
        rpc.limits["rateLimits"]["limitId"] = 1
    with pytest.raises(ValidationError):
        await _check_permitted(rpc, state_dir=tmp_path)
    assert not rpc.consumptions


@pytest.mark.parametrize("change", ["other_bucket", "no_weekly", "missing_bucket", "missing_inventory"])
@pytest.mark.asyncio
async def test_ineligible_limits_do_not_consume(tmp_path: Path, change: str) -> None:
    rpc = _RPC()
    if change == "other_bucket":
        rpc.limits["rateLimits"]["limitId"] = "codex_other"
    elif change == "no_weekly":
        rpc.limits["rateLimits"]["secondary"]["windowDurationMins"] = 300
    elif change == "missing_bucket":
        rpc.limits["rateLimitsByLimitId"] = {}
    else:
        rpc.limits["rateLimitResetCredits"] = None
    result = await _check_permitted(rpc, state_dir=tmp_path)
    assert not result.reset_confirmed
    assert not rpc.consumptions


@pytest.mark.asyncio
async def test_invalid_consume_outcome_preserves_pending_key(tmp_path: Path) -> None:
    rpc = _RPC()
    rpc.outcomes = ["unknown", "alreadyRedeemed"]
    with pytest.raises(ValidationError):
        await _check_permitted(rpc, state_dir=tmp_path)
    assert (await _check_permitted(rpc, state_dir=tmp_path)).reset_confirmed
    assert rpc.consumptions[0] == rpc.consumptions[1]


@pytest.mark.parametrize("corruption", ["not json", "{}", '{"resets_at": true}'])
@pytest.mark.asyncio
async def test_corrupt_state_is_not_empty_state(tmp_path: Path, corruption: str) -> None:
    rpc = _RPC()
    rpc.outcomes = [OSError("response lost")]
    with pytest.raises(OSError):
        await _check_permitted(rpc, state_dir=tmp_path)
    path = next((tmp_path / "agents-server" / "codex-auto-reset").glob("*.json"))
    path.write_text(corruption, encoding="utf-8")
    rpc.calls.clear()
    with pytest.raises((json.JSONDecodeError, ValidationError)):
        await _check_permitted(rpc, state_dir=tmp_path)
    assert not rpc.consumptions
