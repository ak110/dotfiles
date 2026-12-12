import asyncio
import contextlib
import json
import os
import pathlib
import time
import types
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any

import pytest
from claude_agent_sdk import ToolResultBlock, UserMessage

from agent_toolkit._agents_server import (
    child_environment,
    claude,
    claude_messages,
    claude_options,
    claude_settings,
    resume_waits,
)
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.state import ResumePrompt
from agent_toolkit._atk import config, config_env, config_resolution, usage_refresh
from agent_toolkit._common import session_registry
from agent_toolkit._testing.agents_server_support import (
    AssistantMessage,
    FakeClaudeClient,
    QueueClaudeClient,
    ResultMessage,
    SystemMessage,
    _rejected_stream,
    configure_claude_payg,
    install_backend,
)


@pytest.fixture(autouse=True)
def _subscription_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """SDKダブルが持つサブスクリプション認証を起動環境にも明示する。"""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-subscription")


@pytest.mark.asyncio
async def test_subscription_launch_drops_parent_api_auth(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """親の環境変数と親settingsにあるAPI認証を遮断し、OAuth接続を保持する。"""
    configure_claude_payg(monkeypatch, "ANTHROPIC_API_KEY=configured-key\n")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "parent-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "parent-token")
    monkeypatch.setattr(
        claude_options,
        "_parent_settings",
        lambda: json.dumps(
            {
                "env": {"ANTHROPIC_API_KEY": "settings-key", "ANTHROPIC_AUTH_TOKEN": "settings-token", "CUSTOM": "kept"},
                "apiKeyHelper": "parent-helper",
            }
        ),
    )
    seen: list[Any] = []

    def factory(options: Any) -> FakeClaudeClient:
        seen.append(options)
        return FakeClaudeClient(
            [[SystemMessage("isolated-auth"), AssistantMessage("応答"), ResultMessage("状態: completed\n結果: 完了")]]
        )

    async with claude.ClaudeServerManager(client_factory=factory) as backend:
        await backend.start("作業", str(tmp_path))
        options = seen[0]
        assert not options.env.get("ANTHROPIC_API_KEY") and not options.env.get("ANTHROPIC_AUTH_TOKEN")
        settings = json.loads(pathlib.Path(options.settings).read_text(encoding="utf-8"))
        assert "ANTHROPIC_API_KEY" not in settings["env"] and "ANTHROPIC_AUTH_TOKEN" not in settings["env"]
        assert settings["env"]["CUSTOM"] == "kept"
        assert not settings["apiKeyHelper"]


@pytest.mark.asyncio
async def test_explicit_subscription_orchestrator_without_api_file_isolates_sdk_auth(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_claude_payg(monkeypatch, "ANTHROPIC_API_KEY=unused-api\n", budget="0")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "parent-api")
    monkeypatch.setattr(child_environment, "_INHERITED", {})
    child_environment.prepare(os.environ)
    monkeypatch.setattr(
        claude_options,
        "_parent_settings",
        lambda: json.dumps({"apiKeyHelper": "parent-helper", "env": {"ANTHROPIC_AUTH_TOKEN": "parent-token"}}),
    )
    seen: list[Any] = []
    environments: list[dict[str, str]] = []

    def factory(options: Any) -> FakeClaudeClient:
        seen.append(options)
        environments.append({**os.environ, **options.env})
        return FakeClaudeClient(
            [
                [
                    SystemMessage("subscription-orchestrator"),
                    AssistantMessage("応答"),
                    ResultMessage("状態: completed\n結果: 完了"),
                ]
            ]
        )

    async with claude.ClaudeServerManager(client_factory=factory) as backend:
        session = await backend.start("作業", str(tmp_path), model_type="cli")
        assert session.claude_connection == "subscription"
        assert environments[0].get("CLAUDE_CODE_OAUTH_TOKEN") == "test-subscription"
        assert not environments[0].get("ANTHROPIC_API_KEY")
        selected_settings = json.loads(pathlib.Path(seen[0].settings).read_text(encoding="utf-8"))
        assert not selected_settings["env"].get("ANTHROPIC_AUTH_TOKEN")
        assert not selected_settings["apiKeyHelper"]


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", ["inherit", "payg"])
async def test_explicit_subscription_orchestrator_reselects_same_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, initial: str
) -> None:
    monkeypatch.setattr(child_environment, "_INHERITED", {})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "parent-api")
    if initial == "payg":
        configure_claude_payg(monkeypatch, "ANTHROPIC_API_KEY=selected-api\n")
        monkeypatch.setattr(config_resolution, "_orchestrator_weekly_high_utilization", lambda _engine: True)
    child_environment.prepare(os.environ)
    seen: list[Any] = []
    environments: list[dict[str, str]] = []

    def factory(options: Any) -> FakeClaudeClient:
        seen.append(options)
        environments.append({**os.environ, **options.env})
        return FakeClaudeClient(
            [[SystemMessage("fixed-conversation"), AssistantMessage("応答"), ResultMessage("状態: completed\n結果: 完了")]]
        )

    async with claude.ClaudeServerManager(client_factory=factory) as backend:
        session = await backend.start("当初の要求", str(tmp_path), model_type="cli")
        await _until(lambda: session.terminal)
        assert session.claude_connection == initial
        assert environments[0].get("ANTHROPIC_API_KEY") == ("selected-api" if initial == "payg" else "parent-api")
        configure_claude_payg(monkeypatch, "ANTHROPIC_API_KEY=selected-api\n", budget="0")
        await backend.send_message(session, "次の作業")
        await _until(lambda: session.terminal)
        assert len(seen) == 2
        assert seen[-1].resume == "fixed-conversation"
        assert session.claude_connection == "subscription"
        assert not environments[-1].get("ANTHROPIC_API_KEY")
        assert environments[-1].get("CLAUDE_CODE_OAUTH_TOKEN") == "test-subscription"
    async with claude.ClaudeServerManager(client_factory=factory) as backend:
        with contextlib.closing(ResumePrompt("保存後の作業")) as prompt:
            restored = await backend.resume(
                session.session_id, prompt, str(tmp_path), model_type="cli", existing_session=session
            )
        assert restored.session_id == session.session_id
        assert restored.claude_connection == "subscription"
        assert seen[-1].resume == "fixed-conversation"
        assert not environments[-1].get("ANTHROPIC_API_KEY")
        assert environments[-1].get("CLAUDE_CODE_OAUTH_TOKEN") == "test-subscription"


