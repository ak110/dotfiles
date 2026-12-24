import asyncio
import contextlib
import json
import logging
import os
import pathlib
import sqlite3
import threading
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import claude_agent_sdk
import pytest

from agent_toolkit._agents_server import (
    api_credits,
    child_environment,
    claude,
    claude_options,
    mcp_tools,
    responses,
    resume_waits,
    state,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import claude_connection, config, config_env, config_settings
from agent_toolkit._common import connection_limit, file_lock, payg_spending, runtime_environment, usage_observation
from agent_toolkit._common.claude_usage_limit import UsageLimitState
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import (
    AssistantMessage,
    QueueClaudeClient,
    _observed_input_params,
    install_backend,
)


class _McpClient(QueueClaudeClient):
    def __init__(self, error: str, recovered: bool) -> None:
        # SDK 0.2.168のSystemMessageとMcpStatusResponseの公開フィールドを使う。
        self.servers = [{"name": "plugin:agent-toolkit:agents_server", "status": "failed", "error": error}]
        self.recovered = recovered
        self.reconnections: list[str] = []
        super().__init__(
            [
                [
                    claude_agent_sdk.SystemMessage("init", {"session_id": "claude-mcp", "mcp_servers": self.servers}),
                    AssistantMessage("作業開始"),
                ]
            ]
        )

    async def get_mcp_status(self) -> dict[str, Any]:
        return {"mcpServers": list(self.servers)}

    async def reconnect_mcp_server(self, server_name: str) -> None:
        self.reconnections.append(server_name)
        if self.recovered:
            self.servers = [{"name": server_name, "status": "connected"}]
        else:
            raise RuntimeError("CONNECT_TIMEOUT")


pytestmark = pytest.mark.usefixtures("subscription_only_backend")


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["専念型", "付随型"])
async def test_public_wi_owner_prefers_subscription_with_both_authentications(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, route: str, caplog: pytest.LogCaptureFixture
) -> None:
    """両認証があり委譲先をサブスクリプション優先にしたWI担当は公開startからbase・上位・subscriptionで起動する。"""
    secret = "test-api-value-not-for-logs"
    config.save_mutable_settings({"claude_payg_env": f"ANTHROPIC_API_KEY={secret}\nCUSTOM_CONNECTION={secret}\n"})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "claude:sonnet/low")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_ORCHESTRATE_MODEL", "codex:gpt-6-sol/medium")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-oauth-value-not-for-logs")
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret)
    monkeypatch.setattr(child_environment, "_INHERITED", {})
    child_environment.prepare(os.environ)
    options: list[Any] = []

    def factory(value: Any) -> QueueClaudeClient:
        options.append(value)
        return QueueClaudeClient(
            [[claude_agent_sdk.SystemMessage("init", {"session_id": "wi-owner"}), AssistantMessage("開始")]]
        )

    with caplog.at_level(logging.INFO):
        async with server_manager.AgentsServerManager() as manager:
            backend = claude.ClaudeServerManager(
                manager.sessions,
                manager._condition,
                client_factory=factory,
            )
            install_backend(manager, "claude", backend)
            manager_conversation.use(monkeypatch, manager)
            params = {**_observed_input_params("add-wi.subagent.md", tmp_path), "投入経路": route}
            result = await mcp_tools.start(str(tmp_path), subagent_md_path="add-wi", extra_params=params)
            session = manager.sessions[result["session_id"]]
            assert (session.engine, session.model, session.effort, session.model_type) == (
                "claude",
                "sonnet",
                "low",
                "chores",
            )
            assert session.claude_connection == "subscription"
    assert len(options) == 1
    assert "ANTHROPIC_API_KEY" not in options[0].env
    assert "CUSTOM_CONNECTION" not in options[0].env
    assert "claude_connection_attempt connection=subscription role=delegate resumed=false" in caplog.text
    assert "claude_connection_selected session_id=wi-owner connection=subscription" in caplog.text
    assert secret not in caplog.text
    assert "test-oauth-value-not-for-logs" not in caplog.text


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("reject_credits", [False, True])
async def test_explicit_credits_pins_the_agent_sdk_connection(tmp_path, monkeypatch, reject_credits):
    config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=synthetic-credits-key\n"})
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "synthetic-subscription")
    monkeypatch.setenv(connection_limit.ENV, "claude:credits")
    session = state.SessionState("scoped-credits", str(tmp_path), engine="claude", claude_connection="credits")
    start = AsyncMock(return_value=session, side_effect=RuntimeError("隔離した残高不足") if reject_credits else None)
    async with claude.ClaudeServerManager() as backend:
        monkeypatch.setattr(backend, "_start_owned_task", start)
        if reject_credits:
            with pytest.raises(RuntimeError, match="隔離した残高不足"):
                await backend.start("確認", str(tmp_path))
        else:
            assert await backend.start("確認", str(tmp_path)) is session
    start.assert_awaited_once()
    call = start.await_args
    assert call is not None
    assert call.kwargs["connection_kind"] == "credits"
    assert call.kwargs["api_env_file"]


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("failed", [False, True])
async def test_connection_initialization_logs_are_value_free(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture, resumed: bool, failed: bool
) -> None:
    """新規・再開の初期化成功と失敗を識別し、接続診断へ例外本文や認証値を転記しない。"""
    secret = "test-auth-value-not-for-logs"
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret)
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates((claude_connection.Connection("credits"),)),
    )
    session = state.SessionState("connection-test", str(tmp_path), engine="claude", claude_connection="credits")
    async with claude.ClaudeServerManager() as backend:
        start = AsyncMock(side_effect=RuntimeError(secret)) if failed else AsyncMock(return_value=session)
        monkeypatch.setattr(backend, "_start_owned_task", start)
        with caplog.at_level(logging.INFO), contextlib.closing(state.ResumePrompt("続行")) as prompt:
            operation = (
                backend.resume(session.session_id, prompt, str(tmp_path), existing_session=session)
                if resumed
                else backend.start("開始", str(tmp_path))
            )
            if failed:
                with pytest.raises(RuntimeError):
                    await operation
            else:
                assert await operation is session
    assert f"claude_connection_attempt connection=credits role=delegate resumed={str(resumed).lower()}" in caplog.text
    if failed:
        assert "claude_connection_failed connection=credits phase=initialization error_type=RuntimeError" in caplog.text
        assert "claude_connection_selected" not in caplog.text
    else:
        assert "claude_connection_selected session_id=connection-test connection=credits" in caplog.text
    assert secret not in caplog.text


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["authentication", "api_credits", "usage_limit"])
async def test_connection_turn_logs_record_reason_without_failure_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture, reason: str
) -> None:
    """初期化後の失敗理由とAPI切替を分類値で記録し、元エラーの認証値はログへ渡さない。"""
    secret = "test-turn-auth-value-not-for-logs"
    current = "credits" if reason == "api_credits" else "subscription"
    following = "subscription" if current == "credits" else "credits"
    session = state.SessionState(
        "turn-log", str(tmp_path), engine="claude", claude_connection=current, claude_api_env_file="api.env"
    )
    session.availability_checked = reason != "authentication"
    if reason == "usage_limit":
        session.usage_limit = UsageLimitState("rejected", "five_hour", None)
    error: dict[str, Any] = {"message": f"credit balance is too low {secret}" if reason == "api_credits" else secret}
    if reason == "authentication":
        error["apiErrorStatus"] = 401
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates(
            (claude_connection.Connection(current), claude_connection.Connection(following))
        ),
    )
    with caplog.at_level(logging.INFO):
        assert resume_waits.begin_usage_limit_wait(session, {"status": "failed", "error": error, "agent_message": ""})
    assert f"connection={current} phase=turn reason={reason}" in caplog.text
    assert f"previous={current} selected={following} reason={reason}" in caplog.text
    assert secret not in caplog.text

    assert bool(api_credits._observations) is (reason == "api_credits")


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("writable", [True, False])
async def test_credit_shortage_switch_does_not_wait_for_observation_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, writable: bool
) -> None:
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates(
            (claude_connection.Connection("credits"), claude_connection.Connection("subscription"))
        ),
    )
    session = state.SessionState(
        "credit-lock", str(tmp_path), engine="claude", claude_connection="credits", claude_api_env_file="api.env"
    )
    started, finished = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(usage_observation, "state_dir", lambda: tmp_path)
    record = usage_observation.record_credit_shortage

    def write(engine: str, stamp: float) -> None:
        loop.call_soon_threadsafe(started.set)
        try:
            if not writable:
                raise OSError("観測DBへ保存できない")
            record(engine, stamp)
        finally:
            loop.call_soon_threadsafe(finished.set)

    def hold_lock() -> None:
        with (tmp_path / "usage-observations.lock").open("a+b") as handle:
            file_lock.acquire_lock(handle)
            try:
                loop.call_soon_threadsafe(locked.set)
                release.wait()
            finally:
                file_lock.release_lock(handle)

    locked = asyncio.Event()
    monkeypatch.setattr(usage_observation, "record_credit_shortage", write)
    holder = asyncio.create_task(asyncio.to_thread(hold_lock))
    try:
        await locked.wait()
        result = {"status": "failed", "error": {"message": "credit balance is too low"}}
        assert resume_waits.begin_usage_limit_wait(session, result)
        assert session.claude_connection == "subscription"
        await started.wait()
        if writable:
            assert not finished.is_set()
        else:
            await finished.wait()
    finally:
        release.set()
        await holder
    await finished.wait()
    assert (usage_observation.read_credit_shortage("claude") is not None) is writable


