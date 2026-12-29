from __future__ import annotations

import asyncio
import datetime
import json
import pathlib
import time
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest
from claude_agent_sdk._internal.message_parser import parse_message

from agent_toolkit._agents_server import claude, manager, result_contract, resume_waits, state, state_publication
from agent_toolkit._atk import claude_connection, usage_refresh
from agent_toolkit._common import host_homes, quota_recovery
from agent_toolkit._testing import late_descendant, limit_policies, manager_conversation
from agent_toolkit._testing.agents_server_support import (
    AssistantMessage,
    FakeBackend,
    ResultMessage,
    configure_claude_payg,
    install_backend,
)

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")


@pytest.mark.parametrize("kind", ["five_hour", "seven_day", "seven_day_overage_included"])
@pytest.mark.parametrize("route", ["changed", "same", "direct", "result"])
@pytest.mark.asyncio
async def test_started_claude_keeps_wait_target_despite_stage_model_change(
    kind: str, route: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "claude:before/medium")
    limit_policies.use(monkeypatch, "claude", wait="always")
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    cli = _RetryCLI("changed-model-retry")
    resumed = _RetryCLI("changed-model-retry")
    clients = iter([cli, resumed])
    async with (
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: next(clients)) as backend,
    ):
        install_backend(owner, "claude", backend)
        started = await owner.start(
            "claude:before/medium" if route == "direct" else "chores", "既存の仕事を維持する", str(tmp_path)
        )
        if route != "same":
            monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "claude:after/medium")
        cli.messages.put_nowait(AssistantMessage("着手済みの作業"))
        cli.messages.put_nowait(_limit(kind))
        if route == "result":
            cli.messages.put_nowait(ResultMessage("API Error: 429", is_error=True, api_error_status=429))
        else:
            cli.messages.put_nowait(_retry())
        if route in {"changed", "result"} and kind == "seven_day_overage_included":
            result = await manager_conversation.wait(owner)
            assert result["status"] == "failed", result
            assert result["error"]["configuredModelChanged"] is True
            assert "--handoff-from" in result["next_action"]
            assert owner.sessions[started["session_id"]].usage_limit_resume_at is None
        else:
            await _wait_reason(owner, started["session_id"])
            if kind in {"five_hour", "seven_day"}:
                assert owner.sessions[started["session_id"]].usage_limit_resume_at is not None
            assert owner.sessions[started["session_id"]].status == "running"
            assert "configuredModelChanged" not in (owner.sessions[started["session_id"]].error or {})
            if route == "result":
                session = owner.sessions[started["session_id"]]
                assert session.usage_limit is not None
                assert resume_waits.resume_on_usage_recovery(session, session.usage_limit)
                manager_conversation.activate(owner)
                while not resumed.queries:
                    await asyncio.sleep(0.01)
                resumed.messages.put_nowait(ResultMessage("状態: completed\n結果: 再開後の結果"))
                result = await manager_conversation.wait(owner)
                assert result["status"] == "completed" and result["session_id"] == started["session_id"]
            elif route == "changed":
                stopped = await owner.kill(started["session_id"], timeout=5)
                assert stopped["status"] == "interrupted"


@pytest.mark.parametrize("kind", ["seven_day", "seven_day_overage_included"])
@pytest.mark.asyncio
async def test_changed_model_rejection_before_init_resolves_start(kind, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "claude:before/medium")
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    cli = _RetryCLI("early-model-retry", initial=[_limit(kind), _retry()])
    query = cli.query

    async def change_setting(prompt):
        await query(prompt)
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "claude:after/medium")

    monkeypatch.setattr(cli, "query", change_setting)
    async with (
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: cli) as backend,
    ):
        install_backend(owner, "claude", backend)
        started = await owner.start("chores", "既存の仕事を維持する", str(tmp_path))
        assert started["status"] == "failed"
        assert owner.sessions[started["session_id"]].error["configuredModelChanged"] is True