@pytest.mark.asyncio
async def test_unconfigured_start_and_cold_resume_preserve_parent_auth(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """公開startと保存済み会話の再開で、APIキー・Bedrock・親settingsの認証を引き継ぐ。"""
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "parent-key")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setattr(
        claude_options,
        "_parent_settings",
        lambda: json.dumps(
            {
                "apiKeyHelper": "parent-helper",
                "env": {"ANTHROPIC_AUTH_TOKEN": "settings-token"},
            }
        ),
    )
    seen: list[Any] = []

    def factory(options: Any) -> FakeClaudeClient:
        seen.append(options)
        effective = {**os.environ, **options.env}
        assert effective["ANTHROPIC_API_KEY"] == "parent-key"
        assert effective["CLAUDE_CODE_USE_BEDROCK"] == "1"
        settings = json.loads(pathlib.Path(options.settings).read_text(encoding="utf-8"))
        assert settings["apiKeyHelper"] == "parent-helper"
        assert settings["env"]["ANTHROPIC_AUTH_TOKEN"] == "settings-token"
        return FakeClaudeClient(
            [[SystemMessage("inherited-auth"), AssistantMessage("応答"), ResultMessage("状態: completed\n結果: 完了")]]
        )

    async with server_manager.AgentsServerManager() as manager:
        install_backend(
            manager, "claude", claude.ClaudeServerManager(manager.sessions, client_factory=factory, publish_registry=True)
        )
        started = await manager.start("claude:sonnet/high", "作業", str(tmp_path))
        assert started["session_id"] == "inherited-auth"
        await manager.stop("inherited-auth")
        info = session_registry.resolve("inherited-auth").resume_info
        assert info is not None and info.claude_connection == "inherit"
    async with server_manager.AgentsServerManager() as manager:
        install_backend(
            manager, "claude", claude.ClaudeServerManager(manager.sessions, client_factory=factory, publish_registry=True)
        )
        await manager.send_message("inherited-auth", "継続")
        assert len(seen) == 2 and seen[-1].resume == "inherited-auth"


