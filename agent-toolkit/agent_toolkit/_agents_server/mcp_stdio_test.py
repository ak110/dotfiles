from __future__ import annotations

import asyncio
import contextlib

# pylint: disable=protected-access
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import AsyncGenerator, Callable, Generator
from types import SimpleNamespace
from typing import Any

import anyio
import claude_agent_sdk
import psutil
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.message import SessionMessage
from mcp.types import CallToolRequestParams, CallToolResult, ErrorData, JSONRPCError, JSONRPCRequest, JSONRPCResponse

from agent_toolkit._agents_server import codex as codex_backend
from agent_toolkit._agents_server import (
    logging_config,
    mcp_tools,
    mcp_transport,
    service_forward,
    service_rpc,
    service_transport,
    session_errors,
    tool_call_metrics,
)
from agent_toolkit._agents_server import service as agents_service
from agent_toolkit._agents_server.mcp_transport_test import (
    _PLUGIN_ROOT,
    _mcp_at,
    _publish_test_distribution,
)
from agent_toolkit._agents_server.mcp_transport_test import (
    _launcher_environment as _launcher_environment,
)
from agent_toolkit._agents_server.mcp_transport_test import (
    _launcher_runtime as _launcher_runtime,
)
from agent_toolkit._agents_server.service_context import ServiceManagers
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._atk import config as atk_config
from agent_toolkit._common import (
    process_identity,
    process_tree,
    runtime_environment,
    service_distribution,
    session_registry,
    state_paths,
)
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX, ActionableError
from agent_toolkit._testing import service_lifetime
from agent_toolkit._testing.agents_server_support_common import FakeBackend, _complete, _install_backend
from agent_toolkit._testing.agents_server_tool_contract import EXPECTED_TOOL_NAMES
from agent_toolkit._testing.codex_plugin_support import _stop_mcp_services

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


