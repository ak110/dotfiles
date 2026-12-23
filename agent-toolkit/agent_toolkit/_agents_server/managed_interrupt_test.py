"""介入した対話の会話から、process-loopの配下の会話の実行中のturnだけを中断できることを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
from collections.abc import AsyncGenerator
from typing import Any

import pytest
import pytest_asyncio

from agent_toolkit import atk
from agent_toolkit._agents_server import (
    managed_interrupt,
    manager,
    mcp_tools,
    service,
    service_transport,
    session_state,
    state,
    tool_commands,
)
from agent_toolkit._agents_server.service_context import Conversation
from agent_toolkit._atk.loop import orchestrator_identity, state_file
from agent_toolkit._common import (
    agents_db,
    runtime_environment,
    service_distribution,
    session_layout,
    session_registry,
    state_paths,
)
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import service_ready
from agent_toolkit._testing.agents_server_support import FakeBackend, _install_backend

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.timeout(30)]

_SUPERVISOR, _ORCHESTRATOR, _WORKER, _OTHER = "supervisor", "orchestrator", "worker", "other-child"
_CALLER = "8a2f6c1e-9d5b-4b2e-8f5e-1f0c7a9b3d10"
_IDENTITIES = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_ENTRYPOINT")
_MARKS = (
    "AGENT_TOOLKIT_DELEGATED_SESSION",
    "AGENT_TOOLKIT_OWNER_SESSION",
    "AGENT_TOOLKIT_RUN_SKILL_ID",
    service_distribution.SCOPE_ENV,
    service_distribution.UPDATE_ENV,
)


@pytest.fixture(name="environment")
def _environment(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOME", "USERPROFILE", "XDG_STATE_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    for name in (*_IDENTITIES, *_MARKS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _CALLER)
    directory = orchestrator_identity.supervisor_directory()
    directory.mkdir(parents=True)
    (directory / state_file.NAME).write_text(json.dumps({"supervisor_id": _SUPERVISOR}), encoding="utf-8")


def _publish(session_id: str, launcher: str) -> None:
    session_registry.publish(
        session_id,
        state=session_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd="/work",
        turn_seq=1,
        launcher_session_id=launcher,
        owner_root_session_id=launcher,
    )


@pytest_asyncio.fixture(name="served")
async def _served(environment: None, tmp_path: pathlib.Path) -> AsyncGenerator[tuple[dict[str, Conversation], list[str]]]:
    """通常の管理領域のサービスが、スーパーバイザーとオーケストレーターの会話を所有する状態を作る。  pyfltr: allow-comment"""
    del environment
    base = runtime_environment.CallerContext(dict(os.environ), tmp_path)
    directory = service_distribution.normal_namespace(base)
    stop = asyncio.Event()
    serving = asyncio.create_task(service.run(directory, "g1", stop=stop))
    await service_ready.wait(directory, "g1", service_ready.task_ended(serving))
    managers = mcp_tools._SERVICE_MANAGERS
    assert managers is not None
    interrupted: list[str] = []
    for parent, child in ((_SUPERVISOR, _ORCHESTRATOR), (_ORCHESTRATOR, _WORKER), ("another-parent", _OTHER)):
        owner = manager.AgentsServerManager(None)
        backend = FakeBackend(owner.sessions, "claude", "reply_started")

        async def interrupt(session: session_state.SessionState) -> None:
            interrupted.append(session.session_id)
            session.status = "interrupted"
            session.agent_message = "中断までの経過"
            session.record_turn_completed()
            session.touch()

        backend.interrupt = interrupt  # type: ignore[method-assign]
        _install_backend(owner, "claude", backend)
        session = state.SessionState(child, "/work", engine="claude", status="running", turn_seq=1)
        owner.sessions[child] = session
        caller = runtime_environment.CallerContext({**os.environ, "CLAUDE_CODE_SESSION_ID": parent}, pathlib.Path("/work"))
        managers.conversations[parent] = Conversation(owner, caller)
        _publish(child, parent)
    try:
        yield managers.conversations, interrupted
    finally:
        for conversation in managers.conversations.values():
            conversation.manager.sessions.clear()
        stop.set()
        await serving


def _as_antigravity(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, listed: str) -> None:
    """呼出元をAntigravityの会話にし、入力の履歴に会話`listed`だけを載せる。  pyfltr: allow-comment"""
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", _CALLER)
    history = tmp_path / "home" / ".gemini" / "antigravity-cli" / "history.jsonl"
    history.parent.mkdir(parents=True)
    rows = [{"display": "/clear", "type": "slash_command"}, {"display": _CALLER}, {"display": "x", "conversationId": listed}]
    history.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


_ASKED_AT = 1796521202.0


def _as_first_antigravity_turn(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, **changes: Any) -> None:
    """会話の最初の入力のturn。履歴の行に会話IDがまだ無い実記録の形にする。  pyfltr: allow-comment"""
    text = "/atk-mode intervene 止まったオーケストレーターを\n中断して"
    case = {"display": text, "typed_at": _ASKED_AT + 0.95, "type": "USER_INPUT", "source": "USER_EXPLICIT", **changes}
    _as_antigravity(tmp_path, monkeypatch, "another")
    root = tmp_path / "home" / ".gemini" / "antigravity-cli"
    with (root / "history.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"display": case["display"], "timestamp": int(case["typed_at"] * 1000)}) + "\n")
    logs = root / "brain" / _CALLER / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    first = {
        "type": case["type"],
        "source": case["source"],
        "created_at": "2026-12-06T01:40:02Z",
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n</ADDITIONAL_METADATA>",
    }
    (logs / "transcript.jsonl").write_text(json.dumps(first) + "\n" + json.dumps({"type": "OTHER"}) + "\n", encoding="utf-8")


def _kill(session_id: str, **extra: Any) -> int | str | None:
    with pytest.raises(SystemExit) as ended:
        atk.main(["agents", "kill", "--arguments", json.dumps({"session_id": session_id, "timeout": 5, **extra})])
    return ended.value.code


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [_ORCHESTRATOR, _WORKER])
@pytest.mark.parametrize("scope", ["normal", "isolated"])
@pytest.mark.parametrize("host", ["claude", "antigravity", "antigravity-first-turn"])
async def test_an_interactive_conversation_interrupts_a_managed_turn(
    served: tuple[dict[str, Conversation], list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
    target: str,
    scope: str,
    host: str,
) -> None:
    """観測した2つの拒否（別の管理領域・別の会話の書込主体）が、環境変数の差し替えなしで起きない。  pyfltr: allow-comment"""
    conversations, interrupted = served
    if host == "antigravity":
        _as_antigravity(tmp_path, monkeypatch, _CALLER)
    elif host == "antigravity-first-turn":
        _as_first_antigravity_turn(tmp_path, monkeypatch)
    monkeypatch.setattr(service_distribution, "isolated_scope", lambda *_: "distribution:x" if scope == "isolated" else None)
    caller = tool_commands._caller(dict(os.environ))
    assert ("isolated" in service_transport.namespace(caller).name) == (scope == "isolated")
    before = {parent: item.caller for parent, item in conversations.items()}

    assert await asyncio.to_thread(_kill, target) == 0

    assert json.loads(capsys.readouterr().out) == {"status": "interrupted", "kill_requested": True}
    assert interrupted == [target]
    parent = _SUPERVISOR if target == _ORCHESTRATOR else _ORCHESTRATOR
    assert _CALLER not in conversations, "呼出元の会話を作らない"
    assert {name: item.caller for name, item in conversations.items()} == before, "親の会話の文脈を変えない"
    assert not session_layout.status_directory(_CALLER, state_paths.state_dir()).exists(), "呼出元の状態を書かない"
    result = await conversations[parent].manager.wait()
    assert result["agent_message"] == "中断までの経過", "結果は起動した親の待機に残る"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, "distribution:x"], ids=["normal", "isolated"])
@pytest.mark.parametrize(
    ("changes", "arguments"),
    [
        pytest.param({"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, {}, id="claude-delegate"),
        pytest.param({"AGENT_TOOLKIT_OWNER_SESSION": "parent"}, {}, id="codex-delegate"),
        pytest.param({"AGENT_TOOLKIT_RUN_SKILL_ID": "run"}, {}, id="run-skill"),
        pytest.param({"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}, {}, id="claude-print"),
        pytest.param({"CLAUDE_CODE_SESSION_ID": _WORKER}, {}, id="registered-without-marks"),
        pytest.param({"CLAUDE_CODE_SESSION_ID": ""}, {}, id="no-conversation"),
        pytest.param({}, {"stop": True}, id="stop"),
        pytest.param({}, {"force": True}, id="force"),
    ],
)
async def test_other_callers_and_stronger_operations_are_refused(
    served: tuple[dict[str, Conversation], list[str]],
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, str],
    arguments: dict[str, bool],
    scope: str | None,
) -> None:
    _conversations, interrupted = served
    monkeypatch.setattr(service_distribution, "isolated_scope", lambda *_: scope)
    for name, value in changes.items():
        monkeypatch.setenv(name, value)
    assert await asyncio.to_thread(_kill, _ORCHESTRATOR, **arguments) == 1
    assert not interrupted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("listed", "marks"),
    [
        pytest.param("another", {}, id="print-or-subagent"),
        pytest.param(_CALLER, {"AGENT_TOOLKIT_OWNER_SESSION": "parent"}, id="delegate"),
        pytest.param(_CALLER, {"AGENT_TOOLKIT_RUN_SKILL_ID": "run"}, id="run-skill"),
        pytest.param(_CALLER, {"CLAUDE_CODE_SESSION_ID": "outer"}, id="inside-claude"),
    ],
)
async def test_antigravity_callers_without_a_person_are_refused(
    served: tuple[dict[str, Conversation], list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    listed: str,
    marks: dict[str, str],
) -> None:
    _conversations, interrupted = served
    monkeypatch.setattr(service_distribution, "isolated_scope", lambda *_: "distribution:x")
    _as_antigravity(tmp_path, monkeypatch, listed)
    for name, value in marks.items():
        monkeypatch.setenv(name, value)
    assert await asyncio.to_thread(_kill, _ORCHESTRATOR) == 1
    assert not interrupted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "marks"),
    [
        pytest.param({"display": "別の依頼"}, {}, id="print-while-a-person-types-elsewhere"),
        pytest.param({"typed_at": _ASKED_AT - 60}, {}, id="print-with-an-earlier-input"),
        pytest.param({"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK"}, {}, id="subagent"),
        pytest.param({}, {"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}, id="delegate"),
        pytest.param({}, {"AGENT_TOOLKIT_RUN_SKILL_ID": "run"}, id="run-skill"),
        pytest.param({}, {"CLAUDE_CODE_SESSION_ID": "outer"}, id="inside-claude"),
    ],
)
async def test_first_antigravity_turns_without_a_person_are_refused(
    served: tuple[dict[str, Conversation], list[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    changes: dict[str, Any],
    marks: dict[str, str],
) -> None:
    _conversations, interrupted = served
    monkeypatch.setattr(service_distribution, "isolated_scope", lambda *_: "distribution:x")
    _as_first_antigravity_turn(tmp_path, monkeypatch, **changes)
    for name, value in marks.items():
        monkeypatch.setenv(name, value)
    assert await asyncio.to_thread(_kill, _ORCHESTRATOR) == 1
    assert not interrupted


@pytest.mark.asyncio
async def test_a_first_antigravity_turn_cannot_interrupt_other_sessions(
    served: tuple[dict[str, Conversation], list[str]], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    _conversations, interrupted = served
    monkeypatch.setattr(service_distribution, "isolated_scope", lambda *_: "distribution:x")
    _as_first_antigravity_turn(tmp_path, monkeypatch)
    assert await asyncio.to_thread(_kill, _OTHER) == 1
    assert not interrupted


@pytest.mark.asyncio
async def test_sessions_outside_the_process_loop_are_refused(
    served: tuple[dict[str, Conversation], list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _conversations, interrupted = served
    monkeypatch.setattr(service_distribution, "isolated_scope", lambda *_: "distribution:x")
    assert await asyncio.to_thread(_kill, _OTHER) == 1
    assert not interrupted


@pytest.mark.parametrize(
    ("source", "expected"),
    [("cli", True), ("vscode", True), ("exec", False), ({"subagent": {"thread_spawn": {}}}, False), (None, False)],
)
def test_codex_caller_is_judged_by_its_recorded_source(
    environment: None, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, source: object, expected: bool
) -> None:
    del environment
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    if source is not None:
        path = tmp_path / "codex" / "sessions" / "2026" / "12" / "18" / f"rollout-2026-12-18T00-00-00-{_CALLER}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"type": "session_meta", "payload": {"id": _CALLER, "source": source}}), encoding="utf-8")
    assert managed_interrupt.interactive_caller({"CODEX_THREAD_ID": _CALLER}) is expected
    assert not managed_interrupt.interactive_caller({"CODEX_THREAD_ID": _CALLER, "CLAUDE_CODE_SESSION_ID": "outer"})


def test_the_supervisor_keeps_its_own_route(environment: None) -> None:
    """スーパーバイザー自身の中断は、結果を回収する通常の経路を保つ。  pyfltr: allow-comment"""
    del environment
    _publish(_ORCHESTRATOR, _SUPERVISOR)
    arguments = {"session_id": _ORCHESTRATOR}
    assert managed_interrupt.target(arguments, {"CLAUDE_CODE_SESSION_ID": _SUPERVISOR}) is None


def _runner_agent(conversation: str, launcher: str) -> str:
    columns = {"owner_root": _SUPERVISOR, "owner_writer": "root.json", "cwd": "/work", "plugin_root": "/plugin"}
    with agents_db.connect() as connection:
        return agents_db.adopt(
            connection,
            conversation,
            caller={},
            resume={},
            row={"turn_seq": 1, "status": "completed", "model_type": "execute"},
            launcher=launcher,
            **columns,
        )


@pytest.mark.usefixtures("environment")
def test_runner_agents_of_the_loop_are_stopped_only_by_their_launchers_or_an_interactive_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, child, other = (
        _runner_agent(conversation, launcher)
        for conversation, launcher in (("lane-talk", _SUPERVISOR), ("child-talk", "lane-talk"), ("other-talk", _CALLER))
    )

    def allowed(session_id: str, environment: dict[str, str], **options: bool) -> bool:
        try:
            managed_interrupt.check_agent({"session_id": session_id, **options}, environment)
        except ActionableError:
            return False
        return True

    interactive = {"CLAUDE_CODE_SESSION_ID": _CALLER}
    delegated = {**interactive, "AGENT_TOOLKIT_DELEGATED_SESSION": "1"}
    for target in (lane, child, "child-talk"):
        # hookは、この判定が真の会話へのサブエージェントからの中断を止める。  # pyfltr: allow-comment
        assert managed_interrupt.covers({"session_id": target})
        assert allowed(target, interactive) and not allowed(target, delegated)
        assert not allowed(target, interactive, stop=True) and not allowed(target, interactive, force=True)
        assert allowed(target, {"CLAUDE_CODE_SESSION_ID": _SUPERVISOR}, stop=True)
        assert allowed(target, {**delegated, agents_db.AGENT_ENV: lane}, stop=True)
    assert not allowed(lane, {**delegated, agents_db.AGENT_ENV: child})
    assert not managed_interrupt.covers({"session_id": other}) and allowed(other, delegated, stop=True)
    monkeypatch.setenv(agents_db.AGENT_ENV, child)
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    with pytest.raises(SystemExit) as ended:
        atk.main(["agents", "kill", "--arguments", json.dumps({"session_id": lane})])
    assert ended.value.code == 1
