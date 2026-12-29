from __future__ import annotations

import asyncio
import json
import pathlib
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import claude, codex, launch_prompts, plugin_root, service_state, state
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._agents_server.context_deliveries import ContextDeliveries
from agent_toolkit._common import delegated_session, message_format, runtime_environment
from agent_toolkit._testing.agents_server_support import (
    FakeBackend,
    FakeCodexClient,
    QueueClaudeClient,
    SystemMessage,
    _manager_with_fake,
    install_backend,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_MARKER = '<atk-auto source="agent-toolkit" kind="plugin-resources">'
_PACKAGE = pathlib.Path(__file__).resolve().parent


def _counts(prompts: list[str]) -> list[int]:
    return [prompt.count(_MARKER) for prompt in prompts]


@pytest.mark.asyncio
async def test_start_and_followups_send_resources_only_on_first_input_and_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:gpt-6-sol/medium")
    async with _manager_with_fake("codex") as (manager, backend):
        await manager.start("execute", "調査", str(tmp_path))
        session = manager.sessions["codex-session"]
        await manager._send_with_resources(session, "継続1")
        await manager._send_with_resources(session, "継続2")
        assert _counts(backend.prompts) == [1, 0, 0]
        assert "長いskills/*/SKILL.mdの区間末尾行を示す" in backend.prompts[0]

        original = launch_prompts.plugin_resource_instructions

        def changed(*args: Any, **kwargs: Any) -> str:
            return (
                original(*args, **kwargs)
                + "\n\n"
                + '<atk-auto source="agent-toolkit" kind="caller-runtime">\n変化\n</atk-auto>'
            )

        monkeypatch.setattr(launch_prompts, "plugin_resource_instructions", changed)
        await manager._send_with_resources(session, "継続3")
        await manager._send_with_resources(session, "継続4")
        assert _counts(backend.prompts) == [1, 0, 0, 1, 0]
        assert "caller-runtime" in backend.prompts[3]


@pytest.mark.asyncio
async def test_failed_send_does_not_record_and_resends_next_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        session = state.SessionState("failing", str(tmp_path), engine="codex", status="running")

        async def fail(current: state.SessionState, prompt: str) -> dict[str, Any]:
            del current
            backend.prompts.append(prompt)
            raise RuntimeError("送信失敗")

        with monkeypatch.context() as failing:
            failing.setattr(backend, "send_message", fail)
            with pytest.raises(RuntimeError):
                await manager._send_with_resources(session, "継続1")
        await manager._send_with_resources(session, "継続2")
        await manager._send_with_resources(session, "継続3")
        assert _counts(backend.prompts) == [1, 1, 0]


class _CapturingResumeBackend(FakeBackend):
    def __init__(self, sessions: dict[str, state.SessionState], engine: str) -> None:
        super().__init__(sessions, engine)
        self.resumed: list[str] = []

    async def resume(self, session_id: str, prompt: state.ResumePrompt, *args: Any, **kwargs: Any) -> state.SessionState:
        async def capture(value: str) -> None:
            self.resumed.append(value)

        original = prompt.deliver

        async def deliver(_sender: Any) -> None:
            await original(capture)

        cast(Any, prompt).deliver = deliver
        return await super().resume(session_id, prompt, *args, **kwargs)


@pytest.mark.parametrize("saved", ["same", "changed", "missing", "broken", "malformed"])
@pytest.mark.asyncio
async def test_resume_reuses_only_readable_matching_records(tmp_path: pathlib.Path, saved: str) -> None:
    async with server_manager.AgentsServerManager() as manager:
        backend = _CapturingResumeBackend(manager.sessions, "codex")
        install_backend(manager, "codex", backend)
        original = state.SessionState("resumed", str(tmp_path), engine="codex", status="completed", turn_seq=1)
        prefix = launch_prompts.resource_prefix(
            original.context_deliveries, "server", plugin_root.SERVER_PLUGIN_ROOT, "codex", str(tmp_path)
        )
        if saved == "changed":
            prefix = original.context_deliveries.prefix("server", "旧版")
        if saved != "missing":
            original.context_deliveries.record(prefix)
        codec = service_state._StateCodec()
        payload = json.loads(json.dumps(codec.encode(state.SessionResumeState.from_session(original))))
        if saved == "broken":
            payload["fields"]["context_deliveries"] = {"kind": "tuple"}
        if saved == "malformed":
            payload["fields"]["context_deliveries"] = codec.encode(("invalid",))
        resume_state = codec.decode(payload)
        session = await manager._run_resume(resume_state, state.ResumePrompt("再開"))
        assert _counts(backend.resumed) == [0 if saved == "same" else 1]
        await manager._send_with_resources(session, "継続")
        assert _counts(backend.prompts[-1:]) == [0]


@pytest.mark.usefixtures("codex_stable_plugin_roots")
@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_codex_compaction_resends_resources(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    async with (
        server_manager.AgentsServerManager() as manager,
        codex.AppServerManager(manager.sessions, manager._condition) as backend,
    ):
        install_backend(manager, "codex", backend)
        client = FakeCodexClient()
        monkeypatch.setattr(backend, "_ensure_client", AsyncMock(return_value=client))
        monkeypatch.setattr(backend, "_owned_client", lambda _session: client)
        session = await backend.start("作業", str(tmp_path))
        await manager._send_with_resources(session, "追加1")
        await manager._send_with_resources(session, "追加2")
        await backend._handle_notification(
            {
                "method": "item/completed",
                "params": {
                    "threadId": session.session_id,
                    "turnId": session.turn_id,
                    "item": {"type": "contextCompaction", "id": "compact-1"},
                    "completedAtMs": 2,
                },
            },
            client=client,
        )
        await manager._send_with_resources(session, "追加3")
        steers = [str(params) for method, params, *_ in client.requests if method == "turn/steer"]
        assert _counts(steers) == [1, 0, 1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_claude_compaction_and_followups(tmp_path: pathlib.Path) -> None:
    client = QueueClaudeClient([[SystemMessage("compact-session")], [], [], []])
    async with (
        server_manager.AgentsServerManager() as manager,
        claude.ClaudeServerManager(client_factory=lambda _options: client) as backend,
    ):
        install_backend(manager, "claude", backend)
        try:
            session = await backend.start("初回", str(tmp_path))
            await manager._send_with_resources(session, "継続1")
            await manager._send_with_resources(session, "継続2")
            compact = SystemMessage(session.session_id)
            compact.subtype = "compact_boundary"
            client.messages.put_nowait(compact)
            while session.context_deliveries.snapshot():
                await asyncio.sleep(0.01)
            await manager._send_with_resources(session, "継続3")
            assert _counts(client.queries[1:]) == [1, 0, 1]
        finally:
            await backend.close()


@pytest.mark.parametrize("updated", [False, True])
@pytest.mark.asyncio
async def test_claude_reload_appends_only_when_not_yet_delivered(tmp_path: pathlib.Path, updated: bool) -> None:
    queries: list[str] = []

    class Client:
        async def query(self, body: str) -> None:
            queries.append(body)

    reloader = cast(Any, SimpleNamespace(plugin_path=plugin_root.SERVER_PLUGIN_ROOT, updated=updated))
    deliveries = ContextDeliveries()
    server = launch_prompts.resource_prefix(deliveries, "server", plugin_root.SERVER_PLUGIN_ROOT, "claude", str(tmp_path))
    for body in (server.apply("初回"), "継続1", "継続2"):
        await claude.ClaudeServerManager._query_with_resources(
            Client(),
            reloader,
            str(tmp_path),
            deliveries,
            body,
        )
    assert _counts(queries) == [1, 0, 0]
    if updated:
        deliveries.forget()
        await claude.ClaudeServerManager._query_with_resources(
            Client(),
            reloader,
            str(tmp_path),
            deliveries,
            "圧縮後",
        )
        assert _counts(queries[-1:]) == [1]


@pytest.mark.asyncio
async def test_claude_reload_replaces_caller_version_with_resources(tmp_path: pathlib.Path) -> None:
    caller = tmp_path / "caller"
    (caller / ".claude-plugin").mkdir(parents=True)
    (caller / ".claude-plugin/plugin.json").write_text('{"name": "agent-toolkit", "version": "1.0.0"}', encoding="utf-8")
    environment = {"HOME": str(tmp_path), delegated_session.CALLER_PLUGIN_ROOT_ENV: str(caller)}
    deliveries = ContextDeliveries()
    client = QueueClaudeClient([[]])
    reloader = cast(Any, SimpleNamespace(plugin_path=plugin_root.SERVER_PLUGIN_ROOT, updated=True))
    follow_up = message_format.auto_message("追加の依頼", source="agents-server", kind="delivery")
    with runtime_environment.bind(runtime_environment.CallerContext(environment, tmp_path)):
        prefix = launch_prompts.resource_prefix(deliveries, "server", plugin_root.SERVER_PLUGIN_ROOT, "claude", str(tmp_path))
        await claude.ClaudeServerManager._query_with_resources(
            client, reloader, str(tmp_path), deliveries, prefix.apply(follow_up)
        )
    assert client.queries[0].count('kind="caller-runtime"') == 1
    assert "バージョンは 1.0.0" in client.queries[0]
    assert client.queries == [prefix.apply(follow_up)]


def test_caller_notice_is_resent_for_new_version_but_not_for_new_copy(tmp_path: pathlib.Path) -> None:
    deliveries = ContextDeliveries()

    def deliver(name: str, version: str) -> str:
        caller = tmp_path / name
        (caller / ".claude-plugin").mkdir(parents=True)
        manifest = {"name": "agent-toolkit", "version": version}
        (caller / ".claude-plugin/plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        environment = {"HOME": str(tmp_path), delegated_session.CALLER_PLUGIN_ROOT_ENV: str(caller)}
        with runtime_environment.bind(runtime_environment.CallerContext(environment, tmp_path)):
            prefix = launch_prompts.resource_prefix(
                deliveries, "server", plugin_root.SERVER_PLUGIN_ROOT, "claude", str(tmp_path)
            )
        deliveries.record(prefix)
        return prefix.text

    first = deliver("turn-1", "1.0.0")
    assert str(tmp_path / "turn-1") in first
    assert deliver("turn-2", "1.0.0") == ""
    assert "バージョンは 2.0.0" in deliver("turn-3", "2.0.0")


def test_resource_prefix_is_composed_only_through_delivery_records() -> None:
    names = ("plugin_resource_instructions", "caller_runtime_instructions")
    offenders = [
        path.name
        for path in sorted(_PACKAGE.glob("*.py"))
        if not path.name.endswith("_test.py")
        and path.name != "launch_prompts.py"
        and any(name in path.read_text(encoding="utf-8") for name in names)
    ]
    assert not offenders


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["explore", "shell", "write"])
async def test_lightweight_start_skips_skill_ranges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, kind: state.LaunchKind
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:gpt-6-sol/medium")
    async with _manager_with_fake("codex") as (manager, backend):
        await manager.start("execute", "調査", str(tmp_path), launch_kind=kind)
        assert _counts(backend.prompts) == [1]
        assert "長いskills/*/SKILL.mdの区間末尾行を示す" not in backend.prompts[0]