@contextlib.contextmanager
def _stdio_deadline() -> Generator[Callable[[str], None]]:
    started = time.monotonic()
    phases = [("起動", 0.0)]
    try:
        # pyfltr: allow-comment readyの30秒に転送側の起動・初期化の時間を加え、ping成功後に操作の20秒を確保する。
        with anyio.fail_after(45) as scope:

            def enter(phase: str) -> None:
                phases.append((phase, time.monotonic() - started))
                if phase == "操作":
                    scope.deadline = anyio.current_time() + 20

            yield enter
    except BaseException as error:
        stages = " → ".join(f"{name} +{elapsed:.3f}s" for name, elapsed in phases)
        error.add_note(f"MCP標準入出力: {stages}、失敗 +{time.monotonic() - started:.3f}s")
        raise


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["initialize", "操作"])
async def test_stdio_deadline_fails_in_each_phase(phase: str, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = anyio
    with monkeypatch.context() as patch:
        patch.setattr(
            sys.modules[__name__],
            "anyio",
            SimpleNamespace(
                fail_after=lambda seconds: runtime.fail_after(0 if phase == "initialize" else seconds),
                current_time=lambda: runtime.current_time() - 21,
            ),
        )
        with pytest.raises(TimeoutError) as failure, _stdio_deadline() as enter:
            enter(phase)
            await runtime.sleep(0)
    assert phase in failure.value.__notes__[-1]


@contextlib.asynccontextmanager
async def _stdio_client(tmp_path: pathlib.Path, host_environment: dict[str, str]) -> AsyncGenerator[ClientSession]:
    with service_lifetime.guard(tmp_path):
        async with _owned_stdio_client(tmp_path, host_environment) as client:
            yield client


@contextlib.asynccontextmanager
async def _owned_stdio_client(tmp_path: pathlib.Path, host_environment: dict[str, str]) -> AsyncGenerator[ClientSession]:
    plugin_root = shutil.copytree(
        _PLUGIN_ROOT,
        tmp_path / "distribution" / "agent-toolkit",
        ignore=shutil.ignore_patterns("__pycache__", ".venv", ".git", ".launch-uv-cache"),
    )
    env = {
        key: value
        for key, value in host_environment.items()
        if key not in {"AGENT_TOOLKIT_OWNER_SESSION", "CLAUDE_CODE_SESSION_ID", "VIRTUAL_ENV"}
    }
    env.update(XDG_STATE_HOME=str(tmp_path), LOCALAPPDATA=str(tmp_path))

    search_path = os.pathsep.join(
        directory for directory in os.get_exec_path(host_environment) if pathlib.Path(directory).name != "shims"
    )
    env["PATH"] = search_path
    # pyfltr: allow-comment 転送側は依存を入れていないPythonで動く。-Sでsite-packagesを外し、配布物だけを探索パスに置く。
    env["PYTHONPATH"] = str(plugin_root)
    registry_dir = _publish_test_distribution(env, tmp_path, plugin_root)
    registered = service_distribution.identity(plugin_root)
    expected_generation, _ = service_forward.code_identity(plugin_root, registry_dir)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-S", str(plugin_root / "agent_toolkit" / "agents_server_mcp.py")],
        env=env,
    )
    service: psutil.Process | None = None
    supervisor: psutil.Process | None = None
    identity: process_identity.ProcessIdentity | None = None
    try:
        with _stdio_deadline() as enter:
            if os.name == "nt":
                caller = runtime_environment.CallerContext(env, tmp_path)
                existing = await anyio.to_thread.run_sync(service_forward.ensure_service, caller, plugin_root)
            enter("転送開始")
            async with stdio_client(params) as streams:
                read, write = streams
                async with ClientSession(read, write) as client:
                    enter("initialize")
                    initialized = await client.initialize()
                    assert initialized.protocol_version == "2025-11-25"
                    enter("ping")
                    await client.send_ping()
                    enter("操作")
                    path = registry_dir / "generations.json"
                    caller = runtime_environment.CallerContext(env, tmp_path)
                    actual = service_transport.namespace(service_transport.plugin_caller(caller, plugin_root))
                    assert actual == registry_dir and path.is_file(), (
                        f"登録={registered} 転送時={service_distribution.identity(plugin_root)} "
                        f"通常={path} 記録あり={path.is_file()} 選択先={actual} "
                        f"記録あり={(actual / 'generations.json').is_file()}"
                    )
                    registry = json.loads(path.read_text(encoding="utf-8"))
                    assert registry["current"] == expected_generation
                    target = registry["generations"][registry["current"]]
                    if os.name == "nt":
                        assert target["process"] == existing["process"]
                    service = psutil.Process(int(target["process"].split(":", 1)[0]))
                    supervisor = service.parent()
                    assert supervisor is not None and str(path.parent) in supervisor.cmdline()
                    if os.name == "nt":
                        while (parent := supervisor.parent()) is not None:
                            args = parent.cmdline()
                            if "--agents-service" not in args or str(path.parent) not in args:
                                break
                            supervisor = parent
                    assert str(path.parent) in service.cmdline()
                    identity = process_identity.ProcessIdentity.capture(service)
                    yield client
    except BaseException:
        # CIの一時領域は終了後に消えるため、起動失敗の一次診断を試験の保存出力へ含める。
        for diagnostic in registry_dir.glob("*.stderr.log"):
            print(f"{diagnostic}:\n{diagnostic.read_text(encoding='utf-8', errors='replace')}", file=sys.stderr)
        raise
    finally:
        if service is not None and supervisor is not None and identity is not None:
            assert identity.matches(service)
            service.terminate()
            remaining = process_tree.wait_until_released([supervisor], timeout=20)
            if remaining:
                _stop_mcp_services(tmp_path)
                pytest.fail("service停止後もsupervisorが退出しない")
        else:
            _stop_mcp_services(tmp_path)