_CREDIT_SHORTAGE: dict[str, Any] = {
    "status": "failed",
    "error": {"message": "credit balance is too low"},
    "agent_message": "",
}


def _credits_session(monkeypatch: pytest.MonkeyPatch, directory: pathlib.Path, payg_budget: str) -> state.SessionState:
    """全種類の接続を設定し、クレジットで動く会話を返す。  pyfltr: allow-comment"""
    config.save_mutable_settings(
        {"claude_credits_env": "ANTHROPIC_API_KEY=credits-test\n", "claude_payg_env": "ANTHROPIC_API_KEY=payg-test\n"}
    )
    monkeypatch.setenv(config_settings.config_env_name("claude_payg_weekly_budget_usd"), payg_budget)
    monkeypatch.setattr(claude_connection, "subscription_available", lambda *_args, **_kwargs: True)
    session = state.SessionState("blocked", str(directory), engine="claude", claude_connection="credits", model_type="execute")
    session.availability_checked = True
    return session


@pytest.fixture(name="_short_lock_wait")
def _short_lock_wait_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_observation, "READ_LOCK_WAIT_SECONDS", 0.05)


@contextlib.contextmanager
def _observation_db(*, blocked: bool) -> Generator[None]:
    usage_observation.record_credit_shortage("other", 1.0)
    path = usage_observation.state_dir() / "usage-observations.sqlite3"
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as holder:
        if blocked:
            holder.execute("PRAGMA locking_mode=EXCLUSIVE")
            holder.execute("BEGIN EXCLUSIVE")
            holder.execute("CREATE TABLE blocking(value)")
        yield


@pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend", "_short_lock_wait")
@pytest.mark.asyncio
@pytest.mark.parametrize("budget", ["100", "0"])
@pytest.mark.parametrize("start", ["credit_shortage", "subscription_reset", "credits", "payg"])
async def test_work_resumes_without_payg_while_observation_db_is_blocked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, budget: str, start: str
) -> None:
    """観測DBが塞がっていても、選んだ接続で会話の再開まで進み、従量課金の会話だけは始めない。  pyfltr: allow-comment"""
    session = _credits_session(monkeypatch, tmp_path, budget)
    with _observation_db(blocked=True):
        if start == "credit_shortage":
            assert resume_waits.begin_usage_limit_wait(session, dict(_CREDIT_SHORTAGE))
        elif start == "subscription_reset":
            session.claude_connection = "subscription"
            session.claude_subscription_retry_at = 1.0
        elif start == "payg":
            session.claude_connection = "payg"
        async with claude.ClaudeServerManager() as backend:
            started = AsyncMock(return_value=session)
            monkeypatch.setattr(backend, "_start_owned_task", started)
            with contextlib.closing(state.ResumePrompt("続行")) as prompt:
                resuming = backend.resume(
                    "blocked",
                    prompt,
                    str(tmp_path),
                    model_type="execute",
                    subscription_retry_at=session.claude_subscription_retry_at,
                    existing_session=session,
                )
                if start == "payg":
                    with pytest.raises(ValueError, match="database is locked"):
                        await resuming
                    started.assert_not_awaited()
                    return
                await resuming
    assert started.await_args is not None
    assert started.await_args.kwargs["connection_kind"] == ("credits" if start == "credits" else "subscription")


