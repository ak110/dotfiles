from __future__ import annotations

import asyncio
import datetime
import json
import pathlib
import time

import pytest

from agent_toolkit._agents_server import (
    api_credits,
    backends,
    codex_weekly_reserve,
    launch_admission,
    launch_models,
    session_errors,
)
from agent_toolkit._atk import candidate_exclusions, config, config_resolution, usage_refresh, usage_review
from agent_toolkit._common import codex_reserve, runtime_environment, storage_locations, usage_allocation
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import codex_memory_app_server as harness
from agent_toolkit._testing import isolation, limit_policies
from agent_toolkit._testing.agents_server_support_common import FakeBackend, _install_backend, _manager_with_fake
from agent_toolkit._testing.codex_backend_support import _completed_turn
from agent_toolkit._testing.codex_provider_support import ProviderClient, backend_with_client

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")


@pytest.fixture(autouse=True)
def _reserve_like_promax(monkeypatch: pytest.MonkeyPatch) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=5)


def _record(percent: float, plan: str = "promax", *, remaining: int = 7 * 86400 + 3600) -> None:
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
    isolation.allow_usage_refresh(monkeypatch)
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

    async def fetch():
        nonlocal launched, value
        launched += 1
        await release.wait()
        if failed:
            raise RuntimeError("app-serverが応答しない")
        value = codex_reserve.Reserve("promax", 95, 95, None, time.time())

    monkeypatch.setattr(codex_reserve, "observed", observed)
    monkeypatch.setattr(codex_weekly_reserve, "run_file_operation", run)
    monkeypatch.setattr(codex_weekly_reserve, "_fetch", fetch)

    async def current() -> codex_reserve.Reserve | None:
        await codex_weekly_reserve.refresh_stale(reserve_only=True)
        return codex_weekly_reserve._observed()[1]  # noqa: SLF001

    snapshots = await asyncio.gather(*(current() for _ in range(8)))
    assert launched == 1
    assert snapshots == [value] * 8
    assert await current() == value
    assert launched == 1, "成功の後は観測が新しく、失敗の直後は取得を待たずに直近の観測で判定する"


@pytest.mark.asyncio
async def test_refresh_waiters_cancel_independently_and_last_waiter_reaps(monkeypatch) -> None:
    isolation.allow_usage_refresh(monkeypatch)
    launched = 0
    started = asyncio.Event()
    finished = asyncio.Event()

    async def fetch():
        nonlocal launched
        launched += 1
        started.set()
        try:
            await asyncio.Future()
        finally:
            finished.set()

    monkeypatch.setattr(codex_weekly_reserve, "_fetch", fetch)
    first = asyncio.create_task(codex_weekly_reserve.refresh())
    await started.wait()
    second = asyncio.create_task(codex_weekly_reserve.refresh())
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
    isolation.allow_usage_refresh(monkeypatch)
    launched = []
    release = asyncio.Event()

    async def fetch():
        launched.append(storage_locations.home())
        if len(launched) == 2:
            release.set()
        await release.wait()

    async def call(home):
        caller = runtime_environment.CallerContext({"HOME": str(home), "USERPROFILE": str(home)}, cwd=tmp_path)
        with runtime_environment.bind(caller):
            await codex_weekly_reserve.refresh()

    monkeypatch.setattr(codex_weekly_reserve, "_fetch", fetch)
    await asyncio.gather(call(tmp_path / "left"), call(tmp_path / "right"))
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


@pytest.mark.parametrize(("reserve", "threshold"), [(5, 95.0), (20, 80.0)])
@pytest.mark.asyncio
async def test_check_start_threshold_follows_limit_policy_reserve(monkeypatch, reserve, threshold) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=reserve)
    _record(threshold - 0.5)
    await codex_weekly_reserve.check_start("execute")
    _record(threshold)
    with pytest.raises(backends.StartCandidateUnavailable, match=f"閾値={threshold:g}%"):
        await codex_weekly_reserve.check_start("execute")