class _RetryCLI:
    def __init__(self, session_id: str, *, initial: list[Any] | None = None, fail_on_interrupt: bool = False) -> None:
        self.messages: asyncio.Queue[Any] = asyncio.Queue()
        self.queries: list[str] = []
        self.disconnected = False
        self.interrupted = asyncio.Event()
        self.fail_on_interrupt = fail_on_interrupt
        self._transport: Any = None
        for message in initial or []:
            self.messages.put_nowait(message)
        self.messages.put_nowait(parse_message({"type": "system", "subtype": "init", "session_id": session_id}))

    async def connect(self) -> None:
        pass

    async def query(self, prompt: str) -> None:
        self.queries.append(prompt)

    def receive_messages(self):
        async def stream():
            while True:
                yield await self.messages.get()

        return stream()

    async def interrupt(self) -> None:
        self.interrupted.set()
        if self.fail_on_interrupt:
            failure = ResultMessage("遅れて届いた利用上限", is_error=True, api_error_status=429)
            self.messages.put_nowait(failure)

    async def disconnect(self) -> None:
        self.disconnected = True


def _retry(status: int = 429) -> Any:
    # Claude Code 2.1.309のsystem/api_error→api_retry変換が返す形を実SDKパーサーへ渡す。 pyfltr: allow-comment(外部制約)
    return parse_message(
        {
            "type": "system",
            "subtype": "api_retry",
            "attempt": 2,
            "max_retries": 301,
            "retry_delay_ms": 21600000,
            "error_status": status,
            "error": "rate_limit_error" if status == 429 else "overloaded_error",
        }
    )


def _limit(kind: str) -> Any:
    return parse_message(
        {
            "type": "rate_limit_event",
            "uuid": "limit",
            "session_id": "retry-flow",
            "rate_limit_info": {"status": "rejected", "rateLimitType": kind, "resetsAt": 2000000000},
        }
    )


async def _wait_reason(owner: manager.AgentsServerManager, session_id: str) -> dict[str, Any]:
    while True:
        shown = await manager_conversation.show(owner, session_id)
        if shown.get("api_error"):
            return shown
        await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("countdown_sample", "model_type"),
    [(False, "claude:opus/medium"), (True, "claude:opus/medium"), (False, "review")],
)
@pytest.mark.asyncio
async def test_long_five_hour_retry_waits_after_credit_shortage(tmp_path, monkeypatch, caplog, countdown_sample, model_type):
    if model_type == "review":
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", "codex:gpt-test/medium,claude:opus/medium")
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
    credit_file = tmp_path / "credits.env"
    credit_file.write_text("ANTHROPIC_API_KEY=credits-test\n", encoding="utf-8")
    caplog.set_level("INFO", logger="agent-toolkit.agents-server.claude")
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates(
            (claude_connection.Connection("credits", str(credit_file)), claude_connection.Connection("subscription"))
        ),
    )
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    initial, resumed = _RetryCLI("long-retry"), _RetryCLI("long-retry")
    clients = iter((initial, resumed))
    delay = 5_597_714
    async with (
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: next(clients)) as backend,
    ):
        install_backend(owner, "claude", backend)
        if model_type == "review":
            install_backend(owner, "codex", FakeBackend(owner.sessions, "codex"))
        started = await owner.start(model_type, "作業を継続する", str(tmp_path))
        manager_conversation.activate(owner)
        session_id = started["session_id"]
        assert owner.sessions[session_id].claude_connection == "credits"
        initial.messages.put_nowait(ResultMessage("Credit balance is too low", is_error=True, api_error_status=400))
        while not resumed.queries:
            await asyncio.sleep(0.01)
        session = owner.sessions[session_id]
        assert session.claude_connection == "subscription"
        now = datetime.datetime.now(datetime.UTC)
        resets = int(now.timestamp()) + delay // 1000
        record = host_homes.claude_config_dir() / "projects" / "fixture" / f"{session_id}.jsonl"
        record.parent.mkdir(parents=True, exist_ok=True)
        event = {
            "type": "system",
            "subtype": "api_error",
            "timestamp": now.isoformat(),
            "retryAttempt": 1,
            "maxRetries": 300,
            "retryInMs": delay,
            "error": {"status": 429, "rateLimits": {"rateLimitType": "five_hour", "resetsAt": resets}},
        }
        events = [event]
        if countdown_sample:
            events.append({**event, "retryInMs": delay - 30_000})
        record.write_text("".join(f"{json.dumps(item)}\n" for item in events), encoding="utf-8")
        resumed.messages.put_nowait(
            parse_message(
                {
                    "type": "system",
                    "subtype": "api_retry",
                    "attempt": 1,
                    "max_retries": 300,
                    "retry_delay_ms": delay,
                    "error_status": 429,
                    "error": "rate_limit_error",
                }
            )
        )
        resumed.messages.put_nowait(ResultMessage("API Error: 429", is_error=True, api_error_status=429))
        while session.usage_limit_resume_at is None and not session.terminal:
            await asyncio.sleep(0.01)
        assert session.status == "running" and session.usage_limit_resume_at is not None
        assert session.api_error is not None and session.api_error["limit_type"] == "five_hour"
        assert f"attempt=1 max_retries=300 retry_delay_ms={delay}" in caplog.text
        assert "match=matched" in caplog.text
        while "model_checked=True model_changed=False" not in caplog.text:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("launch_kind", ["delegate", "explore", "write", "shell"])
