from __future__ import annotations

import asyncio
import json
import re
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import AssistantMessage as SDKAssistantMessage
from claude_agent_sdk import TextBlock, ToolResultBlock, ToolUseBlock, UserMessage

from agent_toolkit._agents_server import (
    api_credits,
    backends,
    configured_model,
    launch_admission,
    managed_interrupt,
    manager_start,
    manager_start_lifecycle,
    session_errors,
    tool_arguments,
)
from agent_toolkit._agents_server.claude_quota_guard_test import _record_claude_weekly
from agent_toolkit._atk import antigravity_usage, claude_connection, config_resolution
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk.loop import claude_guard, cli
from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._common import claude_quota_guard
from agent_toolkit._testing import legacy_registry, limit_policies
from agent_toolkit._testing.agents_server_support_claude import (
    AssistantMessage,
    QueueClaudeClient,
    ResultMessage,
    SystemMessage,
    claude_manager,
)

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")

_HOUR = 3600
_WEEK = 7 * 24 * _HOUR
_START = 2_000_000_000
_RESET = _START + _WEEK
_SUPERVISOR = "supervisor-session"
_ORCHESTRATOR = "orchestrator-session"
_LANE = "lane-session"
_AUDIT = "audit-session"
_RELEASE = "release-session"
_INTERACTIVE = "interactive-session"


def _observe(monkeypatch: pytest.MonkeyPatch, hours: float, percent: float) -> int:
    now = int(_START + hours * _HOUR)
    _record_claude_weekly(monkeypatch, percent=percent, remaining_seconds=_RESET - now, now=now)
    return now


def _publish(session_id: str, launcher: str, model_type: str = "execute") -> None:
    legacy_registry.publish(
        session_id,
        state=legacy_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd="/work",
        model_type=model_type,
        turn_seq=1,
        launcher_session_id=launcher,
        owner_root_session_id=launcher,
    )


@pytest.fixture(autouse=True)
def _process_loop() -> None:
    directory = orchestrator_identity.supervisor_directory()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / state_file.NAME).write_text(json.dumps({"supervisor_id": _SUPERVISOR}), encoding="utf-8")
    _publish(_ORCHESTRATOR, _SUPERVISOR, "orchestrate")
    _publish(_AUDIT, _SUPERVISOR, "review")
    _publish(_RELEASE, _SUPERVISOR)
    _publish(_LANE, _ORCHESTRATOR)


@pytest.fixture(name="claude_only")
def _claude_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "opus[1m]", "medium")]
    )


def test_orchestrator_is_found_from_the_supervisor_record() -> None:
    _publish("current-orchestrator", _SUPERVISOR, "")
    _publish("earlier-orchestrator", _SUPERVISOR, "")
    state = {
        "supervisor_id": _SUPERVISOR,
        "orchestrator": "current-orchestrator",
        "orchestrators": [{"session_id": "earlier-orchestrator"}],
    }
    (orchestrator_identity.supervisor_directory() / state_file.NAME).write_text(json.dumps(state), encoding="utf-8")
    assert managed_interrupt.launched_by_supervisor("current-orchestrator")
    assert managed_interrupt.launched_by_supervisor("earlier-orchestrator")
    assert not managed_interrupt.launched_by_supervisor(_AUDIT)


@pytest.mark.parametrize(("caller", "new_work"), [(_ORCHESTRATOR, True), (_AUDIT, False), (_RELEASE, False), (_LANE, False)])
def test_direct_launch_paces_only_what_the_orchestrator_starts(monkeypatch, caller, new_work) -> None:
    from agent_toolkit._agents_server import direct_launch_quota

    _observe(monkeypatch, 0.3 * 168, 60.0)
    reason = direct_launch_quota.blocked_reason("claude", "execute", env={"CLAUDE_CODE_SESSION_ID": caller})
    assert (reason is not None) is new_work


