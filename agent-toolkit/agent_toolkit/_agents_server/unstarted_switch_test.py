from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import pathlib
import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import (
    agent_operations,
    api_credits,
    claude,
    claude_plugins,
    connection_plan,
    manager_start_lifecycle,
    resume_waits,
    runner_client,
    runner_manager,
    session_handoff,
    state,
    turn_state,
    unstarted_switch,
)
from agent_toolkit._atk import claude_connection, claude_connection_plan
from agent_toolkit._common import agents_db, delivery_class, startup_features
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import connection_checks, fixed_responses, runner_support
from agent_toolkit._testing.agents_server_support_claude import (
    AssistantMessage,
    FakeClaudeClient,
    ResultMessage,
    SystemMessage,
    claude_manager,
)
from agent_toolkit._testing.delegation_flow_support import _caller as _caller
from agent_toolkit._testing.runner_support import Place, conversation, ended, start_explore
from agent_toolkit._testing.runner_support import _place as _place

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.asyncio]

_REQUEST = "画面の文面を直す"
_UNTRIED = {"startup_document", "claude_quota_override", "new_work", "reply_awaited"}
_KINDS: tuple[claude_connection.ConnectionKind, ...] = ("credits", "subscription")


@pytest.fixture(name="connections")
def _connections(monkeypatch: pytest.MonkeyPatch) -> None:
    connections = tuple(claude_connection.Connection(kind) for kind in _KINDS)
    fixed_responses.connections(monkeypatch, claude_connection.Candidates(connections))
    monkeypatch.setattr(claude_connection, "apply_current_settings", lambda connection, **_kw: connection)


def _rejected(session_id: str, text: str, status: int) -> list[Any]:
    return [SystemMessage(session_id), ResultMessage(text, is_error=True, api_error_status=status)]


async def test_connection_error_message_alone_allows_a_fresh_start(tmp_path: pathlib.Path) -> None:
    session = state.SessionState("failed", str(tmp_path), engine="claude")
    assert not session.has_started_work
    assert unstarted_switch._unstarted(session)
    session.agent_message = "接続失敗"
    assert session.has_started_work
    assert not unstarted_switch._unstarted(session)
    session.status = "failed"
    session.error = {"message": "接続失敗", "connectionDetails": {"credits": {"reason": "api_credits"}}}
    assert session.has_started_work
    assert unstarted_switch._unstarted(session)
    session.diff_changed = True
    assert not unstarted_switch._unstarted(session)


@pytest.mark.usefixtures("connections")
@pytest.mark.parametrize("release_fails", [False, True])
@pytest.mark.parametrize(
    ("text", "status"),
    [("Credit balance is too low · Add funds: clau.de/add-funds", 400), ("Invalid API key · Fix external API key", 401)],
)
async def test_connection_failure_before_any_work_leaves_no_trace_in_the_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, text: str, status: int, release_fails: bool
) -> None:
    failed = FakeClaudeClient([_rejected("failed", text, status)])
    used = FakeClaudeClient([[SystemMessage("used"), AssistantMessage("直した"), ResultMessage("直した")]])
    clients = [failed, used]
    async with claude_manager(monkeypatch, None, client_factory=lambda _options: clients.pop(0)) as (manager, _backend):
        await manager.start("claude:haiku/low", _REQUEST, str(tmp_path))
        session = manager.sessions["failed"]
        assert session.claude_api_resume_pending and unstarted_switch.applies(session)
        area = tmp_path / "claude-plugin-input-old"
        area.touch()
        reloader = claude_plugins.ClaudePluginReloader({}, asyncio.get_running_loop())
        reloader._area = area
        release = _backend.release_session

        async def release_old(old: state.SessionState) -> None:
            await release(old)
            await reloader.close()
            if release_fails:
                raise OSError("旧接続の解放失敗")

        with monkeypatch.context() as during_switch:
            during_switch.setattr(_backend, "release_session", release_old)
            successor = await unstarted_switch.switch(manager, session)
        assert reloader._closed and area.exists()
        assert successor is not None and successor.session_id == "used"
        assert manager.sessions["used"] is successor
        assert successor.claude_connection == "subscription"
        assert set(successor.claude_blocks) == {"credits"}, "同じ接続を試し直さない"
        assert "failed" not in manager.sessions
    assert len(used.queries) == 1 and _REQUEST in used.queries[0]
    assert text not in used.queries[0] and "接続先を切り替えて" not in used.queries[0]