@pytest.mark.parametrize("source", ["before-init", "after-init", "after-retry", "record"])
@pytest.mark.asyncio
@pytest.mark.cpu_limit(
    2.5,
    reason=(
        "模擬CLI2台を使い通知位置4種とmode4種の公開start/waitで同会話への復帰を検証する最小系列（Linux CI CP"
        "U合計最大1.016秒）。"
    ),
)
async def test_weekly_retry_continues_same_session_on_api(
    launch_kind: state.LaunchKind, source: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if source == "after-retry":

        def fail_observation(_info: Any) -> None:
            raise OSError("観測先へ保存できない")

        monkeypatch.setattr(usage_refresh, "record_claude_event", fail_observation)
    configure_claude_payg(monkeypatch)
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    cli = _RetryCLI("retry-flow", initial=[_limit("seven_day"), _retry()] if source == "before-init" else None)
    resumed = _RetryCLI("retry-flow")
    clients = iter([cli, resumed])
    async with (
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: next(clients)) as backend,
    ):
        install_backend(owner, "claude", backend)
        started = await owner.start("claude:opus/medium", "残る作業を完遂する", str(tmp_path), launch_kind=launch_kind)
        manager_conversation.activate(owner)
        session_id = started["session_id"]
        if source == "record":
            record = host_homes.claude_config_dir() / "projects" / "fixture" / f"{session_id}.jsonl"
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(
                json.dumps(
                    {
                        "type": "system",
                        "subtype": "api_error",
                        "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
                        "retryAttempt": 2,
                        "maxRetries": 301,
                        "retryInMs": 21600000,
                        "error": {"status": 429, "rateLimits": {"rateLimitType": "seven_day", "resetsAt": 2000000000}},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        elif source == "after-init":
            cli.messages.put_nowait(_limit("seven_day"))
        if source != "before-init":
            cli.messages.put_nowait(_retry())
        if source == "after-retry":
            cli.messages.put_nowait(_limit("seven_day"))
        while not resumed.queries:
            await asyncio.sleep(0)
        assert cli.disconnected
        assert owner.sessions[session_id].claude_connection == "payg"
        completed = "状態: completed\n結果: APIで残る作業を完了した"
        resumed.messages.put_nowait(ResultMessage(completed))
        result = await manager_conversation.wait(owner)
        assert (result["session_id"], result["agent_message"]) == (session_id, completed)


@pytest.mark.asyncio
async def test_weekly_api_resume_retains_request_followup_and_completed_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_claude_payg(monkeypatch)
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    request = "一覧の素材を完成させてから、配布用の索引を作る"
    followup = "索引には素材の作成者名も含める"
    completed_work = "完了済み: 素材一覧と作成者名を確定した。残作業: 配布用索引の作成"
    histories: dict[str, list[str]] = {}
    clients: list[Any] = []

    class HistoryCLI(_RetryCLI):
        def __init__(self, options: Any) -> None:
            super().__init__("retry-flow")
            self.api_connection = bool(options.env.get("ANTHROPIC_API_KEY"))
            self.history = histories.setdefault(options.resume, []) if options.resume else []
            if not options.resume:
                histories["retry-flow"] = self.history
            self.restored_history = tuple(self.history)
            self.resume_id = options.resume

        async def query(self, prompt: str) -> None:
            await super().query(prompt)
            self.history.append(prompt)
            if self.api_connection:
                restored = (
                    entry.replace(result_contract.INITIAL_FREEFORM_RESULT_GUIDANCE, "") for entry in self.restored_history
                )
                body = "状態: completed\n" + "\n".join(restored) + "\n残作業の索引を作成した"
                self.messages.put_nowait(AssistantMessage(body))
                self.messages.put_nowait(ResultMessage(body))

        def complete_material(self) -> None:
            self.history.append(completed_work)
            self.messages.put_nowait(AssistantMessage(completed_work))

    def factory(options: Any) -> HistoryCLI:
        client = HistoryCLI(options)
        clients.append(client)
        return client

    async with (
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=factory) as backend,
    ):
        install_backend(owner, "claude", backend)
        started = await owner.start("claude:opus/medium", request, str(tmp_path))
        session = owner.sessions[started["session_id"]]
        clients[0].complete_material()
        while session.agent_message != completed_work:
            await asyncio.sleep(0)
        assert (await owner.send_message(session.session_id, followup))["delivery"] == "steered"
        assert len(clients[0].queries) == 2
        manager_conversation.activate(owner)
        clients[0].messages.put_nowait(_limit("seven_day"))
        clients[0].messages.put_nowait(_retry())
        result = await manager_conversation.wait(owner)
        assert len(clients) == 2
        assert clients[0].disconnected
        resumed = clients[1]
        assert resumed.api_connection and resumed.resume_id == session.session_id
        assert any(request in entry for entry in resumed.restored_history)
        assert any(followup in entry for entry in resumed.restored_history)
        assert completed_work in resumed.restored_history
        assert owner.sessions[session.session_id] is session
        assert session.prompt == request and session.followup_prompts == (followup,)
        assert result["status"] == "completed" and result["session_id"] == started["session_id"]
        assert all(text in result["agent_message"] for text in (request, followup, completed_work, "残作業の索引を作成した"))


@pytest.mark.parametrize("late_failure", [False, True])
@pytest.mark.asyncio
async def test_retry_kill_reclaims_owner_without_rescheduling(
    late_failure: bool, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    cli = _RetryCLI("retry-flow", fail_on_interrupt=late_failure)
    async with (
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: cli) as backend,
    ):
        install_backend(owner, "claude", backend)
        started = await owner.start("claude:opus/medium", "処理", str(tmp_path))
        cli.messages.put_nowait(_limit("five_hour"))
        cli.messages.put_nowait(_retry())
        shown = await _wait_reason(owner, started["session_id"])
        assert shown["api_error"]["limit_type"] == "five_hour"
        result = await owner.kill(started["session_id"], timeout=5)
        assert result["status"] == "interrupted"
        assert cli.disconnected
        session = owner.sessions[started["session_id"]]
        assert session.usage_limit_resume_at is None
        assert not session.claude_api_resume_pending
        assert len(cli.queries) == 1


@pytest.mark.parametrize("status", [429, 529])
@pytest.mark.asyncio
async def test_unclassified_retry_is_published_and_cleared_on_response(
    status: int, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    cli = _RetryCLI("retry-flow")
    async with (
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: cli) as backend,
    ):
        install_backend(owner, "claude", backend)
        started = await owner.start("claude:opus/medium", "処理", str(tmp_path))
        cli.messages.put_nowait(_retry(status))
        shown = await _wait_reason(owner, started["session_id"])
        assert shown["api_error"]["http_status"] == status
        assert "limit_type" not in shown["api_error"]
        assert not owner.sessions[started["session_id"]].awaiting_auto_resume
        cli.messages.put_nowait(
            parse_message(
                {
                    "type": "stream_event",
                    "event": {"type": "message_start"},
                    "uuid": "start",
                    "session_id": "retry-flow",
                }
            )
        )
        while (await manager_conversation.show(owner, started["session_id"])).get("api_error"):
            await asyncio.sleep(0.01)
        assert not cli.disconnected


@pytest.mark.asyncio
async def test_retry_kill_verifies_cli_process_exit(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    with late_descendant.held_process(tmp_path) as process:
        cli = _RetryCLI("retry-flow")
        cli._transport = SimpleNamespace(_process=process)
        async with (
            manager.AgentsServerManager() as owner,
            claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: cli) as backend,
        ):
            install_backend(owner, "claude", backend)
            started = await owner.start("claude:opus/medium", "処理", str(tmp_path))
            cli.messages.put_nowait(_retry(529))
            await _wait_reason(owner, started["session_id"])
            result = await owner.kill(started["session_id"], timeout=15)
            assert result["status"] == "interrupted"
            assert process.wait(timeout=0) is not None


@pytest.mark.parametrize("outcome", ["interrupt", "failure", "force-connect", "force-init"])
@pytest.mark.asyncio
async def test_api_switch_serializes_kill_and_reports_switch_failure(
    outcome: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_claude_payg(monkeypatch)
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    cli = _RetryCLI("retry-flow")
    resumed = _RetryCLI("retry-flow")
    opening = asyncio.Event()
    release = asyncio.Event()

    async def pause(*_args: Any) -> None:
        opening.set()
        await release.wait()
        if outcome == "failure":
            raise RuntimeError("API接続の初期化失敗")

    clients = iter([cli, resumed])
    async with (
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: next(clients)) as backend,
    ):
        install_backend(owner, "claude", backend)
        started = await owner.start("claude:opus/medium", "処理", str(tmp_path))
        session = owner.sessions[started["session_id"]]
        if outcome == "force-init":
            monkeypatch.setattr(session, "attach_executor_async", pause)
        else:
            monkeypatch.setattr(resumed, "connect", pause)
        manager_conversation.activate(owner)
        cli.messages.put_nowait(_limit("seven_day"))
        cli.messages.put_nowait(_retry())
        await opening.wait()
        notifications: list[str] = []

        def record(ended: state.SessionState) -> None:
            if ended is session:
                notifications.append(ended.status)

        terminal_during_init_log: list[bool] = []
        prior_error = {"message": "停止前の診断"}
        if outcome == "force-init":
            session.error = prior_error.copy()
        elif outcome == "failure":
            original_public = claude._InitializationDiagnostic.public_async

            async def inspect_during_init_log(self: Any) -> Mapping[str, object]:
                terminal_during_init_log.append(session.terminal)
                return await original_public(self)

            monkeypatch.setattr(claude._InitializationDiagnostic, "public_async", inspect_during_init_log)
        state_publication.add_terminal_listener(record)
        try:
            if outcome == "failure":
                release.set()
                result = await manager_conversation.wait(owner)
            elif outcome == "interrupt":
                kill = asyncio.create_task(owner.kill(session.session_id))
                release.set()
                result = await kill
            else:
                result = await owner.kill(session.session_id, force=True)
        finally:
            state_publication.remove_terminal_listener(record)
        assert notifications == [result["status"]]
        assert not session.awaiting_auto_resume
        if outcome == "failure":
            assert terminal_during_init_log == [False]
            assert result["status"] == "failed"
            assert "初期化失敗" in result["error"]["message"]
            assert result["error"]["cause"]["apiErrorStatus"] == 429
        else:
            assert result["status"] == "interrupted"
            assert result.get("error") == (prior_error if outcome == "force-init" else None)
        assert cli.disconnected and resumed.disconnected


@pytest.mark.asyncio
async def test_api_switch_cancellation_terminates_session(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure_claude_payg(monkeypatch)
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    cli = _RetryCLI("retry-flow")
    resumed = _RetryCLI("retry-flow")
    connect_started = asyncio.Event()

    async def connect() -> None:
        connect_started.set()
        await asyncio.Future()

    monkeypatch.setattr(resumed, "connect", connect)
    clients = iter([cli, resumed])
    async with (
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: next(clients)) as backend,
    ):
        install_backend(owner, "claude", backend)
        started = await owner.start("claude:opus/medium", "処理", str(tmp_path))
        cli.messages.put_nowait(_limit("seven_day"))
        cli.messages.put_nowait(_retry())
        session = owner.sessions[started["session_id"]]
        while not session.claude_api_resume_pending:
            await asyncio.sleep(0.01)
        resume_task = asyncio.create_task(owner._resume_claude_wait(session, "再開"))
        await connect_started.wait()
        resume_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await resume_task
        assert session.terminal
        assert session.turn_completed
        assert not session.awaiting_auto_resume
        assert session.status == "failed"
        assert session.error is not None
        assert "CancelledError" in session.error["message"]
        assert session.error["cause"]["apiErrorStatus"] == 429
        assert cli.disconnected and resumed.disconnected


@pytest.mark.parametrize("limit_type", ["five_hour", "seven_day"])
@pytest.mark.asyncio
async def test_sleeping_retry_resumes_when_usage_recovers(
    limit_type: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credit_file = tmp_path / "credits.env"
    credit_file.write_text("ANTHROPIC_API_KEY=credits-test\n", encoding="utf-8")
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates(
            (claude_connection.Connection("credits", str(credit_file)), claude_connection.Connection("subscription"))
        ),
    )
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(manager, "START_AVAILABILITY_TIMEOUT", 0.001)
    checks: list[bool] = []
    original = resume_waits.usage_recovery

    def observed(limit_type: str | None, since: float) -> quota_recovery.Verdict:
        verdict = original(limit_type, since)
        checks.append(verdict.recovered)
        return verdict

    monkeypatch.setattr(resume_waits, "usage_recovery", observed)
    initial, sleeping, resumed = _RetryCLI("sleep"), _RetryCLI("sleep"), _RetryCLI("sleep")
    clients = iter((initial, sleeping, resumed))
    async with (
        manager.AgentsServerManager() as owner,
        claude.ClaudeServerManager(owner.sessions, owner._condition, client_factory=lambda _options: next(clients)) as backend,
    ):
        install_backend(owner, "claude", backend)
        started = await owner.start("claude:opus/medium", "作業を継続する", str(tmp_path))
        manager_conversation.activate(owner)
        session = owner.sessions[started["session_id"]]
        initial.messages.put_nowait(ResultMessage("Credit balance is too low", is_error=True, api_error_status=400))
        while not sleeping.queries:
            await asyncio.sleep(0.01)
        assert session.claude_connection == "subscription"
        sleeping.messages.put_nowait(_limit(limit_type))
        sleeping.messages.put_nowait(_retry())
        while not checks:
            await asyncio.sleep(0.01)
        assert session.usage_limit_resume_at is not None
        assert (await manager_conversation.show(owner, session.session_id))["api_error"]["limit_type"] == limit_type
        sleeping.messages.put_nowait(_retry())
        while len(checks) < 2:
            await asyncio.sleep(0.01)
        assert checks == [False, False] and not resumed.queries and not sleeping.disconnected
        usage_refresh.record_claude_event(
            {"status": "allowed", "rateLimitType": limit_type, "utilization": 0.03, "resetsAt": 2000000000}
        )
        sleeping.messages.put_nowait(_retry())
        while not resumed.queries:
            await asyncio.sleep(0.01)
        assert checks[-1] and sleeping.disconnected
        assert "解除を待った" in resumed.queries[0]