def test_orchestrator_is_found_from_the_direct_launcher() -> None:
    assert managed_interrupt.launched_by_supervisor(_ORCHESTRATOR)
    assert not managed_interrupt.launched_by_supervisor(_LANE)
    assert not managed_interrupt.launched_by_supervisor(_AUDIT)
    assert not managed_interrupt.launched_by_supervisor(_RELEASE)
    assert not managed_interrupt.launched_by_supervisor(_SUPERVISOR)
    assert not managed_interrupt.launched_by_supervisor(_INTERACTIVE)
    assert not managed_interrupt.launched_by_supervisor(None)


def test_new_work_is_only_what_the_orchestrator_starts() -> None:
    assert manager_start.quota_new_work(_ORCHESTRATOR)
    assert not manager_start.quota_new_work(_LANE)
    assert not manager_start.quota_new_work(_INTERACTIVE)
    with manager_start_lifecycle.FINISHING_LAUNCH.set(True):
        assert not manager_start.quota_new_work(_ORCHESTRATOR)
    with manager_start_lifecycle.CLAUDE_QUOTA_OVERRIDE.set("着手済みの差分の実行レビュー"):
        assert not manager_start.quota_new_work(_ORCHESTRATOR)
    with manager_start_lifecycle.FINISHING_LAUNCH.set(True), manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK.set(True):
        assert manager_start.quota_new_work(_INTERACTIVE)


@pytest.mark.parametrize(
    ("hours", "percent", "blocked"),
    [
        (0.3 * 168, 31.0, True),
        (0.4 * 168, 39.0, False),
        (1.0, 5.0, True),
        (1.0, 0.0, False),
    ],
)
def test_pace_compares_the_usage_with_the_elapsed_share_of_the_week(monkeypatch, hours, percent, blocked) -> None:
    _observe(monkeypatch, hours, percent)
    block = configured_model.claude_quota_block(new_work=True, model_type="execute")
    assert (block is not None and block[2].reason == "pace") is blocked
    assert configured_model.claude_quota_block(new_work=False, model_type="execute") is None


def test_usage_that_drops_below_the_elapsed_share_starts_new_work_again(monkeypatch) -> None:
    now = _observe(monkeypatch, 0.3 * 168, 40.0)
    assert configured_model.claude_quota_block(new_work=True, model_type="execute") is not None
    window, _prediction = claude_quota_guard.observed(now=now)
    assert window is not None
    released = claude_quota_guard.released_at(window, now=now)
    assert released is not None and abs(released - (_START + 0.4 * _WEEK)) <= 60
    _observe(monkeypatch, 0.4 * 168 + 0.1, 40.0)
    assert configured_model.claude_quota_block(new_work=True, model_type="execute") is None


@pytest.mark.parametrize(("budget", "blocked"), [("50", False), ("0", True)])
def test_payg_weekly_budget_lets_the_subscription_run_out_first(monkeypatch, budget, blocked) -> None:
    atk_config.save_mutable_settings(
        {"claude_payg_env": "ANTHROPIC_API_KEY=payg-test", "claude_payg_weekly_budget_usd": budget}
    )
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)
    _observe(monkeypatch, 0.51 * 168, 65.0)
    assert (configured_model.claude_quota_block(new_work=True, model_type="execute") is not None) is blocked


def test_reached_blocks_every_launch(monkeypatch) -> None:
    _observe(monkeypatch, 100.0, 100.0)
    block = configured_model.claude_quota_block(new_work=False, model_type="execute")
    assert block is not None and block[2].reason == "reached"


def test_temporary_release_lets_urgent_work_start(monkeypatch) -> None:
    _observe(monkeypatch, 0.3 * 168, 60.0)
    monkeypatch.setattr(config_resolution, "temporary_settings", lambda *_a, **_kw: {"claude_weekly_reserve": "off"})
    assert configured_model.claude_quota_block(new_work=True, model_type="execute") is None


