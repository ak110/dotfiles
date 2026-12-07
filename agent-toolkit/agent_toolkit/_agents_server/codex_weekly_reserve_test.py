from __future__ import annotations

import asyncio
import json
import pathlib
import time

import pytest

from agent_toolkit._agents_server import backends, codex_weekly_reserve
from agent_toolkit._atk import config, usage_refresh
from agent_toolkit._common import codex_reserve, runtime_environment, storage_locations
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import codex_memory_app_server as harness
from agent_toolkit._testing.agents_server_support_common import FakeBackend, _install_backend, _manager_with_fake
from agent_toolkit._testing.codex_backend_support import _completed_turn

# pylint: disable=protected-access
pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _record(percent: float, plan: str = "promax", *, remaining: int = 7 * 86400 + 3600) -> None:
    # 既定は週の始めより前の観測で、経過0に切り詰めて閾値は設定どおりになる（余裕幅は週の経過で減る）。  # pyfltr: allow-comment
    now = time.time()
    bucket = {
        "limitId": "codex",
        "secondary": {"usedPercent": percent, "windowDurationMins": 10080, "resetsAt": int(now) + remaining},
    }
    if plan:
        bucket["planType"] = plan
    usage_refresh.record_codex({"rateLimits": bucket}, account="reserve-test", contract=plan, observed_at=now)


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.asyncio
async def test_overlapping_reserve_reads_share_only_the_pending_refresh(monkeypatch, failed) -> None:
    reads = 0
    launched = 0
    release = asyncio.Event()
    value = None

    def observed(**_kwargs):
        return value

    async def run(operation, *_args):
        nonlocal reads
        reads += 1
        if reads == 8:
            asyncio.get_running_loop().call_soon(release.set)
        return operation()

    async def refresh():
        nonlocal launched, value
        launched += 1
        await release.wait()
        if not failed:
            value = codex_reserve.Reserve("promax", 95, 95, None, time.time())

    monkeypatch.setattr(codex_reserve, "observed", observed)
    monkeypatch.setattr(codex_weekly_reserve, "run_file_operation", run)
    monkeypatch.setattr(codex_weekly_reserve, "refresh", refresh)
    snapshots = await asyncio.gather(*(codex_weekly_reserve.current() for _ in range(8)))
    assert launched == 1
    assert snapshots == [value] * 8
    assert await codex_weekly_reserve.current() == value
    assert launched == (2 if failed else 1)


@pytest.mark.asyncio
async def test_refresh_waiters_cancel_independently_and_last_waiter_reaps(monkeypatch) -> None:
    launched = 0
    started = asyncio.Event()
    finished = asyncio.Event()

    async def refresh():
        nonlocal launched
        launched += 1
        started.set()
        try:
            await asyncio.Future()
        finally:
            finished.set()

    monkeypatch.setattr(codex_weekly_reserve, "refresh", refresh)
    first = asyncio.create_task(codex_weekly_reserve._refresh_once())
    await started.wait()
    second = asyncio.create_task(codex_weekly_reserve._refresh_once())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert launched == 1 and not finished.is_set()
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    assert finished.is_set()


@pytest.mark.asyncio
async def test_reserve_refresh_does_not_share_different_state_directories(monkeypatch, tmp_path) -> None:
    launched = []
    release = asyncio.Event()

    async def refresh():
        launched.append(storage_locations.home())
        if len(launched) == 2:
            release.set()
        await release.wait()

    async def call(home):
        caller = runtime_environment.CallerContext({"HOME": str(home), "USERPROFILE": str(home)}, cwd=tmp_path)
        with runtime_environment.bind(caller):
            await codex_weekly_reserve._refresh_once()

    monkeypatch.setattr(codex_weekly_reserve, "refresh", refresh)
    await asyncio.wait_for(asyncio.gather(call(tmp_path / "left"), call(tmp_path / "right")), timeout=5)
    assert sorted(launched) == [tmp_path / "left", tmp_path / "right"]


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


@pytest.mark.parametrize(("settings", "threshold"), [({}, 95.0), ({"codex_worker_quota_margin_percent": "20"}, 80.0)])
@pytest.mark.asyncio
async def test_check_start_threshold_follows_margin_setting(settings, threshold) -> None:
    config.save_mutable_settings({"account_settings": json.dumps({"codex:reserve-test": settings})})
    _record(threshold - 0.5)
    await codex_weekly_reserve.check_start("execute")
    _record(threshold)
    with pytest.raises(backends.StartCandidateUnavailable, match=f"閾値={threshold:g}%"):
        await codex_weekly_reserve.check_start("execute")


@pytest.mark.asyncio
async def test_disabled_reserve_stops_neither_start_nor_reply(monkeypatch, tmp_path) -> None:
    config.save_mutable_settings(
        {"account_settings": json.dumps({"codex:reserve-test": {"codex_worker_quota_guard": "false"}})}
    )
    _record(100.0)
    await codex_weekly_reserve.check_start("execute")
    await codex_weekly_reserve.check_reply(subscription=True)
    monkeypatch.setattr(
        config,
        "parse_unresolved_model_candidates",
        lambda *_a, **_kw: [("codex", "gpt-test", "high"), ("claude", "fallback", "medium")],
    )
    async with _manager_with_fake("claude") as (manager, claude):
        codex = FakeBackend(manager.sessions, "codex", "reply_started")
        _install_backend(manager, "codex", codex)
        result = await manager.start("execute", "作業", str(tmp_path))
    assert result["engine"] == "codex"
    assert codex.start_calls and not claude.start_calls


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


@pytest.mark.parametrize(("remaining_days", "threshold"), [(3.5, 100 - 5 * (0.4 / 0.9)), (0.5, 100.0)])
@pytest.mark.asyncio
async def test_check_start_threshold_decays_with_week_elapsed(remaining_days, threshold) -> None:
    _record(threshold - 0.5, remaining=int(remaining_days * 86400))
    await codex_weekly_reserve.check_start("execute")
    reserve = codex_reserve.observed()
    assert reserve is not None
    assert reserve.threshold == pytest.approx(threshold, abs=0.05), "週の半ばは余裕の約44%、90%経過の後は0を残す"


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
