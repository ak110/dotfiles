"""`_agents_server/manager.py`の振る舞いを検証する。"""

from __future__ import annotations

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import asyncio
import datetime
import json
import pathlib
import time
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    backends,
    codex_weekly_reserve,
    launch_admission,
    mcp_transport,
    session_errors,
    unstarted_switch,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.codex_protocol import ResourceReleaseError
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._atk import config_resolution, usage_refresh
from agent_toolkit._common import claude_quota_guard, unavailable_candidates
from agent_toolkit._testing import limit_policies, manager_conversation
from agent_toolkit._testing.agents_server_support import (
    DelayedUnavailableBackend,
    FakeBackend,
    UnavailableStartBackend,
    _carry_over_late_unavailability,
    _codex_model_rejected_error,
    _install_backend,
    _manager_with_fake,
    _start_late_unavailability,
)
from agent_toolkit._testing.agents_server_support_backends import DelayedUnavailableBackend as _Delayed
from agent_toolkit._testing.agents_server_support_common import _complete

pytestmark = pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")


@pytest.mark.asyncio
async def test_late_quota_failure_moves_first_candidate_back(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    candidates = [("codex", "first", "high"), ("codex", "second", "medium")]
    async with _carry_over_late_unavailability(monkeypatch, tmp_path, candidates) as (manager, available):
        response = await manager.start("plan", "再試行", str(tmp_path))

        assert (response["model"], response["effort"]) == ("second", "medium")
        assert available.start_calls == [("second", "medium", "delegate")]
        assert [(item["model"], item["reason"]) for item in response["excluded_candidates"]] == [
            ("first", "usageLimitExceeded")
        ]


@pytest.mark.parametrize("providers", ["", "subscription,payg"])
@pytest.mark.asyncio
async def test_quota_failure_record_applies_to_following_starts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    providers: str,
) -> None:
    if providers:
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_WORKER_CONNECTIONS", providers)
    candidates = [("codex", "first", "high"), ("codex", "second", "medium")]
    async with _carry_over_late_unavailability(monkeypatch, tmp_path, candidates) as (manager, available):
        recovered = await manager.start("plan", "再試行", str(tmp_path))
        following = await manager.start("plan", "通常起動", str(tmp_path))

        for response in (recovered, following):
            assert response["model"] == "second"
            assert [item["model"] for item in response["excluded_candidates"]] == ["first"]
        assert available.start_calls == [("second", "medium", "delegate")] * 2