def test_start_refusal_tells_new_work_to_wait_and_finishing_work_to_pass_the_reason(monkeypatch) -> None:
    _observe(monkeypatch, 0.3 * 168, 60.0)
    with pytest.raises(backends.StartCandidateUnavailable, match="Claudeの週の利用枠の保護により") as caught:
        launch_admission.check_claude_quota("execute", new_work=True)
    next_action = caught.value.next_action or ""
    assert "--claude-quota-override" in next_action and "新しい作業" in next_action
    accepted = {flag for item in tool_arguments.START for flag in item.flags}
    assert set(re.findall(r"--[a-z-]+", next_action)) <= accepted
    launch_admission.check_claude_quota("execute", new_work=False)


def _condition(monkeypatch: pytest.MonkeyPatch, condition: str) -> list[tuple[str, str, str]]:
    candidates = [("claude", "opus[1m]", "medium")]
    if condition == "credits-without-balance":
        atk_config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=credits-test"})
        monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)
        monkeypatch.setattr(
            launch_admission.api_credits,
            "order",
            lambda connections, key, **_kw: sorted(connections, key=lambda connection: key(connection) == "credits"),
        )
    elif condition in {"agy-0", "agy-100"}:
        candidates.append(("agy", "gemini-3-pro", "high"))
        monkeypatch.setattr(configured_model.shutil, "which", lambda name: f"/usr/bin/{name}")
        exhausted = condition == "agy-0"
        monkeypatch.setattr(antigravity_usage, "antigravity_exhausted_until", lambda *_a, **_kw: _RESET if exhausted else None)
        monkeypatch.setattr(config_resolution, "agy_credits_ready", lambda _model: False)
    elif condition == "reserve-null":
        limit_policies.use(monkeypatch, "claude", reserve_percent=None)
    monkeypatch.setattr(atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: candidates)
    return candidates


_CONDITIONS = ["credits-without-balance", "agy-0", "agy-100", "five-hour", "reserve-null"]


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", _CONDITIONS)
async def test_process_loop_new_work_does_not_use_the_subscription_over_the_pace(tmp_path, monkeypatch, condition) -> None:
    from agent_toolkit._testing.agents_server_support_common import FakeBackend, _install_backend, _manager_with_fake

    _observe(monkeypatch, 0.3 * 168, 60.0)
    candidates = _condition(monkeypatch, condition)
    async with _manager_with_fake("claude") as (manager, claude_backend):
        agy_backend = FakeBackend(manager.sessions, "agy", "reply_started")
        _install_backend(manager, "agy", agy_backend)
        monkeypatch.setattr(manager, "launcher_session_id", lambda: _ORCHESTRATOR)
        if condition == "agy-100":
            result = await manager.start("execute", "新しいWIの実装", str(tmp_path))
            assert result["engine"] == "agy"
        else:
            with pytest.raises(session_errors.ActionableRuntimeError):
                await manager.start("execute", "新しいWIの実装", str(tmp_path))
        assert not claude_backend.start_calls
        assert any(candidate[0] == "claude" for candidate in candidates)


def _expired_credits(monkeypatch: pytest.MonkeyPatch) -> int:
    now = _observe(monkeypatch, 12, 17)
    atk_config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=credits-test"})
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)
    credit = claude_connection.candidates("delegate").require_first()
    assert credit.kind == "credits" and credit.api_env_file
    source = api_credits.credit_source(credit.api_env_file)
    assert source
    api_credits.record_shortage("claude", now=now - _HOUR, source=source)
    return now


def test_expired_shortage_keeps_the_pace_stop_visible(tmp_path, monkeypatch, capsys, claude_only) -> None:
    from agent_toolkit._testing.config_support import _main

    now = _expired_credits(monkeypatch)
    assert launch_admission.next_candidate(launch_admission.evaluate("execute")) is None
    assert "新規起動を停止中" in cli.claude_guard_line(now)
    assert _main(tmp_path, "config", "usage") == 0
    output = capsys.readouterr().out
    assert "Claude APIクレジット: 観測の期限切れ" in output
    assert "現在停止中" in next(line for line in output.splitlines() if line.startswith("Claude 週次のペース保護:"))


