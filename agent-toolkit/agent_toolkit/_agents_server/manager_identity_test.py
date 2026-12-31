from __future__ import annotations

import asyncio
import logging
import os
import pathlib
import uuid
from typing import Any

import pytest

from agent_toolkit._agents_server import caller_conversation, mcp_tools, shared_roots, state
from agent_toolkit._agents_server import claude as claude_backend
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import config as _atk_config
from agent_toolkit._common import mcp_environment, state_paths
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import legacy_registry, legacy_status_files, manager_conversation
from agent_toolkit._testing.agents_server_support import (
    AssistantMessage,
    FakeBackend,
    FakeClaudeClient,
    ResultMessage,
    SystemMessage,
    _assert_no_forbidden_keys,
    _complete,
    _install_backend,
    install_backend,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_parallel_claude_delegates_get_distinct_session_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    parent = str(uuid.uuid4())
    for name, value in {
        "CLAUDE_CODE_SESSION_ID": parent,
        "CLAUDE_CODE_REMOTE": "true",
        "CLAUDE_CODE_REMOTE_SESSION_ID": "cse_test_parallel",
        "AGENT_TOOLKIT_DELEGATED_PLUGIN_ROOT": "stale-parent-plugin-root",
        "CLAUDE_CODE_POST_FOR_SESSION_INGRESS_V2": "true",
        "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h",
    }.items():
        monkeypatch.setenv(name, value)
    async with server_manager.AgentsServerManager(root_session_id=parent) as manager:
        mcp_tools._prepare_child_environment()
        inherited: list[dict[str, str]] = []

        def client_factory(options: Any) -> FakeClaudeClient:
            environment = {**os.environ, **options.env}
            inherited.append(environment)
            identifier = parent if environment.get("CLAUDE_CODE_REMOTE_SESSION_ID") else str(uuid.uuid4())
            return FakeClaudeClient(
                [
                    [
                        SystemMessage(identifier),
                        AssistantMessage(identifier),
                        ResultMessage(f"状態: completed\n結果: {identifier}"),
                    ]
                ]
            )

        async with claude_backend.ClaudeServerManager(
            manager.sessions,
            client_factory=client_factory,
            root_session_id=parent,
        ) as backend:
            install_backend(manager, "claude", backend)
            try:
                started = await asyncio.gather(
                    *[manager.start("claude:sonnet/high", "識別子確認", str(tmp_path)) for _ in range(2)]
                )
                identifiers = {response["session_id"] for response in started}
                assert len(identifiers) == 2 and parent not in identifiers
                for environment in inherited:
                    forbidden = mcp_environment._NON_INHERITABLE_NAMES - {
                        "agent_toolkit_owner_session",
                        "agent_toolkit_delegated_session",
                        "agent_toolkit_delegated_launch_kind",
                        "agent_toolkit_delegated_plugin_root",
                        "claude_code_prompt_cache_ttl",
                    }
                    assert not forbidden.intersection(name.casefold() for name in environment)
                    assert environment["AGENT_TOOLKIT_OWNER_SESSION"] == parent
                    assert environment["AGENT_TOOLKIT_DELEGATED_SESSION"] == "1"
                    assert environment["AGENT_TOOLKIT_DELEGATED_LAUNCH_KIND"] == "delegate"
                    assert environment["CLAUDE_CODE_PROMPT_CACHE_TTL"] == "5m"
                    assert (
                        environment["AGENT_TOOLKIT_DELEGATED_PLUGIN_ROOT"]
                        == claude_backend.plugin_roots.SERVER_PLUGIN_ROOT.as_posix()
                    )
                assert all(
                    [(await manager_conversation.show(manager, identifier))["result_available"] for identifier in identifiers]
                )
                for identifier in identifiers:
                    assert manager.sessions[identifier].agent_message == f"状態: completed\n結果: {identifier}"
            finally:
                await manager.close()


@pytest.mark.parametrize("existing", ["running", "completed", "root", "expired", "registry"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_start_rejects_duplicate_session_id(existing: str, tmp_path: pathlib.Path) -> None:
    root = str(uuid.uuid4())
    async with server_manager.AgentsServerManager(root_session_id=root) as manager:
        identifier = root if existing == "root" else str(uuid.uuid4())
        old = state.SessionState(identifier, str(tmp_path), engine="claude")
        if existing == "completed":
            _complete(old, message="保持すべき結果")
        else:
            old.touch()
        if existing == "root":
            pass
        elif existing in {"running", "completed"}:
            manager.sessions[identifier] = old
        elif existing == "expired":
            manager.expired_sessions[identifier] = state.SessionResumeState.from_session(old)
        else:
            legacy_registry.publish_session(old)
        before = {path: path.read_bytes() for path in state_paths.state_dir().rglob("*.json")}
        async with claude_backend.ClaudeServerManager(
            manager.sessions,
            client_factory=lambda _options: FakeClaudeClient([[SystemMessage(identifier)]]),
            root_session_id=root,
            validate_session_id=manager._validate_session_id if existing == "expired" else None,
        ) as backend:
            install_backend(manager, "claude", backend)
            try:
                with pytest.raises(ActionableError, match="duplicate session_id") as raised:
                    await manager.start("claude:sonnet/high", "重複確認", str(tmp_path))
                assert raised.value.next_action
                assert "existing=" in str(raised.value)
                if existing in {"running", "completed"}:
                    assert manager.sessions[identifier] is old
                assert {path: path.read_bytes() for path in before} == before
            finally:
                await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "claude"])
async def test_start_projects_shared_state_without_internal_fields(
    engine: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    writer = legacy_status_files.StatusFile(
        {},
        shared_roots.StatusFileIdentity("root-session", "root.json", None),
        state_root=tmp_path,
    )
    async with legacy_status_files.serving(writer) as manager:
        _install_backend(manager, engine, FakeBackend(manager.sessions, engine))
        monkeypatch.setattr(
            _atk_config, "parse_unresolved_model_candidates", lambda _model_type, **_kwargs: [(engine, "model", "high")]
        )
        with caplog.at_level(logging.INFO, logger="agent-toolkit.agents-server.mcp"):
            response = await manager.start("plan", "調査", str(tmp_path))
        assert response == {
            "session_id": f"{engine}-session",
            "engine": engine,
            "status": "running",
            "model_type": "plan",
            "model": "model",
            "effort": "high",
            "label": "delegate",
            "launch_preference": {
                "preferred": {"engine": engine, "model": "model", "effort": "high"},
                "reason": "preferred",
            },
        }
        _assert_no_forbidden_keys(response)
        assert f"session_transition event=start session_id={engine}-session writer=mcp-manager status=running" in caplog.text


@pytest.mark.parametrize(
    ("environment", "host_alias", "expected"),
    [
        ({"CLAUDE_CODE_SESSION_ID": "claude-main"}, None, "claude-main"),
        (
            {
                "AGENT_TOOLKIT_OWNER_SESSION": "owner-root",
                "AGENT_TOOLKIT_DELEGATED_SESSION": "1",
                "CLAUDE_CODE_SESSION_ID": "claude-delegate",
            },
            None,
            "claude-delegate",
        ),
        (
            {"AGENT_TOOLKIT_OWNER_SESSION": "owner-root", "AGENT_TOOLKIT_STATUS_HOST_SESSION": "writer-1"},
            ("owner-root", "writer-1", "codex-thread-9"),
            "codex-thread-9",
        ),
        ({"CODEX_THREAD_ID": "codex-thread-direct"}, None, "codex-thread-direct"),
    ],
    ids=["claude-main", "claude-delegate", "codex-delegate", "codex-direct"],
)
def test_launcher_is_the_conversation_that_called(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    environment: dict[str, str],
    host_alias: tuple[str, str, str] | None,
    expected: str,
) -> None:
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    if host_alias is not None:
        root_session_id, writer, host = host_alias
        shared_roots.write_host_alias(root_session_id, writer, host, tmp_path)
    identity = shared_roots.resolve_status_file_identity(environment) or shared_roots.StatusFileIdentity(
        f"{shared_roots.PROCESS_ROOT_PREFIX}test", "root.json", None
    )
    assert caller_conversation.CallerConversation(identity, environment).launcher_session_id() == expected