@pytest.mark.parametrize("initial", [True, False], ids=["initial_policy", "decision_without_reserve"])
@pytest.mark.asyncio
async def test_disabled_reserve_stops_neither_start_nor_reply(monkeypatch, tmp_path, initial) -> None:
    if initial:
        monkeypatch.setattr(config_resolution, "_allocation_snapshot", usage_allocation.Snapshot)
    else:
        limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    _record(99.0)
    await codex_weekly_reserve.check_start("execute")
    await launch_admission.check_reply(subscription=True)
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


def _record_limits(
    buckets: dict[str, dict[str, object]], *, age: float = 0.0, reset_credits: int | None = None, plan: str = "promax"
) -> None:
    observed_at = time.time() - age
    raw: dict[str, object] = {"rateLimitsByLimitId": buckets}
    if reset_credits is not None:
        raw["rateLimitResetCredits"] = {"availableCount": reset_credits, "credits": []}
    usage_refresh.record_codex(raw, account="reserve-test", contract=plan, observed_at=observed_at)


def _bucket(label: str, percent: float, minutes: int, *, limit_id: str = "codex") -> dict[str, object]:
    return {
        "limitId": limit_id,
        "planType": "promax",
        label: {"usedPercent": percent, "windowDurationMins": minutes, "resetsAt": int(time.time()) + 3 * 86400},
    }


def _weekly(percent: float) -> dict[str, dict[str, object]]:
    return {"codex": _bucket("secondary", percent, 10080)}


def _account_settings(**settings: str) -> None:
    config.save_mutable_settings({"account_settings": json.dumps({"codex:reserve-test": settings})})


@pytest.mark.parametrize("auto_reset", [False, True], ids=["reserve_disabled", "auto_reset_without_credit"])
@pytest.mark.asyncio
async def test_check_start_excludes_codex_at_observed_limit_without_reserve(monkeypatch, auto_reset) -> None:
    if auto_reset:
        _account_settings(codex_auto_reset="true")
    else:
        limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    _record_limits(_weekly(99.0), reset_credits=0)
    await codex_weekly_reserve.check_start("execute")
    _record_limits(_weekly(100.0), reset_credits=0)
    with pytest.raises(backends.StartCandidateUnavailable) as raised:
        await codex_weekly_reserve.check_start("execute")
    assert raised.value.scope == "launch_engine"
    assert raised.value.reason.startswith(codex_reserve.LIMIT_REASON_PREFIX)
    assert candidate_exclusions.quota_exclusion("codex", raised.value.reason)


@pytest.mark.asyncio
async def test_config_usage_shows_the_start_judgement_at_observed_limit(monkeypatch, capsys, tmp_path) -> None:
    from agent_toolkit._atk import codex_connection
    from agent_toolkit._testing.config_support import _main

    monkeypatch.setattr(codex_connection, "managed", lambda: False)
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:gpt-test/medium,claude:opus/medium")
    _record_limits(_weekly(100.0), reset_credits=0)
    with pytest.raises(backends.StartCandidateUnavailable) as raised:
        await codex_weekly_reserve.check_start("execute")
    assert await asyncio.to_thread(_main, tmp_path, "config", "usage") == 0
    out = capsys.readouterr().out
    assert "閾値以上でも止めない" not in out
    stage = out[out.index("\nexecute: ") :]
    assert f"  外れる候補: codex:gpt-test/medium（{raised.value.reason}" in stage
    assert "  新しい作業の起動: claude:opus/medium" in stage


@pytest.mark.asyncio
async def test_check_start_excludes_codex_at_non_weekly_limit(monkeypatch) -> None:
    _account_settings(codex_auto_reset="true")
    limit_policies.use(monkeypatch, "codex", wait="never")
    _record_limits({"codex": _bucket("primary", 100.0, 300)}, reset_credits=3, plan="free")
    with pytest.raises(backends.StartCandidateUnavailable, match="codex:primary"):
        await codex_weekly_reserve.check_start("execute")


