"""組織の設定を読み込めずにClaude Codeが起動できない時の再試行と、止まった時に示す原因。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
from typing import Any

import claude_agent_sdk
import pytest

from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server import session_errors, state
from agent_toolkit._atk import claude_connection
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support_claude import (
    AssistantMessage,
    FakeClaudeClient,
    ResultMessage,
    SystemMessage,
    claude_manager,
)

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.asyncio]

_BLOCKED = "Claude Code is still loading your organization's settings. Try again in a moment."
_SHORTAGE = "Credit balance is too low · Add funds: clau.de/add-funds"


class _Blocked(FakeClaudeClient):
    """組織の設定の読み込みを待ちきれずに終わるCLI。依頼を受け取る前か、受け取って読む前に失敗する。  pyfltr: allow-comment"""

    def __init__(self, stage: str = "connect") -> None:
        super().__init__([])
        self.stage = stage

    def _error(self) -> Exception:
        return claude_agent_sdk.ResultError(f"Claude Code returned an error result: {_BLOCKED}", data={}, exit_code=1)

    async def connect(self) -> None:
        if self.stage == "connect":
            raise self._error()
        await super().connect()

    def receive_messages(self) -> Any:
        async def stream() -> Any:
            raise self._error()
            yield  # pylint: disable=unreachable

        return stream()


@pytest.fixture(autouse=True)
def _connections(monkeypatch: pytest.MonkeyPatch) -> None:
    kinds: tuple[claude_connection.ConnectionKind, ...] = ("credits", "subscription")
    connections = tuple(claude_connection.Connection(kind) for kind in kinds)
    monkeypatch.setattr(claude_connection, "candidates", lambda *_a, **_kw: claude_connection.Candidates(connections))
    monkeypatch.setattr(claude_connection, "apply_current_settings", lambda connection, **_kw: connection)
    monkeypatch.setattr(state, "SESSION_INITIALIZATION_RETRY_INTERVAL", 0)


def _working(text: str) -> FakeClaudeClient:
    return FakeClaudeClient(
        [[SystemMessage("worker"), AssistantMessage(text), ResultMessage(f"状態: completed\n結果: {text}")]]
    )


def _factory(clients: list[FakeClaudeClient]) -> Any:
    remaining = list(clients)
    return lambda _options: remaining.pop(0)


async def _ended(manager: server_manager.AgentsServerManager) -> state.SessionState:
    session = manager.sessions["worker"]
    async with manager._condition:
        await manager._condition.wait_for(lambda: session.result_available or session.claude_api_resume_pending)
    return session


@pytest.mark.parametrize("stage", ["connect", "receive"])
async def test_new_agent_starts_after_one_failure(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    done = _working("終わった")
    async with claude_manager(monkeypatch, None, client_factory=_factory([_Blocked(stage), done])) as (manager, _backend):
        await manager.start("claude:haiku/low", "画面を直す", str(tmp_path))
        assert "終わった" in (await _ended(manager)).agent_message
    assert len(done.queries) == 1


async def test_new_agent_that_never_starts_is_reported_as_not_created(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with claude_manager(monkeypatch, None, client_factory=_factory([_Blocked(), _Blocked()])) as (manager, _backend):
        with pytest.raises(session_errors.OrganizationSettingsUnavailable, match="組織の設定") as raised:
            await manager.start("claude:haiku/low", "画面を直す", str(tmp_path))
        assert not manager.sessions
    assert session_errors.start_not_created_evidence(raised.value) is not None, "起動し直してよいか分からない"
    assert "回線" in raised.value.next_action


@pytest.mark.parametrize("failures", [1, 2])
async def test_switched_conversation_retries_and_names_the_last_cause(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failures: int
) -> None:
    short = FakeClaudeClient(
        [[SystemMessage("worker"), AssistantMessage("途中"), ResultMessage(_SHORTAGE, is_error=True, api_error_status=400)]]
    )
    done = _working("続けて終わった")
    clients = [short, *(_Blocked() for _ in range(failures)), done]
    async with claude_manager(monkeypatch, None, client_factory=_factory(clients)) as (manager, _backend):
        await manager.start("claude:haiku/low", "画面を直す", str(tmp_path))
        session = await _ended(manager)
        await manager._advance_pending_result(session)
        async with manager._condition:
            await manager._condition.wait_for(lambda: session.result_available)
        assert session.claude_connection == "subscription"
        if failures == 1:
            assert (session.status, len(done.queries)) == ("completed", 1) and "続けて終わった" in session.agent_message
            return
        assert session.status == "failed" and session.agent_message == ""
        assert isinstance(session.error, dict)
        assert "組織の設定" in session.error["message"] and _SHORTAGE not in session.error["message"]
        assert "回線" in session.error["next_action"] and _SHORTAGE in str(session.error["cause"])


@pytest.mark.parametrize("stage", ["connect", "receive"])
@pytest.mark.parametrize("failures", [1, 2])
async def test_followup_to_an_ended_agent_retries(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failures: int, stage: str
) -> None:
    done = _working("追送を終えた")
    clients = [_working("終わった"), *(_Blocked(stage) for _ in range(failures)), done]
    async with claude_manager(monkeypatch, None, client_factory=_factory(clients)) as (manager, _backend):
        await manager.start("claude:haiku/low", "画面を直す", str(tmp_path))
        await _ended(manager)
        await manager_conversation.release(manager, "worker")
        if failures == 1:
            await manager.send_message("worker", "もう1つ直す")
            assert "追送を終えた" in (await _ended(manager)).agent_message
            assert sum("もう1つ直す" in query for query in done.queries) == 1
            return
        with pytest.raises(session_errors.OrganizationSettingsUnavailable, match="組織の設定"):
            await manager.send_message("worker", "もう1つ直す")