@pytest.mark.asyncio
@pytest.mark.cpu_limit(
    2.5,
    reason=(
        "準備済みruntimeで実MCPのschemaと成功・失敗応答を取得し、サービス・共有リスナーの回収まで確認する"
        "（Linux CI CPU合計1.084秒）。"
    ),
)
@pytest.mark.timeout(90)
async def test_stdio_lists_tools_and_returns_tool_results(tmp_path: pathlib.Path, launcher_environment: dict[str, str]) -> None:
    async with _stdio_client(tmp_path, launcher_environment) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert set(tools) == EXPECTED_TOOL_NAMES
        for tool in tools.values():
            assert tool.description
            assert tool.input_schema["type"] == "object"
            assert all(field.get("description") for field in tool.input_schema["properties"].values())
        schema = tools["send_message"].input_schema
        assert schema["required"] == ["session_id"]
        assert {"prompt", "instruction", "extra_params"} <= schema["properties"].keys()
        result = await client.call_tool("list", {})
        assert not result.is_error
        assert result.structured_content is not None
        assert result.structured_content["sessions"] == []
        for name, arguments in [
            ("show", {"session_id": "missing"}),
            ("start", {}),
            ("send_message", {"session_id": "missing", "prompt": "追加の指示"}),
            ("send_message", {"session_id": "missing", "prompt": "追加の指示", "timeout": 5}),
        ]:
            result = await client.call_tool(name, arguments)
            assert result.is_error
            body = "\n".join(part.text for part in result.content if part.type == "text")
            assert NEXT_ACTION_PREFIX in body
        assert not (await client.call_tool("list", {})).is_error
    log = (tmp_path / "agent-toolkit" / "agents-server.log").read_text(encoding="utf-8")
    assert "MCP initializeを受信しました" in log
    assert "MCP initialize応答が完了しました" in log
    if os.name != "nt":
        assert "manager closeが完了しました" in log
    else:
        [path] = (tmp_path / "agent-toolkit" / logging_config.INSTANCE_DIRECTORY_NAME).glob("*.jsonl")
        events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        assert any(event["event"] == "process_exited" for event in events)
        reference = logging_config.diagnostics_reference(
            logging_config.InstanceReference(path.stem, 1), state_root=tmp_path / "agent-toolkit"
        )
        assert reference["status"] == "collected"

    metrics = tmp_path / "agent-toolkit" / tool_call_metrics.FILE_NAME
    with metrics.open(encoding="utf-8") as stream:
        rows = [json.loads(line) for line in stream]
    start, end = [row for row in rows if row["tool"] == "list"][:2]
    assert (start["phase"], end["phase"], end["result"]) == ("start", "end", "success")
    assert start["call_id"] == end["call_id"]
    instance_path = tmp_path / "agent-toolkit" / logging_config.INSTANCE_DIRECTORY_NAME / f"{start['instance_id']}.jsonl"
    assert instance_path.is_file()
    [start_rejected] = [row for row in rows if row["tool"] == "start" and row["phase"] == "end"]
    assert start_rejected["result"] == "invalid_input"