@pytest.mark.usefixtures("agents_server_isolation", "_short_lock_wait")
@pytest.mark.parametrize(("blocked", "expected"), [(False, ["subscription", "payg"]), (True, ["subscription"])])
def test_credit_shortage_moves_on_while_observation_db_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    blocked: bool,
    expected: list[str],
) -> None:
    """観測DBが塞がっていても、残高不足の会話はサブスクリプションで続け、従量課金は選ばない。  pyfltr: allow-comment

    2026-12-24、次の接続を選ぶ間に「database is locked」が起き、担当の仕事がfailedで終わった。
    """
    session = _credits_session(monkeypatch, tmp_path, "100")
    kinds = []
    with _observation_db(blocked=blocked):
        for _ in range(2):
            if resume_waits.begin_usage_limit_wait(session, dict(_CREDIT_SHORTAGE)):
                kinds.append(session.claude_connection)
                session.claude_connection_failures["subscription"] = "上限"
                session.claude_connection = "credits"
    assert kinds == expected
    assert ("従量課金を除いて" in caplog.text) is blocked


@pytest.mark.usefixtures("agents_server_isolation")
def test_delegate_started_on_subscription_moves_to_api_on_usage_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """残高不足の共有でサブスクリプションから始めた委譲先も、turn中の利用上限ではAPIへ切り替える。

    設定上の接続順（api, subscription）で現在より前にあるAPIを、このsessionで未失敗の後続として選ぶ。
    """
    session = state.SessionState("started-on-subscription", str(tmp_path), engine="claude", claude_connection="subscription")
    session.availability_checked = True
    session.usage_limit = UsageLimitState("rejected", "five_hour", None)
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates(
            (claude_connection.Connection("credits", "api.env", ("api.env",)), claude_connection.Connection("subscription"))
        ),
    )
    assert resume_waits.begin_usage_limit_wait(
        session, {"status": "failed", "error": {"message": "limit"}, "agent_message": ""}
    )
    assert session.claude_connection == "credits"
    assert session.claude_api_env_file == "api.env"
    assert session.claude_api_resume_pending


def _three_kinds(*_args: object, **_kwargs: object) -> claude_connection.Candidates:
    return claude_connection.Candidates(
        (
            claude_connection.Connection("credits", "credits.env", ("credits.env",)),
            claude_connection.Connection("subscription"),
            claude_connection.Connection("payg", "payg.env", ("payg.env",)),
        )
    )