@pytest.mark.asyncio
@pytest.mark.parametrize("launch_kind", ["delegate", "explore", "shell", "write"])
async def test_usage_limit_api_migration_and_cold_resume(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    launch_kind: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    configure_claude_payg(monkeypatch, "# 接続\nexport ANTHROPIC_AUTH_TOKEN='dummy-secret'\nCUSTOM_API_NAME=\"one=two\"\n")
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.01)
    # 利用上限の通知は常に観測へ記録され、週次枠の保護が新規起動を止める。移行の確認には使わない。 pyfltr: allow-comment
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_WORKER_QUOTA_GUARD", "false")
    options_seen: list[Any] = []
    settings_seen: list[str] = []
    clients: list[FakeClaudeClient] = []

    def factory(options: Any) -> FakeClaudeClient:
        options_seen.append(options)
        if len(options_seen) == 1:
            streams = [_rejected_stream("seven_day", None, before_init=True, session_id="api-session")]
        else:
            streams = [
                [
                    SystemMessage(options.resume or "fresh-session"),
                    AssistantMessage("応答"),
                    ResultMessage("状態: completed\n完了"),
                ]
            ]
        streams.append([AssistantMessage("追送の応答"), ResultMessage("状態: completed\n追送完了")])
        client = FakeClaudeClient(streams)
        clients.append(client)
        if options.resume:
            assert isinstance(options.settings, claude_settings.SettingsFile)
            path = pathlib.Path(options.settings)
            assert path.stat().st_mode & 0o777 == 0o600
            settings_seen.append(path.read_text(encoding="utf-8"))
        return client

    @contextlib.asynccontextmanager
    async def open_manager() -> AsyncGenerator[server_manager.AgentsServerManager]:
        async with (
            server_manager.AgentsServerManager() as manager,
            claude.ClaudeServerManager(
                manager.sessions,
                client_factory=factory,
                publish_registry=True,
            ) as backend,
        ):
            install_backend(manager, "claude", backend)
            yield manager

    async def terminal(manager: server_manager.AgentsServerManager, identifier: str) -> dict[str, Any]:
        for _ in range(200):
            result = await asyncio.wait_for(manager.wait(), timeout=3)
            if result["status"] in {"completed", "failed", "interrupted"}:
                assert result["session_id"] == identifier
                return result
            await asyncio.sleep(0)
        pytest.fail("会話が終了しない")

    async with open_manager() as manager:
        model_type = "claude:sonnet/high"
        if launch_kind == "delegate":
            model_type = "execute"
            monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "claude:sonnet/high,codex:gpt-6-sol/medium")
            monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_PROVIDER", "payg")
            monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "0")
            monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_AUTO_RESET", "true")
            usage_refresh.record_codex(
                {
                    "rateLimits": {
                        "limitId": "codex",
                        "planType": "promax",
                        "secondary": {"usedPercent": 100.0, "windowDurationMins": 10080, "resetsAt": int(time.time()) + 86400},
                    },
                    "rateLimitResetCredits": {"availableCount": 0, "credits": []},
                },
                account="limit-test",
                contract="promax",
                observed_at=time.time(),
            )
        started = await manager.start(model_type, "作業する", str(tmp_path), launch_kind=launch_kind)
        result = await terminal(manager, "api-session")
        assert started["session_id"] == "api-session"
        assert result["status"] == "completed"
        assert len(options_seen) == 2
        assert options_seen[0].resume is None
        assert not options_seen[0].env.get("ANTHROPIC_AUTH_TOKEN")
        assert options_seen[1].resume == "api-session"
        assert options_seen[1].model == "sonnet" and options_seen[1].effort == "high"
        assert options_seen[1].env["ANTHROPIC_AUTH_TOKEN"] == "dummy-secret"
        assert "dummy-secret" not in str(options_seen[1].settings)
        assert json.loads(settings_seen[0])["env"]["CUSTOM_API_NAME"] == "one=two"
        assert clients[0].disconnected
        assert "API" not in clients[1].queries[0]
        session = manager.sessions["api-session"]
        assert session.api_error is None
        assert session.claude_api_env_file == config_env.reference("claude_payg_env")
        shown = json.dumps((await manager.show_session("api-session", verbose=True)), ensure_ascii=False)
        assert "dummy-secret" not in shown and "claude_api_env_file" not in shown
        public = json.dumps([result, (await manager.list_sessions(include_terminated=True))], ensure_ascii=False)
        assert "dummy-secret" not in public and "claude_api_env_file" not in public
        await manager.send_message("api-session", "追送")
        assert session.claude_connection == "payg"
        assert (await terminal(manager, "api-session"))["status"] == "completed"
        await manager.stop("api-session")
        assert not pathlib.Path(options_seen[1].settings).exists()
        info = session_registry.resolve("api-session").resume_info
        assert info is not None and info.claude_api_env_file == config_env.reference("claude_payg_env")
        switches = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("claude_api_switch session_id=api-session ")
        ]
        assert len(switches) == 1
        assert "previous=subscription selected=payg reason=usage_limit limit_type=seven_day" in switches[0]
        assert "dummy-secret" not in caplog.text

    config.save_mutable_settings({"claude_payg_env": "ANTHROPIC_AUTH_TOKEN=rotated-secret"})
    async with open_manager() as manager:
        await manager.send_message("api-session", "残作業を続ける")
        assert (await terminal(manager, "api-session"))["status"] == "completed"
        assert options_seen[-1].env["ANTHROPIC_AUTH_TOKEN"] == "rotated-secret"
        manager.sessions["api-session"].retention_deadline = asyncio.get_running_loop().time() - 1
        config.save_mutable_settings({"claude_payg_env": "ANTHROPIC_AUTH_TOKEN=expiry-secret"})
        await manager.send_message("api-session", "期限後の継続")
        assert (await terminal(manager, "api-session"))["status"] == "completed"
        assert options_seen[-1].env["ANTHROPIC_AUTH_TOKEN"] == "expiry-secret"
        fresh = await manager.start("claude:sonnet/high", "新規", str(tmp_path), launch_kind=launch_kind)
        await terminal(manager, fresh["session_id"])
        assert not options_seen[-1].env.get("ANTHROPIC_AUTH_TOKEN")
        for path in session_registry.registry_directory().glob("*.json"):
            content = path.read_text(encoding="utf-8")
            assert "dummy-secret" not in content and "rotated-secret" not in content
    for options in options_seen:
        if isinstance(options.settings, claude_settings.SettingsFile):
            assert not pathlib.Path(options.settings).exists()
    assert "rotated-secret" not in caplog.text and "expiry-secret" not in caplog.text