@pytest.fixture(name="rejects_first")
def _rejects_first(monkeypatch: pytest.MonkeyPatch, place: Place) -> None:
    run = runner_support.Engine._run

    def reject_first(self: runner_support.Engine, session: state.SessionState) -> None:
        if len(place.prompts) > 1:
            run(self, session)
            return
        session.claude_connection = "subscription"
        session.claude_blocks["credits"] = claude_connection_plan.refused("credits", "api_credits", time.time())
        session.hold_result(turn_state.ClaudeConnectionWait({"status": "failed", "agent_message": "", "error": None}))

    monkeypatch.setattr(runner_support.Engine, "_run", reject_first)
    place.release.set()


@pytest.mark.usefixtures("rejects_first")
async def test_agent_restarts_the_request_and_returns_one_result(
    caller: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, place: Place
) -> None:
    async with conversation(tmp_path, monkeypatch) as asker:
        started = await start_explore(asker, caller)
        await ended(started["session_id"])
    assert len(place.prompts) == 2 and place.prompts[0] == place.prompts[1]
    with agents_db.connect() as connection:
        reports = agents_db.pending_reports(connection, [started["session_id"]])
        assert [report["kind"] for report in reports] == ["result"]
        assert "依頼2件" in reports[0]["body"]


@pytest.mark.usefixtures("rejects_first")
async def test_restart_keeps_every_launch_option_and_can_be_handed_off(
    caller: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, place: Place
) -> None:
    monkeypatch.setattr(session_handoff, "prepare_prompt", lambda predecessor, **_options: predecessor.prompt)
    begin = runner_manager.RunnerManager._start_conversation
    contexts: list[contextvars.Context] = []
    arguments: list[dict[str, Any]] = []

    async def observed(self: runner_manager.RunnerManager, *args: Any, **options: Any) -> Any:
        contexts.append(contextvars.copy_context())
        arguments.append(inspect.signature(begin).bind(self, *args, **options).arguments)
        return await begin(self, *args, **options)

    monkeypatch.setattr(runner_manager.RunnerManager, "_start_conversation", observed)
    async with conversation(tmp_path, monkeypatch) as asker:
        with (
            state.MODEL_OVERRIDE_RECORD.set(
                "モデル設定の上書き: 工程=delegate; 指定値=claude:haiku/low; 区分=user_instruction。"
            ),
            startup_features.selection("full"),
            manager_start_lifecycle.PAYG_ONLY_ENGINES.set(frozenset({"codex"})),
        ):
            started = await runner_client.start(
                asker,
                "delegate",
                _REQUEST,
                str(caller),
                label="試行",
                model_type=runner_support.HAIKU,
                startup_inputs={"対象": "画面"},
                explicit_role_model=True,
                excluded_candidates={("codex", "excluded", "low"): "呼出元が外した"},
            )
        await ended(started["session_id"])
        with agents_db.connect() as connection:
            opening = agents_db.opening_request(connection, started["session_id"])
            assert opening is not None
            launch = json.loads(agents_db.message(connection, opening)["body"])
        assert {key for key, value in launch.items() if not value} <= _UNTRIED, "足した指定に値を与えて確かめる"
        first, second = contexts
        changed = {name for name in {*first, *second} if first.run(name.get, None) != second.run(name.get, None)}
        # 利用枠の扱いは、最初の起動で決めた結果を渡す。 pyfltr: allow-comment(判断の理由)
        assert changed <= {manager_start_lifecycle.CLAUDE_QUOTA_NEW_WORK, connection_plan.STARTING_BLOCKS}
        given = [{key: value for key, value in options.items() if value is not None} for options in arguments]
        assert {key: given[1].get(key) for key in given[0]} == given[0]
        assert (await agent_operations.start(handoff_from=started["session_id"]))["session_id"] == started["session_id"]
        await ended(started["session_id"])
    assert len(place.prompts) == 3