@pytest.mark.parametrize("trial", ["success", "rejected", "late"])
@pytest.mark.asyncio
async def test_expired_shortage_allows_only_a_credit_trial_during_pace_stop(tmp_path, monkeypatch, claude_only, trial):
    now = _expired_credits(monkeypatch)
    client = QueueClaudeClient([[SystemMessage("credit-trial")]])
    async with claude_manager(monkeypatch, client) as (manager, backend):
        monkeypatch.setattr(manager, "launcher_session_id", lambda: _ORCHESTRATOR)
        if trial == "rejected":
            start = AsyncMock(side_effect=RuntimeError("初期化失敗"))
            monkeypatch.setattr(backend, "_start_owned_task", start)
            with pytest.raises(session_errors.ActionableRuntimeError):
                await manager.start("execute", "新しいWIの実装", str(tmp_path))
            assert [call.kwargs["connection_kind"] for call in start.await_args_list] == ["credits"]
            assert launch_admission.claude_new_work_block() is not None
        else:
            result = await manager.start("execute", "新しいWIの実装", str(tmp_path))
            session = manager.sessions[result["session_id"]]
            assert session.claude_connection == "credits"
            if trial == "late":
                assert session.claude_credit_source
                api_credits.record_shortage("claude", now=now + 1, source=session.claude_credit_source)
                monkeypatch.setattr(api_credits.time, "time", lambda: now + 2)
            client.messages.put_nowait(AssistantMessage("開始"))
            async with asyncio.timeout(15), manager._condition:
                await manager._condition.wait_for(lambda: session.current_turn_output_observed)
            if trial == "late":
                assert launch_admission.claude_new_work_block() is not None
                return
            assert launch_admission.claude_new_work_block() is None
            assert launch_admission.next_candidate(launch_admission.evaluate("execute")) is not None
            assert "新規起動を停止中" not in cli.claude_guard_line(now)


@pytest.mark.parametrize("request_kind", ["reply", "tool"])
@pytest.mark.parametrize("response", ["success", "late", "error"])
@pytest.mark.asyncio
async def test_credit_confirmation_follows_each_request(tmp_path, monkeypatch, claude_only, request_kind, response):
    _expired_credits(monkeypatch)
    first = SDKAssistantMessage(content=[TextBlock("開始")], model="opus", message_id="first")
    if request_kind == "tool":
        first.content.append(ToolUseBlock(id="read", name="Read", input={}))
    client = QueueClaudeClient([[SystemMessage("credit-trial"), first], []])
    async with claude_manager(monkeypatch, client) as (manager, backend):
        monkeypatch.setattr(manager, "launcher_session_id", lambda: _ORCHESTRATOR)
        result = await manager.start("execute", "新しいWIの実装", str(tmp_path))
        session = manager.sessions[result["session_id"]]
        async with asyncio.timeout(15), manager._condition:
            await manager._condition.wait_for(lambda: session.agent_message == "開始")
        assert launch_admission.claude_new_work_block() is None
        if request_kind == "reply":
            client.messages.put_nowait(ResultMessage("状態: completed\n結果: 一"))
            async with asyncio.timeout(15), manager._condition:
                await manager._condition.wait_for(lambda: session.terminal)

        now = _observe(monkeypatch, 13.25, 17)
        assert launch_admission.claude_new_work_block() is not None
        if request_kind == "reply":
            await backend.send_message(session, "追加の依頼")
            assert session.turn_seq == 2
        else:
            assert "read" in session.pending_tool_uses
            client.messages.put_nowait(UserMessage(content=[ToolResultBlock(tool_use_id="read", content="結果")]))
            client.messages.put_nowait(SDKAssistantMessage(content=[TextBlock("末尾")], model="opus", message_id="first"))
            async with asyncio.timeout(15), manager._condition:
                await manager._condition.wait_for(lambda: session.agent_message == "末尾")
            assert launch_admission.claude_new_work_block() is not None
        if response == "late":
            assert session.claude_credit_source
            api_credits.record_shortage("claude", now=now + 1, source=session.claude_credit_source)
        monkeypatch.setattr(api_credits.time, "time", lambda: now + 2)
        error = response == "error"
        client.messages.put_nowait(
            SDKAssistantMessage(
                content=[TextBlock("応答")], model="opus", message_id="next", error="rate_limit" if error else None
            )
        )
        client.messages.put_nowait(ResultMessage("状態: completed\n結果: 二", is_error=error))
        async with asyncio.timeout(15), manager._condition:
            await manager._condition.wait_for(lambda: session.terminal)
        assert (launch_admission.claude_new_work_block() is None) is (response == "success")
        _observe(monkeypatch, 14.25, 17)
        assert launch_admission.claude_new_work_block() is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", _CONDITIONS)