@pytest.mark.asyncio
async def test_api_settings_cleanup_on_connect_failure(tmp_path: pathlib.Path) -> None:
    """API接続開始に失敗しても所有する合成ファイルを回収する。"""
    env_file = tmp_path / "api.env"
    env_file.write_text("TOKEN=dummy-secret\n", encoding="utf-8")
    settings: list[pathlib.Path] = []

    def fail(options: Any) -> Any:
        settings.append(pathlib.Path(options.settings))
        raise RuntimeError("接続失敗")

    async with claude.ClaudeServerManager(client_factory=fail) as backend:
        prompt = ResumePrompt("再開")
        try:
            with pytest.raises(RuntimeError, match="接続失敗"):
                await backend.resume("api-session", prompt, str(tmp_path), api_env_file=str(env_file))
            assert settings and all(not path.exists() for path in settings)
        finally:
            prompt.close()
            await backend.close()


@pytest.mark.asyncio
async def test_api_migration_holds_result_until_old_connection_closes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """常駐監視が旧接続の切断を待つ間も、公開waitへ中断前の失敗を渡さない。"""
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_USAGE_LIMIT_WAIT", "never")
    configure_claude_payg(monkeypatch, "ANTHROPIC_API_KEY=dummy\n")
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.01)
    disconnecting = asyncio.Event()
    release = asyncio.Event()

    class Client(FakeClaudeClient):
        async def disconnect(self) -> None:
            disconnecting.set()
            await release.wait()
            await super().disconnect()

    def factory(options: Any) -> FakeClaudeClient:
        if options.resume is None:
            return Client([_rejected_stream("five_hour", None, before_init=False, session_id="migration")])
        return FakeClaudeClient(
            [[SystemMessage("migration"), AssistantMessage("再開"), ResultMessage("状態: completed\n結果: 完了")]]
        )

    async with (
        server_manager.AgentsServerManager() as manager,
        claude.ClaudeServerManager(manager.sessions, client_factory=factory) as backend,
    ):
        install_backend(manager, "claude", backend)
        manager.activate()
        waiting: asyncio.Task[dict[str, Any]] | None = None
        try:
            await manager.start("claude:sonnet/high", "作業する", str(tmp_path))
            await asyncio.wait_for(disconnecting.wait(), timeout=3)
            shown = await manager.show_session("migration")
            assert shown["status"] == "running" and shown["result_held"]
            waiting = asyncio.create_task(manager.wait())
            await asyncio.sleep(0)
            assert not waiting.done()
            release.set()
            result = await asyncio.wait_for(waiting, timeout=3)
            assert result["status"] == "completed" and result["agent_message"] == "状態: completed\n結果: 完了"
        finally:
            release.set()
            if waiting is not None and not waiting.done():
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
            await manager.close()