@pytest.mark.usefixtures("agents_server_isolation")
def test_subscription_limit_after_credit_shortage_follows_effective_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(claude_connection, "candidates", _three_kinds)
    api_credits.record_shortage("claude")
    session = state.SessionState("effective-order", str(tmp_path), engine="claude", claude_connection="subscription")
    session.availability_checked = True
    session.usage_limit = UsageLimitState("rejected", "five_hour", None)
    assert resume_waits.begin_usage_limit_wait(
        session, {"status": "failed", "error": {"message": "limit"}, "agent_message": ""}
    )
    assert session.claude_connection == "payg"
    assert session.claude_api_env_file == "payg.env"


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize("status", [401, 403])
def test_payg_rejection_after_successful_turn_moves_to_next_connection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, status: int
) -> None:
    """一度成功した従量課金の会話がAPIの認証・権限で拒否されたら、同じ会話を使用順の次の接続へ移す。"""
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates(
            (claude_connection.Connection("payg", "payg.env", ("payg.env",)), claude_connection.Connection("subscription"))
        ),
    )
    session = state.SessionState(
        "payg-rejected", str(tmp_path), engine="claude", claude_connection="payg", claude_api_env_file="payg.env"
    )
    session.availability_checked = True
    error = {"message": "authentication_error", "apiErrorStatus": status}
    assert resume_waits.begin_usage_limit_wait(session, {"status": "failed", "error": error, "agent_message": ""})
    assert session.claude_connection == "subscription"
    assert session.claude_api_env_file is None
    assert session.claude_api_resume_pending
    assert "payg" in session.claude_connection_failures


@pytest.mark.usefixtures("agents_server_isolation")
def test_api_recovery_uses_preserved_oauth(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """SDK継承環境からOAuthを外した後も、回復候補の認証判定は保持値を使う。"""
    config.save_mutable_settings({"claude_payg_env": "ANTHROPIC_API_KEY=synthetic-api\nPAYG_ONLY=synthetic\n"})
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "synthetic-oauth")
    monkeypatch.setattr(child_environment, "_INHERITED", {})
    child_environment.prepare(os.environ)
    session = state.SessionState("recover-oauth", str(tmp_path), engine="claude", claude_connection="payg")
    assert resume_waits.begin_usage_limit_wait(
        session, {"status": "failed", "error": {"apiErrorStatus": 401}, "agent_message": ""}
    )
    assert session.claude_connection == "subscription"


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize(
    ("message", "shared"),
    [
        ("Credit balance is too low", True),
        ('{"type": "billing_error"}', True),
        ("API usage limit reached for this organization", False),
    ],
)
def test_only_api_credit_shortage_is_shared_across_new_delegates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, message: str, shared: bool
) -> None:
    """API接続の失敗のうち残高不足だけを共有し、APIの利用上限など他の理由の失敗は共有しない。"""
    session = state.SessionState(
        "credit-share", str(tmp_path), engine="claude", claude_connection="credits", claude_api_env_file="api.env"
    )
    session.availability_checked = True
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates(
            (claude_connection.Connection("credits"), claude_connection.Connection("subscription"))
        ),
    )
    resume_waits.begin_usage_limit_wait(session, {"status": "failed", "error": {"message": message}, "agent_message": ""})
    assert bool(api_credits._observations) is shared


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize(("model_type", "reordered"), [(None, True), ("cli", False)])
async def test_new_delegate_starts_from_subscription_while_credit_shortage_is_shared(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, model_type: str | None, reordered: bool
) -> None:
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates(
            (claude_connection.Connection("credits"), claude_connection.Connection("subscription"))
        ),
    )
    api_credits.record_shortage("claude")
    session = state.SessionState("ordered", str(tmp_path), engine="claude")
    async with claude.ClaudeServerManager() as backend:
        start = AsyncMock(return_value=session)
        monkeypatch.setattr(backend, "_start_owned_task", start)
        assert await backend.start("開始", str(tmp_path), model_type=model_type) is session
    assert start.await_args is not None
    assert start.await_args.kwargs["connection_kind"] == ("subscription" if reordered else "credits")


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "value", "expired"])
async def test_credit_shortage_of_another_conversation_moves_credits_back_for_new_delegate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, change: str
) -> None:
    config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=credits-a\n"})
    reference = config_env.reference("claude_credits_env")
    credits = claude_connection.Connection("credits", reference)
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates((credits, claude_connection.Connection("subscription"))),
    )
    now = 1000.0
    monkeypatch.setattr(api_credits, "time", SimpleNamespace(time=lambda: now))
    failed = state.SessionState(
        "conversation-a",
        str(tmp_path),
        engine="claude",
        claude_connection="credits",
        claude_api_env_file=reference,
    )
    failed.availability_checked = True
    failed.claude_credit_source = api_credits.credit_source(reference)
    assert failed.claude_credit_source is not None
    with runtime_environment.bind(runtime_environment.CallerContext(os.environ.copy(), tmp_path)):
        resume_waits.begin_usage_limit_wait(
            failed, {"status": "failed", "error": {"message": "Credit balance is too low"}, "agent_message": ""}
        )
    # 保存は切り替えを待たせず裏で行うため、次の担当の起動の前に終わらせる。  # pyfltr: allow-comment
    while usage_observation.read_credit_shortage(f"claude:{failed.claude_credit_source}") is None:
        await asyncio.sleep(0.01)
    if change == "value":
        config.save_mutable_settings({"claude_credits_env": "ANTHROPIC_API_KEY=credits-b\n"})
    elif change == "expired":
        now += api_credits.CREDIT_SHORTAGE_TTL_SECONDS
    session = state.SessionState("conversation-b", str(tmp_path), engine="claude")
    with runtime_environment.bind(runtime_environment.CallerContext(os.environ.copy(), tmp_path)):
        async with claude.ClaudeServerManager() as backend:
            start = AsyncMock(return_value=session)
            monkeypatch.setattr(backend, "_start_owned_task", start)
            assert await backend.start("開始", str(tmp_path)) is session
    assert start.await_args is not None
    assert start.await_args.kwargs["connection_kind"] == ("subscription" if change == "none" else "credits")