@pytest.mark.parametrize("launcher", [_INTERACTIVE, _LANE, _AUDIT, _RELEASE])
async def test_finishing_and_interactive_launches_keep_using_claude(tmp_path, monkeypatch, condition, launcher) -> None:
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    _observe(monkeypatch, 0.3 * 168, 60.0)
    _condition(monkeypatch, condition)
    async with _manager_with_fake("claude") as (manager, claude_backend):
        monkeypatch.setattr(manager, "launcher_session_id", lambda: launcher)
        result = await manager.start("execute", "作業", str(tmp_path))
        assert result["engine"] == "claude"
        assert claude_backend.start_calls
        session = manager.sessions[result["session_id"]]
        assert session.claude_quota_new_work is False


@pytest.mark.asyncio
async def test_the_start_records_the_new_work_on_the_session(tmp_path, monkeypatch, claude_only) -> None:
    from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

    _observe(monkeypatch, 0.3 * 168, 20.0)
    async with _manager_with_fake("claude") as (manager, _backend):
        monkeypatch.setattr(manager, "launcher_session_id", lambda: _ORCHESTRATOR)
        result = await manager.start("execute", "新しいWIの実装", str(tmp_path))
        session = manager.sessions[result["session_id"]]
        assert session.claude_quota_new_work is True
        assert configured_model.session_new_work(session)
        session.agent_message = "最初の応答"
        assert not configured_model.session_new_work(session)


@pytest.mark.parametrize("kind", ["orchestrator", "audit"])
def test_supervisor_launches_pass_the_finishing_reason(tmp_path, kind) -> None:
    from unittest.mock import AsyncMock

    from agent_toolkit._atk.loop import supervisor
    from agent_toolkit._atk.loop.supervisor_records import FINISHING_REASON

    owner = supervisor.Supervisor(tmp_path / "supervisor", AsyncMock())
    arguments = owner._arguments() if kind == "orchestrator" else owner._audit_arguments()  # noqa: SLF001
    assert arguments["claude_quota_override"] == FINISHING_REASON


@pytest.mark.parametrize("exhausted", [False, True], ids=["agy-100", "agy-0"])
def test_agy_counts_as_another_candidate_only_with_quota_left(monkeypatch, exhausted) -> None:
    monkeypatch.setattr(configured_model.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(config_resolution, "agy_credits_ready", lambda _model: False)
    monkeypatch.setattr(antigravity_usage, "antigravity_exhausted_until", lambda *_a, **_kw: _RESET if exhausted else None)
    assert configured_model._engine_pass1_available(("agy", "gemini-3-pro", "medium"), "execute") is not exhausted  # noqa: SLF001
    monkeypatch.setattr(config_resolution, "agy_credits_ready", lambda _model: True)
    assert configured_model._engine_pass1_available(("agy", "gemini-3-pro", "medium"), "execute")  # noqa: SLF001


@pytest.mark.parametrize(
    ("percent", "stopped"),
    [(25.0, False), (45.0, True), (100.0, True)],
)
def test_status_lines_follow_the_same_judgement(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], percent, stopped
) -> None:
    from agent_toolkit._testing.config_support import _main

    now = _observe(monkeypatch, 0.3 * 168, percent)
    blocked = configured_model.claude_quota_block(new_work=True, model_type="execute") is not None
    assert blocked is stopped
    line = cli.claude_guard_line(now)
    assert ("新規起動を停止中" in line) is stopped
    assert isinstance(claude_guard.claude_guard_state(now), str) is stopped
    assert _main(tmp_path, "config", "usage") == 0
    guard_line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("Claude 週次のペース保護:"))
    assert ("現在停止中" in guard_line) is stopped
    if stopped and percent < 100:
        assert "理由 使用率が前回のリセットからの経過の割合を超えている" in line and "解除見込み" in line
        assert "着手済みの作業を仕上げる起動は`claude_quota_override`" in line
        assert "`--claude-quota-override <理由>`）を付けて起動できる" in line
    assert "不明" in cli.claude_guard_line(now + 3600)