@pytest.mark.parametrize(
    ("wait", "buckets", "excluded"),
    [
        ("five-hour", {"codex": _bucket("primary", 100.0, 300)}, False),
        ("always", {"codex": _bucket("primary", 100.0, 300)}, False),
        ("never", {"codex": _bucket("primary", 100.0, 300)}, True),
        ("five-hour", {"codex": _bucket("secondary", 100.0, 10080)}, True),
        ("always", {"codex": _bucket("secondary", 100.0, 10080)}, False),
    ],
    ids=["five_hour_waits", "always_waits", "never_excludes", "weekly_not_waited", "weekly_always_waits"],
)
@pytest.mark.asyncio
async def test_check_start_leaves_limit_to_wait_setting(monkeypatch, wait, buckets, excluded) -> None:
    limit_policies.use(monkeypatch, "codex", wait=wait, reserve_percent=None)
    _record_limits(buckets, reset_credits=0)
    if excluded:
        with pytest.raises(backends.StartCandidateUnavailable, match=codex_reserve.LIMIT_REASON_PREFIX):
            await codex_weekly_reserve.check_start("execute")
    else:
        await codex_weekly_reserve.check_start("execute")


@pytest.mark.parametrize("credits", [2, None], ids=["credits", "inventory_unobserved"])
@pytest.mark.asyncio
async def test_check_start_tries_codex_when_auto_reset_can_recover(credits) -> None:
    _account_settings(codex_auto_reset="true")
    _record_limits(_weekly(100.0), reset_credits=credits)
    await codex_weekly_reserve.check_start("execute")


@pytest.mark.asyncio
async def test_check_start_ignores_limit_of_model_specific_bucket(monkeypatch) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    _record_limits({"codex": _bucket("secondary", 10.0, 10080), "codex_other": _bucket("primary", 100.0, 300, limit_id="x")})
    await codex_weekly_reserve.check_start("execute")


@pytest.mark.parametrize(("refreshed", "blocked"), [(None, False), (100.0, True), (0.0, False)])
@pytest.mark.asyncio
async def test_check_start_refreshes_stale_limit_observation(monkeypatch, refreshed, blocked) -> None:
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    _record_limits(_weekly(100.0), age=codex_reserve.STALE_SECONDS + 60)
    calls = 0

    async def refresh() -> None:
        nonlocal calls
        calls += 1
        if refreshed is not None:
            _record_limits(_weekly(refreshed))

    monkeypatch.setattr(codex_weekly_reserve, "refresh", refresh)
    if blocked:
        with pytest.raises(backends.StartCandidateUnavailable, match=codex_reserve.LIMIT_REASON_PREFIX):
            await codex_weekly_reserve.check_start("execute")
    else:
        await codex_weekly_reserve.check_start("execute")
    assert calls == 1


@pytest.mark.parametrize(("reserve", "percent", "blocked"), [(5, 99.0, True), (None, 100.0, False)], ids=["reserve", "limit"])
@pytest.mark.asyncio
async def test_check_start_after_failed_refresh_judges_without_refetching(monkeypatch, reserve, percent, blocked) -> None:
    isolation.allow_usage_refresh(monkeypatch)
    limit_policies.use(monkeypatch, "codex", reserve_percent=reserve)
    _record_limits(_weekly(percent), age=codex_reserve.STALE_SECONDS + 60)
    calls = 0

    async def fetch() -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("app-serverが応答しない")

    monkeypatch.setattr(codex_weekly_reserve, "_fetch", fetch)
    for _ in range(2):
        if blocked:
            with pytest.raises(backends.StartCandidateUnavailable):
                await codex_weekly_reserve.check_start("execute")
        else:
            await codex_weekly_reserve.check_start("execute")
    assert calls == 1


@pytest.mark.asyncio
async def test_check_start_without_observation_tries_codex(monkeypatch) -> None:
    async def refresh() -> None:
        return None

    monkeypatch.setattr(codex_weekly_reserve, "refresh", refresh)
    await codex_weekly_reserve.check_start("execute")