class _DelayedMcpClient(_McpClient):
    def __init__(self) -> None:
        super().__init__("CONNECT_TIMEOUT", True)
        self.release = asyncio.Event()
        self.finished = asyncio.Event()

    async def reconnect_mcp_server(self, server_name: str) -> None:
        await self.release.wait()
        await super().reconnect_mcp_server(server_name)

    async def get_mcp_status(self) -> dict[str, Any]:
        result = await super().get_mcp_status()
        self.finished.set()
        return result


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_slow_mcp_recovery_keeps_start_budget_and_updates_show(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    client = _DelayedMcpClient()
    monkeypatch.setattr(
        state,
        "HOST_BACKGROUND_THRESHOLD_SECONDS",
        state.SESSION_INITIALIZATION_TIMEOUT * state.SESSION_INITIALIZATION_ATTEMPTS
        + server_manager.START_AVAILABILITY_TIMEOUT,
    )
    monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "model", "high")])
    async with server_manager.AgentsServerManager() as manager:
        backend = claude.ClaudeServerManager(
            manager.sessions,
            manager._condition,
            client_factory=lambda _options: client,
        )
        install_backend(manager, "claude", backend)
        public = responses.public_start_response(await manager.start("plan", "調査", str(tmp_path)))
        assert "回復中" in public["warnings"][0]
        assert "CONNECT_TIMEOUT" in public["warnings"][0]
        client.release.set()
        await client.finished.wait()
        assert client.reconnections == ["plugin:agent-toolkit:agents_server"]


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["Skipping connection (recent failure cached; retry later)", "CONNECT_TIMEOUT"])
@pytest.mark.parametrize("recovered", [True, False])
async def test_mcp_reconnect_is_once_per_new_and_resumed_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, error: str, recovered: bool, caplog: pytest.LogCaptureFixture
) -> None:
    clients: list[_McpClient] = []

    def factory(_options: Any) -> _McpClient:
        client = _McpClient(error, recovered)
        clients.append(client)
        return client

    async with server_manager.AgentsServerManager() as manager:
        backend = claude.ClaudeServerManager(
            manager.sessions,
            manager._condition,
            client_factory=factory,
        )
        install_backend(manager, "claude", backend)
        monkeypatch.setattr(claude, "_build_options", lambda *_args, **_kwargs: SimpleNamespace())
        monkeypatch.setattr(
            config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "model", "high")]
        )
        public = responses.public_start_response(await manager.start("plan", "調査", str(tmp_path)))
        assert bool(public.get("warnings")) is not recovered
        if not recovered:
            assert "plugin:agent-toolkit:agents_server" in public["warnings"][0]
            assert error in public["warnings"][0]
            assert "claude_mcp_recovery_failed" in caplog.text
        prompt = state.ResumePrompt("再開")
        try:
            await backend.resume("claude-mcp", prompt, str(tmp_path), existing_session=backend.sessions["claude-mcp"])
        finally:
            prompt.close()
        assert len(clients) == 2
        assert all(client.reconnections == ["plugin:agent-toolkit:agents_server"] for client in clients)


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
@pytest.mark.parametrize("launch_kind", ["delegate", "explore", "write", "shell"])
@pytest.mark.parametrize("injection", ["environment-and-settings", "settings-only"])
async def test_subscription_sdk_and_settings_isolate_custom_api_keys_on_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, launch_kind: state.LaunchKind, injection: str
) -> None:
    config.save_mutable_settings(
        {
            "claude_credits_env": (
                "CUSTOM_CONNECTION=api-only\nAWS_PROFILE=api-profile\nANTHROPIC_DEFAULT_SONNET_MODEL=api-model\n"
            ),
            "claude_payg_env": "PAYG_ONLY=payg-endpoint\n",
        }
    )
    connection = claude_connection.Connection("subscription", isolation_env_files=claude_connection.isolation_env_files())
    monkeypatch.setattr(claude_connection, "candidates", lambda *_args, **_kwargs: claude_connection.Candidates((connection,)))
    keys = ("CUSTOM_CONNECTION", "AWS_PROFILE", "ANTHROPIC_DEFAULT_SONNET_MODEL", "PAYG_ONLY")
    for key in keys:
        if injection == "settings-only":
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, "parent-environment")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth")
    monkeypatch.setattr(
        claude_options,
        "_parent_settings",
        lambda: json.dumps({"env": {**dict.fromkeys(keys, "parent-settings"), "UNRELATED": "kept"}}),
    )
    monkeypatch.setattr(child_environment, "_INHERITED", {})
    child_environment.prepare(os.environ)
    options: list[tuple[Any, dict[str, Any]]] = []

    def factory(value: Any) -> QueueClaudeClient:
        options.append((value, json.loads(pathlib.Path(value.settings).read_text(encoding="utf-8"))))
        return QueueClaudeClient(
            [[claude_agent_sdk.SystemMessage("init", {"session_id": "claude-env"}), AssistantMessage("開始")]]
        )

    async with claude.ClaudeServerManager(client_factory=factory) as backend:
        session = await backend.start("調査", str(tmp_path), launch_kind=launch_kind)
        prompt = state.ResumePrompt("続行")
        try:
            await backend.resume(session.session_id, prompt, str(tmp_path), launch_kind=launch_kind, existing_session=session)
        finally:
            prompt.close()
        assert len(options) == 2
        for value, settings in options:
            for key in keys:
                assert key not in settings["env"]
                assert key not in value.env
                assert key not in {**os.environ, **value.env, **settings["env"]}
            assert settings["env"]["UNRELATED"] == "kept"
            assert value.env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth"


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.asyncio
async def test_payg_refusal_reason_reaches_log_and_caller(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    """20261216-013328-001の反映内容4: 週予算の拒否の内訳を、ログと呼出元へ返す失敗の理由に出す。  pyfltr: allow-comment"""
    reason = "claudeの実績・未計上の見込み・今回の見込みと反映遅れの余裕の合計が週予算を超える（確定額$1.00、仮計上$2.00）"
    monkeypatch.setattr(
        claude_connection,
        "candidates",
        lambda *_args, **_kwargs: claude_connection.Candidates((claude_connection.Connection("payg"),)),
    )
    async with claude.ClaudeServerManager() as backend:
        monkeypatch.setattr(backend, "_start_owned_task", AsyncMock(side_effect=payg_spending.Refused(reason)))
        with caplog.at_level(logging.INFO), pytest.raises(RuntimeError) as failure:
            await backend.start("開始", str(tmp_path))
    assert reason in str(failure.value)
    assert f"error_type=Refused reason={reason}" in caplog.text