@pytest.mark.usefixtures("connections")
@pytest.mark.parametrize("case", ["shared", "unknown", "already_failed"])
async def test_continuation_avoids_credits_while_the_shortage_is_known(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    session = state.SessionState("ended", str(tmp_path), engine="claude", claude_connection="credits")
    if case != "unknown":
        api_credits.record_shortage("claude")
    if case == "already_failed":
        session.claude_blocks["subscription"] = claude_connection_plan.refused("subscription", "authentication", time.time())
    async with claude.ClaudeServerManager() as backend:
        start = AsyncMock(return_value=session)
        monkeypatch.setattr(backend, "_start_owned_task", start)
        existing = session if case == "already_failed" else None
        resuming = backend.resume(
            "ended", state.ResumePrompt("続行"), str(tmp_path), connection_kind="credits", existing_session=existing
        )
        if case == "already_failed":
            with pytest.raises(ActionableError, match="次に試す時刻") as refused:
                await resuming
            assert delivery_class.classify(refused.value) == delivery_class.RESENDABLE
            assert not start.await_count and session.turn_seq == 0, "残高がないと分かっている接続で始めた"
            return
        await resuming
    assert start.await_args is not None
    assert start.await_args.kwargs["connection_kind"] == ("subscription" if case == "shared" else "credits")


async def test_credit_shortage_wait_moves_on_once_the_subscription_can_be_confirmed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kinds: list[claude_connection.ConnectionKind] = ["credits"]
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_a, **_kw: claude_connection.Candidates(tuple(claude_connection.Connection(kind) for kind in kinds)),
    )
    session = state.SessionState("waiting", str(tmp_path), engine="claude", claude_connection="credits")
    session.status = "running"
    session.model_output_observed = True
    failure = {"status": "failed", "agent_message": "", "error": {"message": "Credit balance is too low"}}
    assert resume_waits.begin_usage_limit_wait(session, failure)
    assert session.usage_limit_resume_at is not None and session.api_error is not None
    assert "サブスクリプション" in session.api_error["payg_reason"]
    assert session.usage_limit_resume_at - asyncio.get_running_loop().time() > 3000, "残高を待つ間は1時間試さない"
    async with claude_manager(monkeypatch, None) as (manager, _backend):
        manager.sessions[session.session_id] = session
        await connection_checks.check_wait(manager, session)
        assert session.usage_limit_resume_at is not None and session.claude_connection == "credits"
        kinds.append("subscription")
        await connection_checks.check_wait(manager, session)
    assert session.claude_connection == "subscription" and session.claude_api_resume_pending
    assert "subscription" not in session.claude_blocks, "サブスクリプションの上限ではない"