@pytest.mark.parametrize("fallback", [True, False], ids=["next_candidate", "quota_exhausted"])
@pytest.mark.asyncio
async def test_manager_does_not_start_codex_at_observed_limit(monkeypatch, tmp_path, fallback) -> None:
    candidates = [("codex", "gpt-test", "high")] + ([("claude", "fallback", "medium")] if fallback else [])
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: candidates)
    config.save_mutable_settings({"codex_payg_weekly_budget_usd": "0"})
    _account_settings(codex_auto_reset="true")
    _record_limits(_weekly(100.0), reset_credits=0)
    async with _manager_with_fake("claude") as (manager, claude):
        codex = FakeBackend(manager.sessions, "codex", "reply_started")
        _install_backend(manager, "codex", codex)
        if fallback:
            result = await manager.start("execute", "作業", str(tmp_path))
            assert result["engine"] == "claude"
        else:
            with pytest.raises(session_errors.CandidatesQuotaExhausted) as raised:
                await manager.start("execute", "作業", str(tmp_path))
            failure = session_errors.start_failure(raised.value)
            assert failure is not None and failure["kind"] == "quota_exhausted"
    assert not codex.start_calls


@pytest.mark.asyncio
async def test_quota_for_resolved_family_explains_exhaustion_and_fallback(monkeypatch, tmp_path) -> None:
    reset = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=1)

    async def limited(_stage, *, direct):
        raise backends.StartCandidateUnavailable(
            "usageLimitExceeded", scope="launch_engine", retain_until=reset, next_action="解除後に再開"
        )

    monkeypatch.setattr(codex_weekly_reserve, "check_start", limited)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:astra/high")
    config.save_mutable_settings({"codex_payg_weekly_budget_usd": "0"})
    async with _manager_with_fake("claude") as (manager, _):
        codex = FakeBackend(manager.sessions, "codex")
        _install_backend(manager, "codex", codex)
        with pytest.raises(session_errors.CandidatesQuotaExhausted) as raised:
            await manager.start("execute", "作業", str(tmp_path))
        failure = session_errors.start_failure(raised.value)
        assert failure is not None and failure["kind"] == "quota_exhausted"
        [excluded] = failure["excluded"]
        assert excluded["model"] == "gpt-6-astra"
        assert datetime.datetime.fromisoformat(excluded["resets_at"]) == reset
        assert "解除後に再開" in raised.value.next_action

        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:astra/high,claude:opus/medium")
        result = await manager.start("execute", "作業", str(tmp_path))
        assert result["engine"] == "claude"
        assert result["launch_preference"]["reason"] == "usage_limit"
        assert result["excluded_candidates"] == [
            {"engine": "codex", "model": "gpt-6-astra", "effort": "high", "reason": "usageLimitExceeded"}
        ]
        assert not codex.start_calls


@pytest.mark.parametrize("fallback", [True, False], ids=["with_other_candidate", "codex_only"])
@pytest.mark.asyncio
async def test_manager_starts_codex_to_wait_for_five_hour_limit(monkeypatch, tmp_path, fallback) -> None:
    candidates = [("codex", "gpt-test", "high")] + ([("claude", "fallback", "medium")] if fallback else [])
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: candidates)
    config.save_mutable_settings({"codex_payg_weekly_budget_usd": "0"})
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    _record_limits({"codex": _bucket("primary", 100.0, 300)}, reset_credits=0)
    async with _manager_with_fake("claude") as (manager, _claude):
        codex = FakeBackend(manager.sessions, "codex", "reply_started")
        _install_backend(manager, "codex", codex)
        result = await manager.start("execute", "作業", str(tmp_path))
        assert result["engine"] == "codex"
    assert codex.start_calls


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
            with pytest.raises(ActionableError, match="新しいターンを開始していない"):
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


@pytest.mark.parametrize("same_window", [True, False], ids=["held_window", "other_window"])
@pytest.mark.asyncio
async def test_check_start_excludes_codex_while_decision_holds_the_right(monkeypatch, same_window) -> None:
    from agent_toolkit._atk import usage_control

    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    _account_settings(codex_auto_reset="true")
    weekly = _weekly(100.0)
    _record_limits(weekly, reset_credits=2)
    monkeypatch.setattr(config_resolution, "current_account", lambda engine: f"{engine}:reserve-test")
    store = usage_control.local_store()
    secondary = weekly["codex"]["secondary"]
    assert isinstance(secondary, dict)
    window_end = float(secondary["resetsAt"]) + (0 if same_window else 86400)
    decision = usage_allocation.Decision(
        reason="fixture",
        next_review_at=time.time() + 600,
        reset_hold=usage_allocation.ResetHold(account="reserve-test", window_end=window_end),
    )
    store.commit(decision)
    if same_window:
        with pytest.raises(backends.StartCandidateUnavailable, match=codex_reserve.LIMIT_REASON_PREFIX):
            await codex_weekly_reserve.check_start("execute")
    else:
        await codex_weekly_reserve.check_start("execute")