@pytest.mark.asyncio
async def test_stdio_cancellation_waits_for_owned_startup_before_recovery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = sys.modules[__name__]
    async_runtime = anyio
    scope = async_runtime.CancelScope()
    started, release, published = (threading.Event() for _ in range(3))
    recovered: list[bool] = []

    def ensure_service(*_args: object) -> dict[str, str]:
        started.set()
        assert release.wait(3)
        published.set()
        return {"process": "1:1"}

    async def cancel_startup() -> None:
        assert await async_runtime.to_thread.run_sync(started.wait, 3)
        scope.cancel()
        await async_runtime.sleep(0)
        release.set()

    @contextlib.contextmanager
    def deadline(_seconds: float) -> Generator[None]:
        with scope:
            yield
        if scope.cancel_called:
            raise TimeoutError

    monkeypatch.setattr(module, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
    monkeypatch.setattr(module, "anyio", SimpleNamespace(fail_after=deadline, to_thread=async_runtime.to_thread))
    monkeypatch.setattr(module, "_publish_test_distribution", lambda *_args: tmp_path)
    monkeypatch.setattr(module, "_stop_mcp_services", lambda _: recovered.append(published.is_set()))
    monkeypatch.setattr(service_lifetime, "guard", lambda _: contextlib.nullcontext())
    monkeypatch.setattr(service_forward, "ensure_service", ensure_service)
    async with async_runtime.create_task_group() as tasks:
        tasks.start_soon(cancel_startup)
        with pytest.raises(TimeoutError):
            async with _stdio_client(tmp_path, {}):
                pytest.fail("取り消された起動からstdioクライアントを作成した")
    assert scope.cancel_called
    assert recovered == [True]


@pytest.mark.asyncio
async def test_registered_tool_processing_exception(monkeypatch: pytest.MonkeyPatch) -> None:

    def fail_list(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("injected processing failure")

    monkeypatch.setattr(mcp_tools._default_manager(), "list_sessions", fail_list)
    result = await mcp_tools.mcp._call_registered_tool(None, CallToolRequestParams(name="list", arguments={}))
    assert isinstance(result, CallToolResult) and result.is_error
    assert any(
        "injected processing failure" in part.text and NEXT_ACTION_PREFIX in part.text
        for part in result.content
        if part.type == "text"
    )


class _FailingSend:
    """id=3の応答だけ送信に失敗する送信先。"""

    async def send(self, item: SessionMessage) -> None:
        if getattr(item.message, "id", None) == 3:
            raise OSError("write failed")

    async def aclose(self) -> None:
        pass


@pytest.mark.asyncio
async def test_initialization_streams_persist_initialize_diagnostics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """共有管理サービスの接続と同じ組み立てで、initializeの受信、応答完了および失敗を永続ログへ記録する。"""
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    logging_config.configure_logging()
    # SDK 2.3.0のJSON-RPC型から、受信と送信の公式構造を生成する。
    sender, receiver = anyio.create_memory_object_stream[SessionMessage | Exception](4)
    for i in range(1, 5):
        sender.send_nowait(SessionMessage(JSONRPCRequest(jsonrpc="2.0", method="initialize", id=i)))
    tracker = mcp_transport._InitializationLogTracker()
    read = mcp_transport._InitializationLoggingReceiveStream(receiver, tracker)
    write = mcp_transport._InitializationLoggingSendStream(_FailingSend(), tracker)
    try:
        async with sender, receiver:
            for i in range(1, 5):
                await read.receive()
                if i == 4:
                    break
                response = (
                    JSONRPCError(jsonrpc="2.0", id=i, error=ErrorData(code=-32602, message="invalid initialize"))
                    if i == 2
                    else JSONRPCResponse(jsonrpc="2.0", id=i, result={})
                )
                with contextlib.suppress(OSError):
                    await write.send(SessionMessage(response))
    finally:
        tracker.transport_closed()
        logging_config.close_logging()

    content = (tmp_path / "agents-server.log").read_text(encoding="utf-8")
    assert "MCP initializeを受信しました: request_id=1" in content
    assert "MCP initialize応答が完了しました: request_id=1" in content
    assert "MCP initialize応答が失敗しました: request_id=2" in content
    assert "exception_type=ErrorData exception=invalid initialize" in content
    assert "MCP initialize応答の送信に失敗しました: request_id=3" in content
    assert "MCP initializeが未完了のままtransportが終了しました: request_id=4" in content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "operation"),
    [
        (ActionableError("理由の本文", next_action="`list`で保持状態を確かめる"), "`list`で保持状態を確かめる"),
        (session_errors.SessionInitializationTimeoutError("initialize timed out"), "atk agents logs"),
        (codex_backend.AppServerError("failed to start codex app-server"), "導入と認証"),
        (RuntimeError("unexpected failure"), "`show`"),
        (ValueError("unexpected value"), "受理形式"),
        (claude_agent_sdk.CLINotFoundError("Claude Code not found"), "導入と認証"),
    ],
    ids=["actionable", "initialization-timeout", "backend-start", "other", "plain-value-error", "claude-sdk-cli-missing"],
)
async def test_tool_error_body_carries_next_action(
    error: Exception,
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCPツールのエラー本文は理由の後に`次の操作: `の行を持ち、失敗の種類に応じた操作を示す。

    MCPServerは例外の`str()`をエラー本文へ使うため、共通の例外型の次の操作も想定外の例外の案内も、
    登録の共通層が加えない限り委譲元へ届かない。
    """

    def raise_error(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise error

    async def keep_registry(_session_id: str) -> None:
        return None

    monkeypatch.setattr(
        mcp_tools, "_MANAGER", SimpleNamespace(take_over_orphaned_session=keep_registry, show_session=raise_error)
    )

    with pytest.raises(ToolError) as raised:
        await mcp_tools.mcp.call_tool("show", {"session_id": "3468feae-b2bf-4d67-ac55-3c40207e8b5b"})

    body = str(raised.value)
    reason, next_action = body.split(f"\n{NEXT_ACTION_PREFIX}", 1)
    assert reason.endswith(str(error))
    assert operation in next_action


def test_candidate_unavailable_next_action_follows_its_cause() -> None:
    """候補の不成立が原因に応じた次の操作を持つ場合はその操作を返し、利用上限で認証の確認へ誘導しない。"""
    waiting = "解除予定まで待つか、`model_type`へ別のengineの候補を指定して起動し直す"
    limited = codex_backend.StartCandidateUnavailable("利用上限で通常利用できない", next_action=waiting)
    assert mcp_transport._unexpected_error_next_action(limited) == waiting  # pylint: disable=protected-access
    plain = codex_backend.StartCandidateUnavailable("candidateDependencyUnavailable")
    assert "導入と認証" in mcp_transport._unexpected_error_next_action(plain)  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_stdio_resumes_claude_conversation_after_collection(tmp_path, launcher_environment, monkeypatch, caplog):
    parent = "ae44537c-e038-4d64-a231-0af5ea53c28e"
    caplog.set_level("INFO", logger="agent-toolkit.agents-server.service")
    contract = tmp_path / "whole-work-contract.md"
    contract.write_text("# 全体作業契約\n\n## 目的\n\n隔離したMCPの再開を検証する。\n", encoding="utf-8")
    environment = {
        **launcher_environment,
        "CLAUDE_CODE_SESSION_ID": parent,
        "XDG_STATE_HOME": str(tmp_path),
        "LOCALAPPDATA": str(tmp_path),
    }
    for name in ("CODEX_THREAD_ID", "VIRTUAL_ENV", "AGENT_TOOLKIT_OWNER_SESSION", "AGENT_TOOLKIT_DELEGATED_SESSION"):
        environment.pop(name, None)
    directory = _publish_test_distribution(environment, tmp_path, _PLUGIN_ROOT)
    generation, version = service_forward.code_identity(_PLUGIN_ROOT, directory)
    GenerationRegistry(directory).reserve(generation, _PLUGIN_ROOT, version)
    created = []
    create = ServiceManagers._create_conversation

    async def install_backend(managers, identifier, caller, env, native_codex, **options):
        conversation = await create(managers, identifier, caller, env, native_codex, **options)
        assert identifier == parent
        backend = FakeBackend(conversation.manager.sessions, "claude")
        backend.publish_registry = True
        _install_backend(conversation.manager, "claude", backend)
        created.append((managers, conversation, backend))
        return conversation

    monkeypatch.setattr(ServiceManagers, "_create_conversation", install_backend)
    monkeypatch.setattr(
        atk_config, "parse_unresolved_model_candidates", lambda *_args, **_kwargs: [("claude", "sonnet", "high")]
    )
    stop = asyncio.Event()
    server = asyncio.create_task(agents_service.run(directory, generation, stop=stop))
    diagnostics = tmp_path / "mcp-forwarder.stderr.log"
    try:
        with anyio.fail_after(40), diagnostics.open("w", encoding="utf-8") as errlog:
            while not (directory / f"{generation}.json").exists():
                if server.done():
                    await server
                await asyncio.sleep(0.025)
            await service_rpc.request(service_rpc.discovery(directory, generation), "publish", {})
            async with _mcp_at(_PLUGIN_ROOT, tmp_path, environment) as client:
                launched = await client.call_tool(
                    "start",
                    {
                        "cwd": str(tmp_path),
                        "mode": "delegate",
                        "prompt": "開始する",
                        "model_type": "chores",
                        "whole_contract_path": str(contract),
                    },
                )
                assert not launched.is_error and launched.structured_content is not None, launched.content
                identifier = launched.structured_content["session_id"]
                managers, original, _ = created[0]
                child = original.manager.sessions[identifier]
                child.publish_registry = True
                with managers._bound(original):
                    _complete(child)
                    await original.manager.save_session_state({identifier})
                with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as host:
                    identity = process_identity.ProcessIdentity.of(host.pid)
                    assert identity is not None
                    await asyncio.to_thread(host.communicate, b"", timeout=5)
                    assert not identity.exists()
                original.hosts = {identity.pid: identity}
            while original.connections:
                await asyncio.sleep(0.025)
            await managers._collect_disconnected_conversations()
            assert parent not in managers.conversations
            resolved = session_registry.resolve(identifier, state_root=directory.parent.parent)
            assert resolved.state is session_registry.Resolution.TERMINAL

            async with _mcp_at(_PLUGIN_ROOT, tmp_path, environment, errlog=errlog) as client:
                sent = await client.call_tool("send_message", {"session_id": identifier, "prompt": "再開する"})
                assert not sent.is_error and sent.structured_content is not None, sent.content
                assert len(created) == 2
                assert created[-1][2].resume_calls == [identifier]
                received = re.search(r"MCP send_messageを管理サービスで受信: connection_id=(\S+)", caplog.text)
                assert received
                connection = received[1]
                assert f"MCP send_messageの親会話を確定: connection_id={connection} parent={parent}" in caplog.text
                stderr = diagnostics.read_text(encoding="utf-8")
                assert f"MCP send_messageを標準入力で受信: connection_id={connection}" in stderr
                assert "再開する" not in stderr

                current = ServiceCoordinator._current
                with monkeypatch.context() as failure:

                    def refuse(_self):
                        raise OSError("受付世代を取得できない")

                    failure.setattr(ServiceCoordinator, "_current", refuse)
                    rejected = await client.call_tool("list", {})
                assert rejected.is_error
                assert any(
                    "受付世代を取得できない" in item.text and NEXT_ACTION_PREFIX in item.text
                    for item in rejected.content
                    if item.type == "text"
                )
                assert ServiceCoordinator._current is current
                await client.send_ping()
                shown = await client.call_tool("show", {"session_id": identifier})
                assert not shown.is_error
    finally:
        stop.set()
        await asyncio.wait_for(server, timeout=10)


@pytest.mark.asyncio
async def test_peer_eof_before_first_request(monkeypatch, tmp_path, caplog):
    from multiprocessing import Pipe

    server, caller = Pipe()
    monkeypatch.setattr(service_transport, "authenticate", lambda *_args, **_kwargs: 123)
    caller.close()
    caplog.set_level("INFO")
    state = agents_service._PeerState()
    unused: Any = None
    await agents_service.serve_peer(server, tmp_path, unused, unused, unused, unused, state, unused)
    assert server.closed and not state.pending
    assert "初回要求前" in caplog.text
    assert "接続が失敗" not in caplog.text


@pytest.mark.asyncio
async def test_initialize_cancel_and_required_send_failure(caplog):
    from mcp.types import JSONRPCNotification

    caplog.set_level("INFO")
    tracker = mcp_transport._InitializationLogTracker()
    for identifier in (1, 3):
        tracker.receive(SessionMessage(JSONRPCRequest(jsonrpc="2.0", method="initialize", id=identifier)))
    tracker.receive(
        SessionMessage(JSONRPCNotification(jsonrpc="2.0", method="notifications/cancelled", params={"requestId": 1}))
    )
    output = mcp_transport._InitializationLoggingSendStream(_FailingSend(), tracker)
    with pytest.raises(OSError) as caught:
        await output.send(SessionMessage(JSONRPCResponse(jsonrpc="2.0", id=3, result={})))
    tracker.transport_closed()
    assert "取り消しを受信しました: request_id=1" in caplog.text
    assert "応答の送信に失敗しました: request_id=3" in caplog.text
    assert "未完了" not in caplog.text
    assert tracker.reported(ExceptionGroup("wrapper", [caught.value]))
    assert not tracker.reported(ExceptionGroup("mixed", [caught.value, OSError()]))


@pytest.mark.parametrize("extra", [None, "notifications/initialized", "tools/list", "initialize"])
def test_input_eof_only_discards_locally_answered_initialization(monkeypatch, extra):
    from agent_toolkit._agents_server import service_forward_link
    from agent_toolkit._common import runtime_environment

    bridge = service_forward_link.Forwarder(runtime_environment.CallerContext({}, pathlib.Path.cwd()))
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
    bridge.startup_messages = [(initialize, True)]
    if extra:
        queued = {"jsonrpc": "2.0", "method": extra}
        if extra != "notifications/initialized":
            queued["id"] = 2
        bridge.startup_messages.append((queued, False))
    expected = list(bridge.startup_messages)
    waiting = threading.Event()
    wait_for = bridge.condition.wait_for

    def wait(condition):
        waiting.set()
        return wait_for(condition)

    monkeypatch.setattr(bridge.condition, "wait_for", wait)
    os.close(bridge._stdin)
    bridge._stdin, writer = os.pipe()
    os.close(writer)
    bridge.reader.start()
    try:
        assert waiting.wait(5)
        with bridge.condition:
            assert bridge.startup_messages == (expected if extra else [])
            assert bridge.input_closed is (extra is None)
            assert bridge.failure is None
    finally:
        bridge.close()
        bridge.reader.join(5)
    assert not bridge.reader.is_alive()