@pytest.mark.parametrize(("budget", "stopped"), [("50", False), ("0", True)])
def test_status_does_not_show_a_stop_while_the_payg_budget_remains(monkeypatch, budget, stopped) -> None:
    atk_config.save_mutable_settings(
        {"claude_payg_env": "ANTHROPIC_API_KEY=payg-test", "claude_payg_weekly_budget_usd": budget}
    )
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)
    now = _observe(monkeypatch, 0.51 * 168, 65.0)
    assert ("新規起動を停止中" in cli.claude_guard_line(now)) is stopped


def test_usage_screen_forecast_uses_the_weekly_average(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_toolkit._atk import config_usage
    from agent_toolkit._common import usage_observation

    _observe(monkeypatch, 0.3 * 168, 60.0)
    snapshot = config_usage.usage_display_snapshot(usage_observation.snapshot(include_history=True), {})
    (window,) = [item for item in snapshot["windows"] if item["engine"] == "claude" and item["window_id"] == "weekly_all"]
    assert "forecast" not in window


def test_cli_rerun_keeps_owner_but_paces_the_orchestrator(monkeypatch) -> None:
    from unittest.mock import patch

    from agent_toolkit._agents_server import direct_launch_quota, tool_commands
    from agent_toolkit._common import runtime_environment

    _observe(monkeypatch, 0.3 * 168, 60.0)
    state = {"supervisor_id": _SUPERVISOR, "orchestrator": _ORCHESTRATOR}
    (orchestrator_identity.supervisor_directory() / state_file.NAME).write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _ORCHESTRATOR)
    with patch.object(orchestrator_identity.subprocess, "run") as run:
        run.return_value.returncode = 0
        assert orchestrator_identity.rerun_as_supervisor(["agents", "start"]) == 0
    env = run.call_args.kwargs["env"]
    owner = env["CLAUDE_CODE_SESSION_ID"]
    assert owner == _SUPERVISOR
    with runtime_environment.bind(tool_commands._caller(env)):
        assert manager_start.quota_new_work(owner)
        assert not manager_start.quota_new_work(_LANE)
        with manager_start_lifecycle.CLAUDE_QUOTA_OVERRIDE.set("仕上げ"):
            assert not manager_start.quota_new_work(owner)
    with runtime_environment.bind(tool_commands._caller(orchestrator_identity.environment(owner))):
        assert not manager_start.quota_new_work(owner)
        assert direct_launch_quota.blocked_reason("claude", "execute", env=env)


def test_rerun_caller_does_not_follow_delegates_or_change_verification() -> None:
    from agent_toolkit._atk import run_command
    from agent_toolkit._common import mcp_environment

    for caller in (_ORCHESTRATOR, "successor"):
        env = {"AGENT_TOOLKIT_ORCHESTRATOR_RERUN_CALLER": caller}
        assert run_command.execution_conditions(env) == run_command.execution_conditions({})
        mcp_environment.strip_conversation_context(env)
        assert not env
