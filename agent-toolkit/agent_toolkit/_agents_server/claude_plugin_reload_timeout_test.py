import asyncio
import pathlib
from typing import Any

import claude_agent_sdk
import pytest

from agent_toolkit._agents_server import claude, claude_plugins, claude_stream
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
    reloader = _Reloader([claude_plugins.PluginReloadError("応答に必要なプラグインがない")])
    session = SessionState("reload-mismatch", ".", engine="claude")
    session.cli_turn_state = "idle"
    reloader.request_reload()

    await reloader.reload_if_idle(object(), session)

    assert reloader.calls == 1 and not reloader.pending


@pytest.mark.asyncio
async def test_messages_are_read_while_reload_waits(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    changed = asyncio.Event()
    drained = asyncio.Event()

    class Reloader(claude_plugins.ClaudePluginReloader):
        async def prepare(self) -> None:
            pass

        async def wait_for_change(self) -> None:
            await changed.wait()
            changed.clear()

        async def reload(self, client: Any) -> dict[str, Any]:
            client.messages.put_nowait(claude_agent_sdk.SystemMessage("session_state_changed", {"state": "running"}))
            for index in range(20):
                client.messages.put_nowait(AssistantMessage(f"再開turnの出力{index}"))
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
            await backend._condition.wait_for(lambda: session.result_available)
        changed.set()
        await drained.wait()
        assert session.cli_turn_state == "running"