@pytest.mark.usefixtures("connections")
@pytest.mark.parametrize("known", [True, False])
async def test_followup_to_a_running_cli_avoids_credits_while_the_shortage_is_known(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    def turn() -> list[Any]:
        return [SystemMessage("worker"), AssistantMessage("直した"), ResultMessage("状態: completed\n結果: 直した")]

    monkeypatch.setattr(claude_connection, "outside_order", lambda *_args: False)
    first, second = FakeClaudeClient([turn(), turn()]), FakeClaudeClient([turn()])
    clients = [first, second]
    async with claude_manager(monkeypatch, None, client_factory=lambda _options: clients.pop(0)) as (manager, _backend):
        await manager.start("claude:haiku/low", _REQUEST, str(tmp_path))
        session = manager.sessions["worker"]
        async with manager._condition:
            await manager._condition.wait_for(lambda: session.result_available)
        if known:
            api_credits.record_shortage("claude")
        await manager.send_message("worker", "もう1つ直す")
        async with manager._condition:
            await manager._condition.wait_for(lambda: session.result_available and session.turn_seq == 2)
    used = second if known else first
    assert [any("もう1つ直す" in query for query in client.queries) for client in (first, second)] == [
        client is used for client in (first, second)
    ]


@pytest.mark.parametrize("worked", [False, True])
async def test_late_subscription_leaves_the_wait_to_the_usual_continuation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, worked: bool
) -> None:
    session = state.SessionState("waiting", str(tmp_path), engine="claude", claude_connection="credits", model_type="execute")
    hold = turn_state.UsageLimitWait({"status": "failed", "agent_message": "", "error": None}, 0.0)
    session.hold_result(hold)
    session.model_output_observed = worked
    decision = claude_connection_plan.Move(claude_connection.Connection("subscription"))
    async with claude_manager(monkeypatch, None) as (manager, _backend):
        resumed = AsyncMock()
        monkeypatch.setattr(manager, "_resume_claude_wait", resumed)
        await manager._apply_check(session, hold, decision)
        assert not resumed.await_count and session.claude_api_resume_pending
        assert session.claude_connection == "subscription"
        await manager._advance_pending_result(session)
    assert resumed.await_args is not None
    assert "接続先を切り替えて" in resumed.await_args.args[1] and "従量課金" not in resumed.await_args.args[1]


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.parametrize("observed", ["none", "text", "tool"])
async def test_delayed_credit_shortage_after_start_timeout_switches_only_before_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, observed: str
) -> None:
    from types import SimpleNamespace

    from agent_toolkit._agents_server import claude_quota_guard_test, manager_start
    from agent_toolkit._atk import config as atk_config
    from agent_toolkit._testing.agents_server_support import FakeBackend, install_backend

    claude_quota_guard_test._record_claude_weekly(monkeypatch, percent=60.0, remaining_seconds=round(0.70 * 7 * 86400))
    atk_config.save_mutable_settings(
        {
            "claude_credits_env": "ANTHROPIC_API_KEY=credits-test\n",
            "claude_payg_weekly_budget_usd": "0",
        }
    )
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        atk_config,
        "parse_unresolved_model_candidates",
        lambda *_a, **_kw: [("claude", "sonnet[1m]", "low"), ("codex", "gpt-6.3-astra", "medium")],
    )
    api_credits.clear()
    release = asyncio.Event()

    class _DelayedClient(FakeClaudeClient):
        async def receive_messages(self) -> Any:
            yield SystemMessage("delayed-claude")
            await release.wait()
            if observed == "text":
                yield AssistantMessage("着手")
            elif observed == "tool":
                tool_message = AssistantMessage("")
                tool_message.content = [SimpleNamespace(type="tool_use", name="Bash", input={"command": "true"})]
                yield tool_message
            yield ResultMessage(
                "Credit balance is too low · Add funds: clau.de/add-funds",
                is_error=True,
                api_error_status=400,
            )

    async with claude_manager(monkeypatch, None, client_factory=lambda _options: _DelayedClient([])) as (manager, _backend):
        codex = FakeBackend(manager.sessions, "codex", "reply_started")
        install_backend(manager, "codex", codex)
        monkeypatch.setattr(manager_start, "quota_new_work", lambda _launcher: True)
        orig_await = manager._await_start_outcome
        monkeypatch.setattr(manager, "_await_start_outcome", lambda s, timeout=0.05: orig_await(s, timeout=0.05))
        started = await manager.start("chores", _REQUEST, str(tmp_path))
        assert started["engine"] == "claude" and started["status"] == "running"
        session = manager.sessions[started["session_id"]]
        release.set()
        async with manager._condition:
            await manager._condition.wait_for(lambda: session.result_available or session.claude_api_resume_pending)
        if observed == "none":
            assert session.status == "failed"
            assert not session.model_output_observed
            assert unstarted_switch.applies(session)
            successor = await unstarted_switch.switch(manager, session)
            assert successor is not None and successor.engine == "codex"
            assert "delayed-claude" not in manager.sessions
        else:
            assert session.has_started_work
            assert not unstarted_switch.applies(session)


async def test_delayed_credit_shortage_in_runner_restarts_on_codex_and_returns_one_result(
    caller: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, place: Place
) -> None:
    from agent_toolkit._atk import claude_connection_plan as plan_mod
    from agent_toolkit._atk import config as atk_config

    monkeypatch.setattr(
        atk_config,
        "parse_unresolved_model_candidates",
        lambda *_a, **_kw: [("claude", "haiku", "low"), ("codex", "gpt-6.3-astra", "medium")],
    )
    run = runner_support.Engine._run
    engines: list[str] = []

    def fail_late_credits(self: runner_support.Engine, session: state.SessionState) -> None:
        engines.append(session.engine)
        if len(place.prompts) > 1:
            run(self, session)
            return
        session.engine = "claude"
        session.claude_connection = "credits"
        session.agent_message = "Credit balance is too low · Add funds: clau.de/add-funds"
        session.status = "failed"
        session.error = {
            "message": f"Claude接続候補が全て不成立。{plan_mod.SUBSCRIPTION_HELD_DIAGNOSTIC}",
            "connectionDetails": {"credits": {"reason": "api_credits", "waits": False, "apiErrorStatus": 400}},
        }
        session.record_turn_completed()
        session.touch()

    monkeypatch.setattr(runner_support.Engine, "_run", fail_late_credits)
    place.release.set()
    async with conversation(tmp_path, monkeypatch) as asker:
        started = await runner_client.start(asker, "explore", _REQUEST, str(caller), label="遅延切替", model_type="chores")
        await ended(started["session_id"])
    assert engines == ["claude", "codex"]
    assert len(place.prompts) == 2 and all(_REQUEST in text for text in place.prompts)
    with agents_db.connect() as connection:
        reports = agents_db.pending_reports(connection, [started["session_id"]])
        assert [report["kind"] for report in reports] == ["result"]
        assert "依頼2件" in reports[0]["body"]