@pytest.mark.parametrize(
    ("auto_reset", "credits", "held", "expected"),
    [
        ("true", 2, False, False),
        ("true", 2, True, True),
        ("true", 0, False, None),
        ("false", 2, False, None),
    ],
    ids=["使う", "温存", "在庫0", "自動使用を許可しない"],
)
def test_reset_choice_reads_the_current_weekly_window(monkeypatch, auto_reset, credits, held, expected) -> None:
    from agent_toolkit._atk import usage_control

    _account_settings(codex_auto_reset=auto_reset)
    weekly = _weekly(40.0)
    _record_limits(weekly, reset_credits=credits)
    monkeypatch.setattr(config_resolution, "current_account", lambda engine: f"{engine}:reserve-test")
    secondary = weekly["codex"]["secondary"]
    assert isinstance(secondary, dict)
    window_end = float(secondary["resetsAt"])
    if held:
        store = usage_control.local_store()
        decision = usage_allocation.Decision(
            reason="fixture",
            next_review_at=time.time() + 600,
            reset_hold=usage_allocation.ResetHold(account="reserve-test", window_end=window_end),
        )
        store.commit(decision)
    choice = usage_review.reset_choice()  # noqa: SLF001
    assert choice == (None if expected is None else ("reserve-test", window_end, expected))


@pytest.mark.parametrize("stage", ["execute", "orchestrate"])
@pytest.mark.parametrize(("reserve", "used", "reason"), [(5, 95, "閾値=95%"), (None, 100, codex_reserve.LIMIT_REASON_PREFIX)])
def test_credit_shortage_applies_subscription_start_block(monkeypatch, stage, reserve, used, reason) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_CREDITS_PROVIDER", "prepaid")
    _account_settings(codex_auto_reset="false")
    limit_policies.use(monkeypatch, "codex", reserve_percent=reserve)
    _record(used)
    assert launch_models.connection("codex", stage, "gpt-test", None) == "credits"
    assert codex_weekly_reserve.start_block(stage) is None
    try:
        api_credits.record_shortage("codex")
        assert launch_models.connection("codex", stage, "gpt-test", None) == "subscription"
        blocked = codex_weekly_reserve.start_block(stage)
        assert blocked is not None and reason in blocked.reason
    finally:
        api_credits.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["execute", "orchestrate"])
@pytest.mark.parametrize(
    ("shortage", "reserve", "used", "provider"),
    [(True, 5, 95, None), (True, None, 100, None), (True, 5, 90, "openai"), (False, 5, 95, "paid-a")],
)
async def test_shortage_during_provider_selection(monkeypatch, tmp_path, stage, shortage, reserve, used, provider):
    candidates = [("codex", "gpt-test", "high"), ("claude", "fallback", "medium")]
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: candidates)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_CREDITS_PROVIDER", "paid-a")
    monkeypatch.setenv("TEST_PROVIDER_KEY", "test")
    _account_settings(codex_auto_reset="false")
    limit_policies.use(monkeypatch, "codex", reserve_percent=reserve)
    _record(used)
    client = ProviderClient()
    client.snapshot_id = client.account_id = "reserve-test"
    request = client.request

    async def interrupt(method, *args, **kwargs):
        if method == "account/read" and shortage:
            api_credits.record_shortage("codex")
        return await request(method, *args, **kwargs)

    monkeypatch.setattr(client, "request", interrupt)
    try:
        async with _manager_with_fake("claude") as (root, _), backend_with_client(monkeypatch, client, root) as backend:
            _install_backend(root, "codex", backend)
            result = await root.start(stage, "作業", str(tmp_path))
            assert result["engine"] == ("codex" if provider else "claude")
            assert [p["modelProvider"] for method, p in client.requests if method == "thread/start"] == (
                [provider] if provider else []
            )
            assert any(method == "turn/start" for method, _ in client.requests) == bool(provider)
    finally:
        api_credits.clear()
