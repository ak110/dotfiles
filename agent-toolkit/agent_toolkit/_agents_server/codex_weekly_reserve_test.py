from __future__ import annotations

import pathlib
import time

import pytest

from agent_toolkit._agents_server import backends, codex_weekly_reserve
from agent_toolkit._atk import config, usage_refresh
from agent_toolkit._common import codex_reserve
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import codex_memory_app_server as harness
from agent_toolkit._testing.agents_server_support_common import FakeBackend, _install_backend, _manager_with_fake
from agent_toolkit._testing.codex_backend_support import _completed_turn

# pylint: disable=protected-access
pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _record(percent: float, plan: str = "promax") -> None:
    now = time.time()
    bucket = {
        "limitId": "codex",
        "secondary": {"usedPercent": percent, "windowDurationMins": 10080, "resetsAt": int(now) + 86400},
    }
    if plan:
        bucket["planType"] = plan
    usage_refresh.record_codex({"rateLimits": bucket}, account="reserve-test", contract=plan, observed_at=now)


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        ("promax", 95.0),
        ("pro", 87.5),
        ("prolite", 75.0),
        ("self_serve_business_prolite", 75.0),
        ("self_serve_business_pro", 87.5),
        ("self_serve_business_promax", 95.0),
        ("plus", 50.0),
        ("go", 50.0),
        ("", 50.0),
        (None, 50.0),
    ],
)
def test_threshold_follows_plan_with_floor(plan, expected) -> None:
    assert codex_reserve.threshold(plan) == expected


@pytest.mark.parametrize(("plan", "below", "reached"), [("plus", 49.0, 50.0), ("", 49.0, 50.0)])
def test_plus_and_unknown_plan_reserve_half(plan, below, reached) -> None:
    _record(below, plan)
    reserve = codex_reserve.observed()
    assert reserve is not None and reserve.threshold == 50.0 and not reserve.reached
    _record(reached, plan)
    reserve = codex_reserve.observed()
    assert reserve is not None and reserve.reached


@pytest.mark.asyncio
async def test_check_start_blocks_codex_only_at_threshold() -> None:
    await codex_weekly_reserve.check_start("execute")
    _record(94.0)
    await codex_weekly_reserve.check_start("execute")
    _record(95.0)
    with pytest.raises(backends.StartCandidateUnavailable) as raised:
        await codex_weekly_reserve.check_start("execute")
    assert raised.value.scope == "launch_engine"
    assert "閾値=95%" in str(raised.value)


@pytest.mark.asyncio
async def test_manager_skips_codex_candidate_at_threshold(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        config,
        "parse_unresolved_model_candidates",
        lambda *_a, **_kw: [("codex", "gpt-test", "high"), ("claude", "fallback", "medium")],
    )
    _record(95.0)
    async with _manager_with_fake("claude") as (manager, claude):
        codex = FakeBackend(manager.sessions, "codex", "reply_started")
        _install_backend(manager, "codex", codex)
        result = await manager.start("execute", "作業", str(tmp_path))
    assert result["engine"] == "claude"
    assert not codex.start_calls and claude.start_calls


def _turn_starts(client: harness.MemoryAppServer) -> int:
    return sum(method == "turn/start" for method, _ in client.requests)


@pytest.mark.parametrize(("percent", "blocked"), [(94.0, False), (95.0, True)])
@pytest.mark.asyncio
async def test_reply_to_finished_turn_stops_at_threshold(tmp_path, monkeypatch, percent, blocked) -> None:
    async with harness.environment(tmp_path, monkeypatch) as (_owner, backend, clients):
        session = await backend.start("作業", str(tmp_path))
        [client] = clients
        client.emit("turn/completed", _completed_turn(session)["params"])
        await harness.until(backend, lambda: session.turn_completed)
        before = _turn_starts(client)
        _record(percent)
        if blocked:
            with pytest.raises(ActionableError, match="新しいturnを開始していない"):
                await backend.send_message(session, "続き")
            assert _turn_starts(client) == before
        else:
            response = await backend.send_message(session, "続き")
            assert response["delivery"] == "reply_started"
            assert _turn_starts(client) == before + 1


@pytest.mark.asyncio
async def test_steer_into_running_turn_is_not_stopped(tmp_path, monkeypatch) -> None:
    async with harness.environment(tmp_path, monkeypatch) as (_owner, backend, clients):
        session = await backend.start("作業", str(tmp_path))
        [client] = clients
        _record(99.0)
        await backend.send_message(session, "追加の指示")
        assert any(method == "turn/steer" for method, _ in client.requests)
        assert _turn_starts(client) == 1


@pytest.mark.asyncio
async def test_codex_api_key_only_defers_to_pass2_payg(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_toolkit._agents_server import backends, codex_providers
    from agent_toolkit._atk import config as atk_config
    from agent_toolkit._atk import config_resolution

    atk_config.save_mutable_settings(
        {
            "codex_payg_provider": "openai",
            "codex_payg_weekly_budget_usd": "50",
        }
    )

    async def fake_request(method: str, _params: dict[str, object]) -> dict[str, object]:
        if method == "config/read":
            return {"config": {"model_providers": {"openai": {"requires_openai_auth": True}}}}
        if method == "account/read":
            return {"account": {"type": "apiKey"}}
        return {}

    monkeypatch.setattr(codex_providers.codex_fast_mode, "observe_selection_auth", lambda *_a, **_kw: _noop())
    with config_resolution.payg_mode_scope("exclude"):
        with pytest.raises(backends.StartCandidateUnavailable) as exc_info:
            await codex_providers.select(fake_request, str(tmp_path), role="delegate")
        assert exc_info.value.scope == "launch_engine"

    with config_resolution.payg_mode_scope("only"):
        selection = await codex_providers.select(fake_request, str(tmp_path), role="delegate")
    assert selection.primary == "openai"
    assert selection.subscription is False


async def _noop() -> None:
    return None