@pytest.mark.asyncio
async def test_carried_over_candidate_is_dropped_when_no_candidate_remains(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    candidates = [("codex", "only", "high")]
    async with _carry_over_late_unavailability(monkeypatch, tmp_path, candidates) as (manager, available):
        response = await manager.start("plan", "再試行", str(tmp_path))

        assert response["model"] == "only"
        assert available.start_calls == [("only", "high", "delegate")]
        assert "excluded_candidates" not in response
        assert not unavailable_candidates.load_unavailable_candidates(
            "plan", "delegate", now=datetime.datetime.now(datetime.UTC)
        )


@pytest.mark.asyncio
async def test_model_rejection_applies_across_shell_and_explore(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    candidates = [("codex", "first", "high"), ("codex", "second", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    async with server_manager.AgentsServerManager() as manager:
        failure_release = asyncio.Event()
        delayed = DelayedUnavailableBackend(
            manager.sessions, "codex", manager._condition, error=_codex_model_rejected_error(), failure_release=failure_release
        )
        _install_backend(manager, "codex", delayed)

        await manager.start("chores_fast", "make test", str(tmp_path), launch_kind="shell")
        failure_release.set()
        await asyncio.gather(*delayed.pending)
        await manager_conversation.wait(manager)
        available = FakeBackend(manager.sessions, "codex")
        _install_backend(manager, "codex", available)

        explored = await manager.start("chores_fast", "探索", str(tmp_path), launch_kind="explore")
        shell = await manager.start("chores_fast", "make test", str(tmp_path), launch_kind="shell")

        assert explored["model"] == "second"
        assert shell["model"] == "second"
        assert available.start_calls == [("second", "medium", "explore"), ("second", "medium", "shell")]


@pytest.mark.parametrize("providers", ["", "subscription,payg"])
@pytest.mark.asyncio
async def test_stop_without_wait_keeps_the_quota_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    providers: str,
) -> None:
    if providers:
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_WORKER_CONNECTIONS", providers)
    candidates = [("codex", "first", "high"), ("codex", "second", "medium")]
    async with _start_late_unavailability(monkeypatch, tmp_path, candidates) as (manager, failed):
        assert await manager.stop(failed["session_id"]) == {}
        available = FakeBackend(manager.sessions, "codex")
        _install_backend(manager, "codex", available)

        response = await manager.start("plan", "再試行", str(tmp_path))

        assert response["model"] == "second"
        assert available.start_calls == [("second", "medium", "delegate")]
        assert [item["model"] for item in response["excluded_candidates"]] == ["first"]


@pytest.mark.asyncio
async def test_expired_kill_keeps_the_quota_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    candidates = [("codex", "first", "high"), ("codex", "second", "medium")]
    async with _start_late_unavailability(monkeypatch, tmp_path, candidates) as (manager, failed):
        manager.sessions[failed["session_id"]].retention_deadline = asyncio.get_running_loop().time() - 1
        assert (await manager.kill(failed["session_id"], timeout=0))["status"] == "expired"
        available = FakeBackend(manager.sessions, "codex")
        _install_backend(manager, "codex", available)

        response = await manager.start("plan", "再試行", str(tmp_path))

        assert response["model"] == "second"
        assert available.start_calls == [("second", "medium", "delegate")]


@pytest.mark.parametrize(
    ("policy", "limit", "expected"),
    [
        ("always", "seven_day", "codex"),
        ("always", None, "codex"),
        ("five-hour", "five_hour", "codex"),
        ("five-hour", "seven_day", "claude"),
        ("five-hour", None, "claude"),
        ("never", "five_hour", "claude"),
    ],
)
@pytest.mark.asyncio
async def test_codex_limit_uses_current_wait_policy(monkeypatch, tmp_path, policy, limit, expected):
    candidates = [("codex", "first", "high"), ("claude", "second", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    limit_policies.use(monkeypatch, "codex", wait=policy)
    async with _manager_with_fake("claude") as (manager, claude):
        codex = UnavailableStartBackend(
            manager.sessions, "codex", error={"codexErrorInfo": "usageLimitExceeded", "usageLimit": {"type": limit}}
        )
        _install_backend(manager, "codex", codex)
        response = await manager.start("plan", "調査", str(tmp_path))
        assert response["engine"] == expected
        assert bool(claude.start_calls) == (expected == "claude")


@pytest.mark.asyncio
async def test_start_and_show_share_the_preferred_candidate_and_reason(monkeypatch, tmp_path):
    candidates = [("codex", "first", "high"), ("claude", "second", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with _manager_with_fake("claude") as (manager, _claude):
        backend = UnavailableStartBackend(manager.sessions, "codex", error=_codex_model_rejected_error())
        _install_backend(manager, "codex", backend)
        start = await manager.start("plan", "調査", str(tmp_path))
        [item] = (await manager_conversation.listed(manager))["sessions"]
        show = await manager_conversation.show(manager, start["session_id"], verbose=True)
        assert start["launch_preference"] == {
            "preferred": {"engine": "codex", "model": "first", "effort": "high"},
            "reason": "unavailable",
        }
        assert "launch_preference" not in item
        assert show["launch_preference"] == {**start["launch_preference"], "detail": "modelRejected"}


@pytest.mark.asyncio
async def test_start_keeps_failure_that_does_not_depend_on_the_candidate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    candidates = [("codex", "first", "high"), ("codex", "second", "high")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with server_manager.AgentsServerManager() as manager:
        codex = UnavailableStartBackend(
            manager.sessions,
            "codex",
            error={"message": "invalid request", "codexErrorInfo": "badRequest"},
        )
        _install_backend(manager, "codex", codex)

        response = await manager.start("plan", "調査", str(tmp_path))

        assert codex.start_calls == [("first", "high", "delegate")]
        assert response["status"] == "failed"
        assert response["model"] == "first"


@pytest.mark.asyncio
async def test_start_advances_candidate_when_codex_rejects_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """接続先がモデルIDを拒否して起動時の待機内に終了したCodex候補を除外し、次候補で起動する。"""
    candidates = [("codex", "gpt-6.1-sol", "medium"), ("claude", "opus[1m]", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with _manager_with_fake("claude") as (manager, claude):
        codex = UnavailableStartBackend(manager.sessions, "codex", error=_codex_model_rejected_error())
        _install_backend(manager, "codex", codex)

        response = await manager.start("execute", "調査", str(tmp_path))

        assert claude.start_calls == [("opus[1m]", "medium", "delegate")]
        assert response["engine"] == "claude"
        assert response["status"] == "running"
        assert response["excluded_candidates"] == [
            {
                "engine": "codex",
                "model": "gpt-6.1-sol",
                "effort": "medium",
                "reason": "modelRejected",
                "session_id": "codex-session",
            }
        ]


@pytest.mark.asyncio
async def test_late_codex_model_rejection_is_carried_over_to_next_start(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """起動時の待機の後にモデルIDの拒否で終了した候補を除外記録へ残し、呼び直した`start`で次候補へ進む。"""
    candidates = [("codex", "gpt-6.1-sol", "medium"), ("codex", "gpt-6-sol", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    async with server_manager.AgentsServerManager() as manager:
        failure_release = asyncio.Event()
        delayed = DelayedUnavailableBackend(
            manager.sessions, "codex", manager._condition, error=_codex_model_rejected_error(), failure_release=failure_release
        )
        _install_backend(manager, "codex", delayed)

        failed = await manager.start("execute", "調査", str(tmp_path))
        failure_release.set()
        await asyncio.gather(*delayed.pending)
        assert failed["status"] == "running"
        assert await manager.stop(failed["session_id"]) == {}
        assert unavailable_candidates.load_unavailable_candidates(
            "execute", "delegate", now=datetime.datetime.now(datetime.UTC)
        ) == {("codex", "gpt-6.1-sol", "medium"): "modelRejected"}
        available = FakeBackend(manager.sessions, "codex")
        _install_backend(manager, "codex", available)

        response = await manager.start("execute", "再試行", str(tmp_path))

        assert response["model"] == "gpt-6-sol"
        assert available.start_calls == [("gpt-6-sol", "medium", "delegate")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _codex_model_rejected_error(param="reasoning_effort"),
        {"message": "model gpt-6.1-sol is not available", "codexErrorInfo": "other"},
        {"message": json.dumps(["param", "model"]), "codexErrorInfo": "other"},
    ],
)
async def test_codex_failure_other_than_model_rejection_keeps_candidate(
    error: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """`error.param`が`model`以外の失敗と、`message`がJSONの`error`オブジェクトを持たない失敗では候補を進めない。"""
    candidates = [("codex", "first", "high"), ("codex", "second", "high")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with server_manager.AgentsServerManager() as manager:
        codex = UnavailableStartBackend(manager.sessions, "codex", error=error)
        _install_backend(manager, "codex", codex)

        response = await manager.start("plan", "調査", str(tmp_path))

        assert codex.start_calls == [("first", "high", "delegate")]
        assert response["status"] == "failed"
        assert response["model"] == "first"


@pytest.mark.asyncio
@pytest.mark.parametrize("api_error_status", [429, 529])
async def test_start_advances_candidate_when_claude_reports_unavailable_status(
    api_error_status: int,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Claudeが可用性由来のHTTPステータスで終了した候補を除外し、次候補で起動する。"""
    candidates = [("claude", "first", "high"), ("codex", "second", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with _manager_with_fake("codex") as (manager, codex):
        claude = UnavailableStartBackend(
            manager.sessions,
            "claude",
            error={"message": "api error", "apiErrorStatus": api_error_status},
        )
        _install_backend(manager, "claude", claude)

        response = await manager.start("plan", "調査", str(tmp_path))

        assert claude.start_calls == [("first", "high", "delegate")]
        assert codex.start_calls == [("second", "medium", "delegate")]
        assert response["engine"] == "codex"
        assert response["model"] == "second"
        assert response["status"] == "running"
        assert manager.sessions[response["session_id"]].excluded_candidates == frozenset({candidates[0]})


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [{"message": "bad request", "apiErrorStatus": 400}, {"message": "bad request"}])
async def test_start_keeps_claude_failure_that_does_not_depend_on_the_candidate(
    error: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Claudeが可用性由来でないHTTPステータスで終了した場合と、状態を持たない場合は次候補へ進まない。"""
    candidates = [("claude", "first", "high"), ("claude", "second", "high")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with server_manager.AgentsServerManager() as manager:
        claude = UnavailableStartBackend(manager.sessions, "claude", error=error)
        _install_backend(manager, "claude", claude)

        response = await manager.start("plan", "調査", str(tmp_path))

        assert claude.start_calls == [("first", "high", "delegate")]
        assert response["status"] == "failed"
        assert response["model"] == "first"


_CHANGED_MODEL_ERROR = {"message": "利用上限で拒否", "apiErrorStatus": 429, "configuredModelChanged": True}


@pytest.mark.asyncio
async def test_changed_model_failure_before_any_work_starts_next_candidate(monkeypatch, tmp_path):
    candidates = [("codex", "first", "high"), ("claude", "second", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    async with _manager_with_fake("claude") as (manager, claude):
        _install_backend(manager, "codex", UnavailableStartBackend(manager.sessions, "codex", error=_CHANGED_MODEL_ERROR))
        response = await manager.start("plan", "調査", str(tmp_path))
        assert response["engine"] == "claude"
        assert response["status"] != "failed"
        assert claude.start_calls == [("second", "medium", "delegate")]
        assert [(item["engine"], item["reason"]) for item in response["excluded_candidates"]] == [
            ("codex", "usageLimitExceeded")
        ]


@pytest.mark.parametrize("worked", ["output", "later_turn"])
@pytest.mark.asyncio
async def test_changed_model_failure_after_work_keeps_handoff_failure(monkeypatch, tmp_path, worked):
    candidates = [("codex", "first", "high"), ("claude", "second", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)

    class WorkedBackend(UnavailableStartBackend):
        async def start(self, *args, **kwargs):
            session = await super().start(*args, **kwargs)
            if worked == "output":
                session.observe_model_output()
            else:
                session.turn_seq = 2
            return session

    async with _manager_with_fake("claude") as (manager, claude):
        _install_backend(manager, "codex", WorkedBackend(manager.sessions, "codex", error=_CHANGED_MODEL_ERROR))
        response = await manager.start("plan", "調査", str(tmp_path))
        assert response["engine"] == "codex"
        assert manager.sessions[response["session_id"]].error["configuredModelChanged"] is True
        assert not claude.start_calls


class _CompletingBackend(FakeBackend):
    async def start(self, *args: Any, **kwargs: Any):
        session = await super().start(*args, **kwargs)
        _complete(session, message="切り替え後の結果")
        return session


class _LateChangedBackend(_Delayed):
    def __init__(self, *args: Any, mark: Any = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._mark = mark

    async def _fail_after_response(self, session):
        if self._mark is not None:
            self._mark(session)
        await super()._fail_after_response(session)


def _mark_output(session):
    session.observe_model_output()


def _mark_diff(session):
    session.diff_changed = True


def _mark_tool(session):
    session.pending_tool_uses["tool-1"] = ("Bash", "", "ls")


def _mark_later_turn(session):
    session.turn_seq = 2


async def _switched(manager, session_id):
    session = manager.sessions[session_id]
    async with manager._condition:
        await manager._condition.wait_for(lambda: session.result_available)
    return await unstarted_switch.switch(manager, session)


@pytest.mark.asyncio
async def test_changed_model_failure_after_running_start_switches_candidate(monkeypatch, tmp_path):
    candidates = [("codex", "first", "high"), ("claude", "second", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    async with server_manager.AgentsServerManager() as manager:
        release = asyncio.Event()
        codex = _LateChangedBackend(
            manager.sessions, "codex", manager._condition, error=_CHANGED_MODEL_ERROR, failure_release=release
        )
        claude = _CompletingBackend(manager.sessions, "claude")
        _install_backend(manager, "codex", codex)
        _install_backend(manager, "claude", claude)
        started = await manager.start("plan", "調査", str(tmp_path))
        assert started["status"] == "running" and started["engine"] == "codex"
        release.set()
        successor = await _switched(manager, started["session_id"])
        assert successor is not None and successor.session_id == "claude-session"
        assert (successor.status, successor.agent_message) == ("completed", "切り替え後の結果")
        assert successor.switched_from_candidates is not None
        assert [(item["engine"], item["reason"]) for item in successor.switched_from_candidates] == [
            ("codex", "usageLimitExceeded")
        ]
        assert started["session_id"] not in manager.sessions
        assert claude.start_calls == [("second", "medium", "delegate")]
        assert claude.prompts[0].endswith("調査") or "調査" in claude.prompts[0]


@pytest.mark.parametrize("mark", [_mark_output, _mark_diff, _mark_tool, _mark_later_turn])
@pytest.mark.asyncio
async def test_changed_model_failure_after_running_start_with_work_keeps_handoff(monkeypatch, tmp_path, mark):
    candidates = [("codex", "first", "high"), ("claude", "second", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    async with server_manager.AgentsServerManager() as manager:
        release = asyncio.Event()
        codex = _LateChangedBackend(
            manager.sessions, "codex", manager._condition, error=_CHANGED_MODEL_ERROR, failure_release=release, mark=mark
        )
        claude = _CompletingBackend(manager.sessions, "claude")
        _install_backend(manager, "codex", codex)
        _install_backend(manager, "claude", claude)
        started = await manager.start("plan", "調査", str(tmp_path))
        release.set()
        assert await _switched(manager, started["session_id"]) is None
        failed = manager.sessions[started["session_id"]]
        assert failed.status == "failed" and failed.error["configuredModelChanged"] is True
        assert not claude.start_calls


@pytest.mark.asyncio
async def test_changed_model_failure_on_every_candidate_stops_after_each_candidate_once(monkeypatch, tmp_path):
    candidates = [("codex", "first", "high"), ("claude", "second", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: candidates)
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    async with server_manager.AgentsServerManager() as manager:
        release = asyncio.Event()
        codex = _LateChangedBackend(
            manager.sessions, "codex", manager._condition, error=_CHANGED_MODEL_ERROR, failure_release=release
        )
        claude = _LateChangedBackend(
            manager.sessions, "claude", manager._condition, error=_CHANGED_MODEL_ERROR, failure_release=release
        )
        _install_backend(manager, "codex", codex)
        _install_backend(manager, "claude", claude)
        started = await manager.start("plan", "調査", str(tmp_path))
        assert started["status"] == "running" and started["engine"] == "codex"
        release.set()
        session = manager.sessions[started["session_id"]]
        async with asyncio.timeout(10):
            while (successor := await _switched(manager, session.session_id)) is not None:
                session = successor
        assert session.status == "failed" and session.error["configuredModelChanged"] is True
        assert len(codex.start_calls) + len(claude.start_calls) <= len(candidates)


class _SubscriptionLimitedBackend(FakeBackend):
    def __init__(self, sessions, engine, *, limited: bool = True) -> None:
        super().__init__(sessions, engine)
        self.limited = limited
        self.payg_modes: list[str] = []

    async def start(self, *args: Any, **kwargs: Any):
        mode = config_resolution.PAYG_MODE.get()
        self.payg_modes.append(mode)
        session = await super().start(*args, **kwargs)
        if self.limited and mode != "only":
            _complete(session, message="", error={"apiErrorStatus": 429})
        return session


def _exhaust_codex_weekly_reserve() -> None:
    now = time.time()
    usage_refresh.record_codex(
        {
            "rateLimits": {
                "limitId": "codex",
                "planType": "promax",
                "secondary": {"usedPercent": 100.0, "windowDurationMins": 10080, "resetsAt": int(now) + 86400},
            }
        },
        account="reserve-test",
        contract="promax",
        observed_at=now,
    )


@pytest.mark.parametrize(
    ("reason", "policy", "budget", "started"),
    [
        ("429:seven_day", "always", "50", True),
        ("429:five_hour", "always", "50", True),
        ("429:seven_day", "always", "0", False),
    ],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_payg_pass_retries_a_candidate_excluded_by_record(monkeypatch, tmp_path, reason, policy, budget, started):
    claude_candidate = ("claude", "opus[1m]", "medium")
    monkeypatch.setattr(
        _atk_config,
        "parse_unresolved_model_candidates",
        lambda *_args, **_kwargs: [("codex", "gpt-test", "medium"), claude_candidate],
    )
    _atk_config.save_mutable_settings(
        {
            "claude_payg_env": "ANTHROPIC_API_KEY=payg-test\n",
            "claude_payg_weekly_budget_usd": budget,
            "codex_payg_weekly_budget_usd": "0",
        }
    )
    limit_policies.use(monkeypatch, "claude", wait=policy)
    _exhaust_codex_weekly_reserve()
    unavailable_candidates.record_unavailable_candidate(
        "execute", "delegate", claude_candidate, reason, now=datetime.datetime.now(datetime.UTC)
    )
    async with server_manager.AgentsServerManager() as manager:
        claude = _SubscriptionLimitedBackend(manager.sessions, "claude")
        codex = FakeBackend(manager.sessions, "codex")
        _install_backend(manager, "claude", claude)
        _install_backend(manager, "codex", codex)
        response = await manager.start("execute", "作業", str(tmp_path))
        if started:
            assert (response["engine"], response["status"], claude.payg_modes) == ("claude", "running", ["exclude", "only"])
        else:
            assert (response["status"], claude.payg_modes) == ("failed", ["exclude"])
            assert {item["engine"] for item in response["excluded_candidates"]} == {"claude", "codex"}
        assert not codex.start_calls


@pytest.mark.parametrize("limited", [False, True])
@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_recorded_candidate_is_retried_on_subscription_when_unrecorded_candidates_fail(monkeypatch, tmp_path, limited):
    claude_candidate = ("claude", "opus[1m]", "medium")
    monkeypatch.setattr(
        _atk_config,
        "parse_unresolved_model_candidates",
        lambda *_args, **_kwargs: [claude_candidate, ("codex", "gpt-test", "medium")],
    )
    _atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "0", "codex_payg_weekly_budget_usd": "0"})
    _exhaust_codex_weekly_reserve()
    unavailable_candidates.record_unavailable_candidate(
        "execute", "delegate", claude_candidate, "429:five_hour", now=datetime.datetime.now(datetime.UTC)
    )
    async with server_manager.AgentsServerManager() as manager:
        claude = _SubscriptionLimitedBackend(manager.sessions, "claude", limited=limited)
        codex = FakeBackend(manager.sessions, "codex")
        _install_backend(manager, "claude", claude)
        _install_backend(manager, "codex", codex)
        response = await manager.start("execute", "作業", str(tmp_path))
        remaining = unavailable_candidates.load_unavailable_candidates(
            "execute", "delegate", now=datetime.datetime.now(datetime.UTC)
        )
        assert claude.payg_modes == ["exclude"]
        assert not codex.start_calls
        if limited:
            assert response["status"] == "failed"
            reasons = {item["engine"]: item["reason"] for item in response["excluded_candidates"]}
            assert set(reasons) == {"claude", "codex"}
            assert reasons["claude"].startswith("429")
        else:
            assert (response["engine"], response["status"]) == ("claude", "running")
            assert claude_candidate not in remaining


@pytest.mark.parametrize(
    "reason",
    ["usageLimitExceeded", "Codexの接続を開始していない（provider=openai）: ordinaryUsageAllowed=false"],
    ids=["turn_failure", "old_prelaunch_record"],
)
@pytest.mark.asyncio
async def test_recorded_codex_usage_limit_starts_unrecorded_candidate_first(monkeypatch, tmp_path, reason):
    codex_candidate = ("codex", "gpt-test", "medium")
    monkeypatch.setattr(
        _atk_config,
        "parse_unresolved_model_candidates",
        lambda *_args, **_kwargs: [codex_candidate, ("claude", "opus", "medium")],
    )
    unavailable_candidates.record_unavailable_candidate(
        "execute", "delegate", codex_candidate, reason, now=datetime.datetime.now(datetime.UTC)
    )
    async with server_manager.AgentsServerManager() as manager:
        codex = FakeBackend(manager.sessions, "codex")
        claude = FakeBackend(manager.sessions, "claude")
        _install_backend(manager, "codex", codex)
        _install_backend(manager, "claude", claude)
        response = await manager.start("execute", "作業", str(tmp_path))
        assert (response["engine"], response["status"]) == ("claude", "running")
        assert not codex.start_calls
        assert [(item["engine"], item["reason"]) for item in response["excluded_candidates"]] == [("codex", reason)]
        assert all("session_id" not in item for item in response["excluded_candidates"])


@pytest.mark.parametrize(
    ("used_percent", "resets_at_field", "kept_until_reset"),
    [(100.0, False, True), (95.0, False, False), (None, False, False), (None, True, True)],
    ids=["observed_limit", "reserve_threshold_only", "unknown_reset", "structured_reset"],
)
@pytest.mark.asyncio
async def test_late_codex_usage_limit_record_is_kept_until_known_reset(
    monkeypatch, tmp_path, used_percent, resets_at_field, kept_until_reset
):
    limit_policies.use(monkeypatch, "codex", reserve_percent=None)
    resets_at = int(time.time()) + 2 * 86400
    error: dict[str, Any] = {"message": "usage limit", "codexErrorInfo": "usageLimitExceeded"}
    if resets_at_field:
        error["usageLimit"] = {
            "type": None,
            "resetsAt": datetime.datetime.fromtimestamp(resets_at, datetime.UTC).isoformat(),
        }
    monkeypatch.setattr(
        _atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("codex", "first", "high")]
    )
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    async with server_manager.AgentsServerManager() as manager:
        release = asyncio.Event()
        delayed = DelayedUnavailableBackend(manager.sessions, "codex", manager._condition, error=error, failure_release=release)
        _install_backend(manager, "codex", delayed)
        await manager.start("plan", "調査", str(tmp_path))
        # 上限到達の観測は起動の後の失敗と共に届く。起動前に観測があればCodexは起動しない。  # pyfltr: allow-comment
        if used_percent is not None:
            usage_refresh.record_codex(
                {
                    "rateLimits": {
                        "limitId": "codex",
                        "planType": "promax",
                        "secondary": {"usedPercent": used_percent, "windowDurationMins": 10080, "resetsAt": resets_at},
                    }
                },
                account="reserve-test",
                contract="promax",
                observed_at=time.time(),
            )
        release.set()
        await asyncio.gather(*delayed.pending)
        await manager_conversation.wait(manager)
        await asyncio.gather(*manager._candidate_tasks)
    later = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
        seconds=unavailable_candidates.UNAVAILABLE_CANDIDATES_RETENTION_SECONDS + 60
    )
    assert unavailable_candidates.load_unavailable_candidates("plan", "delegate", now=datetime.datetime.now(datetime.UTC))
    kept = unavailable_candidates.load_unavailable_candidates("plan", "delegate", now=later)
    assert bool(kept) is kept_until_reset
    reset = datetime.datetime.fromtimestamp(resets_at, datetime.UTC)
    assert not unavailable_candidates.load_unavailable_candidates("plan", "delegate", now=reset)


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_start_returns_collectable_failure_when_remaining_candidates_never_start(monkeypatch, tmp_path):
    failing, skipped = ("claude", "first", "high"), ("codex", "second", "medium")
    _exhaust_codex_weekly_reserve()
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [failing, skipped])
    error = {"message": "Failed to authenticate.", "apiErrorStatus": 401}
    async with server_manager.AgentsServerManager() as manager:
        failing_backend = UnavailableStartBackend(manager.sessions, failing[0], error)
        skipped_backend = FakeBackend(manager.sessions, skipped[0])
        _install_backend(manager, failing[0], failing_backend)
        _install_backend(manager, skipped[0], skipped_backend)

        response = await manager.start("execute", "調査", str(tmp_path))
        result = await manager_conversation.wait(manager)

        assert (response["status"], response["model"]) == ("failed", "first")
        assert (result["session_id"], result["error"]) == (response["session_id"], error)
        assert not skipped_backend.start_calls


@pytest.mark.asyncio
async def test_start_returns_successor_when_releasing_failed_candidate_fails(monkeypatch, tmp_path):
    candidates = [("codex", "first", "high"), ("claude", "second", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: candidates)
    async with server_manager.AgentsServerManager() as manager:
        failing = UnavailableStartBackend(
            manager.sessions, "codex", {"message": "Failed to authenticate.", "apiErrorStatus": 401}
        )

        async def leave_residual(session):
            raise ResourceReleaseError(session.session_id, ["pid=1"])

        monkeypatch.setattr(failing, "release_session", leave_residual)
        successor = FakeBackend(manager.sessions, "claude")
        _install_backend(manager, "codex", failing)
        _install_backend(manager, "claude", successor)

        response = await manager.start("execute", "調査", str(tmp_path))

        assert (response["engine"], response["model"]) == ("claude", "second")
        assert response["session_id"] in manager.sessions
        assert successor.start_calls == [("second", "medium", "delegate")]


_CLAUDE_GUARD_REASON = claude_quota_guard.REASON_PREFIX + "（使用率=95%）"


@pytest.mark.parametrize(
    ("codex_reason", "claude_reason", "quota_only"),
    [
        (None, _CLAUDE_GUARD_REASON, True),
        ("usageLimitExceeded", "429:five_hour", True),
        (None, "claude CLIが見つからない", False),
    ],
    ids=["codex_reserve_and_claude_guard", "usage_limits", "with_start_failure"],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_start_marks_exhaustion_by_quota_only(monkeypatch, tmp_path, codex_reason, claude_reason, quota_only):
    monkeypatch.setattr(
        _atk_config,
        "parse_unresolved_model_candidates",
        lambda *_args, **_kwargs: [("codex", "gpt-test", "medium"), ("claude", "opus", "medium")],
    )
    _atk_config.save_mutable_settings({"claude_payg_weekly_budget_usd": "0", "codex_payg_weekly_budget_usd": "0"})
    if codex_reason is None:
        _exhaust_codex_weekly_reserve()
    else:

        async def codex_limited(_model_type, *, direct=False):
            del direct
            raise backends.StartCandidateUnavailable(codex_reason)

        monkeypatch.setattr(codex_weekly_reserve, "check_start", codex_limited)

    def claude_unavailable(_model_type, *, new_work, entry="start", env=None):
        del new_work, entry, env
        raise backends.StartCandidateUnavailable(claude_reason, scope="launch_engine")

    monkeypatch.setattr(launch_admission, "check_claude_quota", claude_unavailable)
    async with server_manager.AgentsServerManager() as manager:
        _install_backend(manager, "claude", FakeBackend(manager.sessions, "claude"))
        _install_backend(manager, "codex", FakeBackend(manager.sessions, "codex"))
        with pytest.raises(session_errors.ActionableRuntimeError, match="no available model candidates") as raised:
            await manager.start("execute", "作業", str(tmp_path))
    assert isinstance(raised.value, session_errors.CandidatesQuotaExhausted) is quota_only
    expected = "quota_exhausted" if quota_only else "unexpected_error"
    assert mcp_transport._exception_result("start", raised.value) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("budget,expected", [("50", "only"), ("0", "exclude")])
async def test_stage_payment_choice_obeys_current_budget(monkeypatch, tmp_path, budget, expected):
    selected = ("claude", "opus[1m]", "medium")
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_a, **_k: [selected])
    monkeypatch.setattr(
        config_resolution, "prefer_metered", lambda stage, candidate: stage == "execute" and candidate == selected
    )
    _atk_config.save_mutable_settings(
        {"claude_payg_env": "ANTHROPIC_API_KEY=payg-test\n", "claude_payg_weekly_budget_usd": budget}
    )
    async with server_manager.AgentsServerManager() as manager:
        claude = _SubscriptionLimitedBackend(manager.sessions, "claude", limited=False)
        _install_backend(manager, "claude", claude)
        response = await manager.start("execute", "作業", str(tmp_path))
        assert response["status"] == "running"
        assert claude.payg_modes == [expected]


@pytest.mark.asyncio
async def test_codex_primary_still_prefers_claude_for_process_loop(monkeypatch, tmp_path):
    value = "codex:astra/high,claude:opus/medium"
    assert value.startswith("codex:")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL", value)
    async with _manager_with_fake("codex") as (manager, backend):
        _install_backend(manager, "claude", FakeBackend(manager.sessions, "claude"))
        start = await manager.start("orchestrate", "進行", str(tmp_path))
        assert start["engine"] == start["launch_preference"]["preferred"]["engine"] == "claude"
        assert not backend.start_calls
        assert config_resolution.stage_model_candidates("orchestrate")[0] == value


@pytest.mark.asyncio
async def test_only_implicit_orchestration_moves_codex_models_last(monkeypatch):
    value = "codex:astra/high,agy:gemini-4-neon/medium,codex:sol/high,claude:opus/medium"
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL", value)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", value)
    async with _manager_with_fake("codex") as (manager, _):
        for role in ("orchestrate", "execute", value):
            candidates, _, preferred = await manager._resolve_start_candidates(role, launch_kind="delegate")
            expected = ["gpt-6-astra", "gemini-4-neon", "gpt-6-sol", "opus"]
            if role == "orchestrate":
                expected = ["gemini-4-neon", "opus", "gpt-6-astra", "gpt-6-sol"]
            assert [candidate[1] for candidate in candidates] == expected
            assert preferred == candidates[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("budget", "expected"), [("50", ["payg"]), ("0", ["subscription"]), ("50", ["payg", "subscription"])])
async def test_stage_payment_follows_effort_after_unavailable_candidate(monkeypatch, tmp_path, budget, expected):
    from agent_toolkit._atk import codex_connection
    from agent_toolkit._common import codex_models, usage_allocation, usage_permissions

    monkeypatch.setattr(
        codex_models,
        "list_models_at",
        lambda *args, **kwargs: [
            {"model": "gpt-6-astra", "supportedReasoningEfforts": [{"reasoningEffort": level} for level in ("high", "medium")]}
        ],
    )
    _atk_config.save_mutable_settings(
        {
            "codex_credits_provider": "prepaid",
            "codex_payg_provider": "metered",
            "codex_payg_weekly_budget_usd": budget,
        }
    )

    def choice(stage: usage_allocation.Stage, effort: str, payment: str):
        return usage_allocation.Candidate(
            stage=stage,
            engine="codex",
            model="astra",
            effort=effort,
            account="fixture",
            payment=usage_permissions.Payment(payment),
        )

    choices = (
        choice("execute", "medium", "credits"),
        choice("review", "medium", "subscription"),
        choice("review", "high", "payg"),
        choice("review", "high", "subscription"),
    )
    now = time.time()
    saved = usage_allocation.SavedDecision(
        revision=1,
        revisions=usage_allocation.Revisions(),
        updated_at=now,
        decision=usage_allocation.Decision(reason="締切", next_review_at=now + 300, candidates=choices),
    )
    monkeypatch.setattr(config_resolution, "_allocation_snapshot", lambda: usage_allocation.Snapshot(last_decision=saved))
    monkeypatch.setattr(config_resolution, "current_account", lambda engine: "codex:fixture")
    monkeypatch.setattr(config_resolution, "allocation_kinds", lambda engine: {"payg", "subscription", "credits"})
    attempts = []

    class Backend(FakeBackend):
        async def start(self, prompt, cwd, model, effort, **kwargs):
            stage = kwargs["model_type"]
            attempts.append((stage, model, effort, codex_connection.provider_entries("delegate")[0][0]))
            if stage == "review" and effort == "medium":
                raise backends.StartCandidateUnavailable("usageLimitExceeded", scope="launch_engine")
            if len(expected) == 2 and attempts[-1][-1] == "payg":
                raise backends.StartCandidateUnavailable("従量接続が不成立")
            return await super().start(prompt, cwd, model, effort, **kwargs)

    async with server_manager.AgentsServerManager() as manager:
        _install_backend(manager, "codex", Backend(manager.sessions, "codex"))
        for stage in ("execute", "review"):
            await manager.start(stage, "作業", str(tmp_path))
    assert attempts == [
        ("execute", "gpt-6-astra", "medium", "credits"),
        ("review", "gpt-6-astra", "medium", "subscription"),
        *(("review", "gpt-6-astra", "high", payment) for payment in expected),
    ]


@pytest.mark.parametrize("reason", ["weekly", "forbidden", "continuation_unknown"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_codex_unavailable_before_spawn_uses_claude(monkeypatch, tmp_path, reason):
    from agent_toolkit._atk import billing_connection

    candidates = [("codex", "gpt-test", "medium"), ("claude", "opus[1m]", "medium")]
    monkeypatch.setattr(_atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: candidates)
    _atk_config.save_mutable_settings({"codex_payg_weekly_budget_usd": "0"})
    if reason == "weekly":
        _exhaust_codex_weekly_reserve()
    else:
        from agent_toolkit._common.usage_permissions import Payment

        continuation = billing_connection.continuation
        after = (Payment.CREDITS,) if reason == "forbidden" else None
        monkeypatch.setattr(
            billing_connection,
            "continuation",
            lambda engine, profile: after if engine == "codex" else continuation(engine, profile),
        )
    async with server_manager.AgentsServerManager() as manager:
        codex = FakeBackend(manager.sessions, "codex")
        _install_backend(manager, "codex", codex)
        _install_backend(manager, "claude", FakeBackend(manager.sessions, "claude"))
        response = await manager.start("execute", "作業", str(tmp_path))
        assert response["engine"] == "claude"
        assert not codex.start_calls
        excluded = response["excluded_candidates"][0]
        assert excluded["engine"] == "codex"
        assert ("利用枠" if reason == "weekly" else reason) in excluded["reason"]


@pytest.mark.asyncio
async def test_host_override_preserves_order_and_falls_back_to_initial_candidates(tmp_path):
    _atk_config.save_mutable_settings({"orchestrate_models": "codex:astra/high,claude:opus/medium"})
    async with _manager_with_fake("codex") as (manager, backend):
        _install_backend(manager, "claude", FakeBackend(manager.sessions, "claude"))
        start = await manager.start("orchestrate", "進行", str(tmp_path))
        assert start["engine"] == "codex"
        assert backend.start_calls == [("gpt-6-astra", "high", "delegate")]
        _atk_config.save_mutable_settings({"orchestrate_models": ""})
        following = await manager.start("orchestrate", "進行", str(tmp_path))
        assert following["engine"] == "claude"