def _pay_as_you_go_with_clock(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """`pay-as-you-go`の両認証環境と、解除予定時刻の判定が読む差し替え可能な時刻を用意する。"""
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_USAGE_LIMIT_WAIT", "never")
    configure_claude_payg(monkeypatch, "ANTHROPIC_AUTH_TOKEN=dummy-secret\n")
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.01)
    clock = {"now": 1_000_000.0}
    fake_time = types.SimpleNamespace(time=lambda: clock["now"])
    monkeypatch.setattr(resume_waits, "time", fake_time)
    monkeypatch.setattr(claude_messages, "time", fake_time)
    return clock


@pytest.mark.asyncio
async def test_api_switched_delegate_returns_to_subscription_after_reset(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _pay_as_you_go_with_clock(tmp_path, monkeypatch)
    options_seen: list[Any] = []

    def factory(options: Any) -> FakeClaudeClient:
        options_seen.append(options)
        if len(options_seen) == 1:
            streams = [_rejected_stream("five_hour", int(clock["now"]) + 100, before_init=True, session_id="return-session")]
        else:
            streams = [
                [
                    SystemMessage(options.resume or "fresh-session"),
                    AssistantMessage("応答"),
                    ResultMessage("状態: completed\n結果: 完了"),
                ],
                [AssistantMessage("追送の応答"), ResultMessage("状態: completed\n結果: 追送完了")],
            ]
        return FakeClaudeClient(streams)

    async def terminal(manager: server_manager.AgentsServerManager) -> dict[str, Any]:
        for _ in range(200):
            result = await asyncio.wait_for(manager.wait(), timeout=3)
            if result["status"] in {"completed", "failed", "interrupted"}:
                return result
            await asyncio.sleep(0)
        pytest.fail("会話が終了しない")

    async with server_manager.AgentsServerManager() as manager:
        install_backend(
            manager, "claude", claude.ClaudeServerManager(manager.sessions, client_factory=factory, publish_registry=True)
        )
        await manager.start("claude:sonnet/high", "作業する", str(tmp_path))
        assert (await terminal(manager))["status"] == "completed"
        assert len(options_seen) == 2
        assert options_seen[1].env["ANTHROPIC_AUTH_TOKEN"] == "dummy-secret"
        session = manager.sessions["return-session"]
        assert session.claude_connection == "payg"

        clock["now"] += 50
        await manager.send_message("return-session", "解除前の追送")
        assert (await terminal(manager))["status"] == "completed"
        assert len(options_seen) == 2
        assert manager.sessions["return-session"].claude_connection == "payg"

        clock["now"] += 100
        await manager.send_message("return-session", "解除後の追送")
        assert (await terminal(manager))["status"] == "completed"
        assert len(options_seen) == 3
        assert options_seen[2].resume == "return-session"
        assert not options_seen[2].env.get("ANTHROPIC_AUTH_TOKEN")
        assert manager.sessions["return-session"].claude_connection == "subscription"


async def _until(condition: Any, timeout: float = 5.0) -> None:
    """条件の成立を短い間隔で確かめ、上限までに成立しなければ失敗させる。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() >= deadline:
            pytest.fail("条件が成立しない")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["after-reset", "before-reset", "still-limited"])
async def test_api_switched_delegate_auto_resume_returns_to_subscription_after_reset(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    after_reset = mode != "before-reset"
    clock = _pay_as_you_go_with_clock(tmp_path, monkeypatch)
    options_seen: list[Any] = []
    api_client = QueueClaudeClient(
        [
            [SystemMessage("auto-session"), AssistantMessage("APIで作業を続ける")],
            [AssistantMessage("子の結果を確認した"), ResultMessage("状態: completed\n結果: APIの最終結果")],
        ]
    )

    def factory(options: Any) -> FakeClaudeClient:
        options_seen.append(options)
        if len(options_seen) == 1:
            return FakeClaudeClient(
                [_rejected_stream("five_hour", int(clock["now"]) + 100, before_init=True, session_id="auto-session")]
            )
        if len(options_seen) == 2:
            return api_client
        if mode == "still-limited" and len(options_seen) == 3:
            return FakeClaudeClient(
                [_rejected_stream("five_hour", int(clock["now"]) + 100, before_init=False, session_id="auto-session")]
            )
        final = "状態: completed\n結果: " + ("再びAPIの最終結果" if mode == "still-limited" else "サブスクの最終結果")
        return FakeClaudeClient([[SystemMessage("auto-session"), AssistantMessage("子の結果を確認した"), ResultMessage(final)]])

    async with server_manager.AgentsServerManager() as manager:
        condition = manager._condition  # pylint: disable=protected-access  # noqa: SLF001
        async with claude.ClaudeServerManager(
            manager.sessions, condition, client_factory=factory, publish_registry=True
        ) as backend:
            install_backend(manager, "claude", backend)
            session_registry.publish("child", state=session_registry.PublicationState.PENDING_RUNNING, cwd=str(tmp_path))
            # 公開待機が呼ばれるかによらず、上限からのAPI移行と孫sessionの終了による自動再開を常駐監視で進める。
            manager.activate()
            try:
                await manager.start("claude:sonnet/high", "作業する", str(tmp_path))
                await _until(lambda: len(options_seen) == 2 and "auto-session" in manager.sessions and bool(api_client.queries))
                session = manager.sessions["auto-session"]
                assert session.claude_connection == "payg"
                tool_use = AssistantMessage("")
                tool_use.content = [
                    SimpleNamespace(
                        id="reply-child",
                        name="mcp__agents_server__send_message",
                        input={"session_id": "child", "prompt": "続ける"},
                    )
                ]
                api_client.messages.put_nowait(tool_use)
                api_client.messages.put_nowait(
                    UserMessage(
                        content=[
                            ToolResultBlock(
                                tool_use_id="reply-child",
                                content=json.dumps({"session_id": "child", "delivery": "reply_started", "status": "running"}),
                            )
                        ]
                    )
                )
                api_client.messages.put_nowait(ResultMessage("待機中: child"))
                await _until(lambda: session.awaiting_auto_resume)
                if after_reset:
                    clock["now"] += 150
                session_registry.publish("child", state=session_registry.PublicationState.RESULT_COMPLETED, cwd=str(tmp_path))
                result = await asyncio.wait_for(manager.wait(), 3)
                while result["status"] == "running":
                    result = await asyncio.wait_for(manager.wait(), 3)
                assert result["status"] == "completed"
                if mode == "after-reset":
                    assert result["agent_message"] == "状態: completed\n結果: サブスクの最終結果"
                    assert len(options_seen) == 3
                    assert options_seen[2].resume == "auto-session"
                    assert not options_seen[2].env.get("ANTHROPIC_AUTH_TOKEN")
                    assert session.claude_connection == "subscription"
                elif mode == "still-limited":
                    assert result["agent_message"] == "状態: completed\n結果: 再びAPIの最終結果"
                    assert len(options_seen) == 4
                    assert options_seen[2].resume == "auto-session" and not options_seen[2].env.get("ANTHROPIC_AUTH_TOKEN")
                    assert options_seen[3].resume == "auto-session"
                    assert options_seen[3].env["ANTHROPIC_AUTH_TOKEN"] == "dummy-secret"
                    assert session.claude_connection == "payg"
                else:
                    assert result["agent_message"] == "状態: completed\n結果: APIの最終結果"
                    assert len(options_seen) == 2
                    assert session.claude_connection == "payg"
            finally:
                await manager.close()
