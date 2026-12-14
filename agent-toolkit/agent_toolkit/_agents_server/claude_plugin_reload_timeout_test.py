import asyncio
import pathlib
from typing import Any, cast

import claude_agent_sdk
import pytest

from agent_toolkit._agents_server import claude, claude_plugins, claude_stream, service_claude_io
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._testing.agents_server_support import AssistantMessage, QueueClaudeClient, ResultMessage

# pylint: disable=protected-access

pytestmark = pytest.mark.usefixtures("subscription_only_backend")


def _timeout() -> Exception:
    error = Exception("Control request timeout: reload_plugins")
    error.__cause__ = TimeoutError()
    return error


class _Reloader(claude_plugins.ClaudePluginReloader):
    def __init__(self, failures: list[BaseException | None]) -> None:
        super().__init__({}, asyncio.get_running_loop())
        self.failures = failures
        self.calls = 0

    async def reload(self, client: Any) -> dict[str, Any]:
        del client
        self.calls += 1
        failure = self.failures.pop(0) if self.failures else None
        if failure is not None:
            raise failure
        self.updated = True
        return {}


@pytest.mark.asyncio
async def test_timed_out_reload_is_retried_without_another_change() -> None:
    """時間切れでは保留を戻し、間隔の後に追加の変更なしで同じ版を読み込む。  pyfltr: allow-comment"""
    reloader = _Reloader([_timeout()])
    session = SessionState("reload-timeout", ".", engine="claude")
    session.cli_turn_state = "idle"
    reloader.request_reload()

    await reloader.reload_if_idle(object(), session)

    assert reloader.calls == 1 and reloader.pending and not reloader.updated
    assert not reloader.wants_reload(session)
    await reloader.reload_if_idle(object(), session)
    assert reloader.calls == 1

    reloader._retry_not_before = 0.0
    assert reloader.wants_reload(session)
    await reloader.reload_if_idle(object(), session)

    assert reloader.calls == 2 and reloader.updated and not reloader.pending
    assert reloader._timeout_failures == 0


@pytest.mark.asyncio
async def test_repeated_timeouts_stop_at_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """同じ会話で時間切れが続けば上限で保留を外し、次の変更の契機まで要求しない。  pyfltr: allow-comment"""
    monkeypatch.setattr(claude_plugins, "RELOAD_TIMEOUT_RETRY_INTERVAL", 0.0)
    reloader = _Reloader([_timeout() for _ in range(claude_plugins.RELOAD_TIMEOUT_RETRY_LIMIT)])
    session = SessionState("reload-timeout-limit", ".", engine="claude")
    session.cli_turn_state = "idle"
    reloader.request_reload()

    for _ in range(claude_plugins.RELOAD_TIMEOUT_RETRY_LIMIT + 1):
        await reloader.reload_if_idle(object(), session)

    assert reloader.calls == claude_plugins.RELOAD_TIMEOUT_RETRY_LIMIT
    assert not reloader.pending
    reloader.request_reload()
    await reloader.reload_if_idle(object(), session)
    assert reloader.calls == claude_plugins.RELOAD_TIMEOUT_RETRY_LIMIT + 1 and reloader.updated


@pytest.mark.asyncio
async def test_mismatched_reload_is_not_retried() -> None:
    """応答の不一致は再試行しても直らないため、従来どおり保留を戻さない。  pyfltr: allow-comment"""
    reloader = _Reloader([claude_plugins.PluginReloadError("応答に必要なプラグインがない")])
    session = SessionState("reload-mismatch", ".", engine="claude")
    session.cli_turn_state = "idle"
    reloader.request_reload()

    await reloader.reload_if_idle(object(), session)

    assert reloader.calls == 1 and not reloader.pending


@pytest.mark.asyncio
async def test_messages_are_read_while_reload_waits(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """再読み込みの応答を待つ間も会話のメッセージを読み続ける。  pyfltr: allow-comment

    CLIはバックグラウンドタスクの完了などで、こちらが`idle`と見ている間に出力の送信を始める。
    その出力を読まないと受信の上限が埋まり、同じ経路で届く制御応答が読まれず時間切れになる。
    """
    changed = asyncio.Event()
    drained = asyncio.Event()

    class Reloader(claude_plugins.ClaudePluginReloader):
        async def prepare(self) -> None:
            pass

        async def wait_for_change(self) -> None:
            await changed.wait()
            changed.clear()

        async def reload(self, client: Any) -> dict[str, Any]:
            # 要求と同時にCLIが再開turnの出力を送り、それが読まれた後で応答が届く状況を作る。  # pyfltr: allow-comment
            client.messages.put_nowait(claude_agent_sdk.SystemMessage("session_state_changed", {"state": "running"}))
            for index in range(20):
                client.messages.put_nowait(AssistantMessage(f"再開turnの出力{index}"))
            async with asyncio.timeout(2):
                while not client.messages.empty():
                    await asyncio.sleep(0.01)
            drained.set()
            self.updated = True
            return {}

        async def close(self, *, retain_input: bool = False) -> None:
            del retain_input

    client = QueueClaudeClient(
        [
            [
                claude_agent_sdk.SystemMessage("init", {"session_id": "reload-reads"}),
                ResultMessage("状態: completed\n結果: 初回完了"),
                claude_agent_sdk.SystemMessage("session_state_changed", {"state": "idle"}),
            ],
        ]
    )
    monkeypatch.setattr(claude_stream, "ClaudePluginReloader", Reloader)
    async with claude.ClaudeServerManager(client_factory=lambda _options: client) as backend:
        session = await backend.start("初回", str(tmp_path))
        async with backend._condition:
            await asyncio.wait_for(backend._condition.wait_for(lambda: session.result_available), timeout=5)
        changed.set()
        await asyncio.wait_for(drained.wait(), timeout=5)
        assert session.cli_turn_state == "running"


@pytest.mark.asyncio
async def test_resource_client_waits_before_asking_again_after_timeout() -> None:
    """元資源が時間切れで保留を戻した後は、間隔の内に尋ね直さず、変更の通知で再び尋ねる。  pyfltr: allow-comment"""
    calls: list[str] = []
    states = [{"path": None, "pending": True, "updated": False, "cleanup_error": None}]

    class Resource:
        async def operation(self, *_args: Any, arguments: dict[str, Any], **_kwargs: Any) -> Any:
            calls.append(arguments["name"])
            return states.pop(0)

    client = service_claude_io.SdkResource(cast(Any, Resource()))
    client._plugin_state = {"path": None, "pending": True, "updated": False, "cleanup_error": None}
    session = SessionState("resource-timeout", ".", engine="claude")
    session.cli_turn_state = "idle"

    assert client.wants_reload(session)
    await client.reload_if_idle(None, session)
    assert calls == ["plugin_reload"]
    assert not client.wants_reload(session)

    assert client.observe_plugin_change(claude_agent_sdk.SystemMessage(service_claude_io._PLUGIN_CHANGED, {}))
    assert client.wants_reload(session)
