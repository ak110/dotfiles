# 生存判定の呼び出し元を網羅するため、各呼び出し元の内部状態を直接組み立てる。

import argparse
import ast
import asyncio
import contextlib
import ctypes
import io
import json
import os
import pathlib
import socket
import sys
from collections.abc import Awaitable, Callable
from multiprocessing import connection
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.types import CallToolRequestParams, CallToolResult

from agent_toolkit._agents_server import (
    codex_spawn_diagnostics,
    mcp_tools,
    plugin_root,
    runtime_version,
    service,
    service_context,
    service_forward,
    service_io,
    service_owner_lookup,
    service_prune,
    service_rpc,
    service_transport,
    service_wire,
    tool_commands,
    windows_service_transport,
)
from agent_toolkit._agents_server.manager import AgentsServerManager
from agent_toolkit._agents_server.service_claude_io import SdkResource
from agent_toolkit._agents_server.service_coordinator_test import _coordinator
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_projection import ProjectionHub
from agent_toolkit._agents_server.session_errors import ProcessIdentityMismatch
from agent_toolkit._agents_server.state import SessionResumeState
from agent_toolkit._common import delegated_session, runtime_environment, service_distribution, session_registry


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["public_call", "recover_owner"])
@pytest.mark.parametrize(("isolated", "pinned"), [(False, False), (True, False), (False, True)])
async def test_forwarding_checks_management_scope(tmp_path: pathlib.Path, isolated: bool, pinned: bool, operation: str) -> None:
    """pinnedは、旧来の照合規則を使う呼出元が公開済みの配布物を隔離と判定して渡した場合を表す。  pyfltr: allow-comment"""
    home = tmp_path / "home"
    env = {"HOME": str(home), "USERPROFILE": str(home), "XDG_STATE_HOME": str(home), "LOCALAPPDATA": str(home)}
    distribution = tmp_path / "distribution"
    distribution.mkdir()
    env[delegated_session.CALLER_PLUGIN_ROOT_ENV] = str(distribution)
    normal = service_transport.namespace(
        runtime_environment.CallerContext({**env, service_distribution.UPDATE_ENV: "1"}, tmp_path)
    )
    normal.mkdir(parents=True)
    if pinned:
        # pyfltr: allow-comment 公開の前に転送プロセスが起動し、隔離の判定を環境へ固定した状態を作る。
        env[service_distribution.SCOPE_ENV] = cast(str, service_distribution.isolated_scope(normal, distribution))
    if not isolated:
        service_distribution.publish(normal, service_distribution.identity(distribution))
    caller = runtime_environment.CallerContext(env, tmp_path)
    peer = SimpleNamespace(call=AsyncMock())
    start = AsyncMock(return_value=CallToolResult(content=[]))
    recovery = AsyncMock(return_value={"content": []})
    tool = start if operation == "public_call" else recovery
    cleanup = SimpleNamespace(call=None, transfer=None, events=None, acknowledge=None, release=None, discard=None)
    await service._rpc(
        cast(Any, peer),
        service_wire.rpc_request(
            operation,
            {
                "parent": "owner",
                "caller": {"environment": dict(caller.environment), "cwd": str(caller.cwd), "connection_id": "nested"},
                "params": (
                    {"name": "start", "arguments": {"cwd": str(tmp_path)}}
                    if operation == "public_call"
                    else {"name": "stop", "arguments": {"session_id": "child"}}
                ),
            },
        ),
        cast(Any, cleanup),
        cast(Any, None),
        cast(Any, None),
        cast(Any, SimpleNamespace(directory=normal, call_tool=start, recover_owner=recovery)),
    )

    response = peer.call.await_args.args[1]
    if isolated:
        tool.assert_not_awaited()
        assert "異なる管理領域への転送はできません" in response["error"]
        assert str(service_transport.namespace(caller)) in response["error"]
        assert str(normal) in response["error"]
        assert response["category"] == "not_sent"
        assert "同じ領域へ再接続" in response["next_action"]
        assert "mcp__agent-toolkit__reconnect_mcp" in response["next_action"]
        with pytest.raises(service_rpc.RequestNotSentError) as rejected:
            service_rpc._result(response)
        assert rejected.value.next_action == response["next_action"]
    else:
        tool.assert_awaited_once()
        assert "error" not in response


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_state", ["running", "retired", "exited"])
async def test_list_show_and_send_explain_the_same_foreign_management_scope(tmp_path, monkeypatch, owner_state):
    current = tmp_path / "services" / "agents-server"
    foreign = current.with_name("agents-server-isolated-" + "a" * 64)
    registry = GenerationRegistry(foreign)
    (tmp_path / "other").mkdir()
    registry.reserve("other", tmp_path / "other", "2.320.0")
    foreign_process = "12:foreign-start"
    registry.publish("other", endpoint="foreign", process=foreign_process, server_instance="foreign-instance")
    if owner_state == "retired":
        registry.reserve("new", tmp_path / "new", "2.320.1")
        registry.publish("new", endpoint="new", process="13:new-start")
        registry.retire("other", foreign_process)
        assert registry.generations()["other"]["retired"]
    coordinator, session, _backend = _coordinator(current, monkeypatch)
    monkeypatch.setattr(
        service_transport, "process_alive", lambda process: process == foreign_process and owner_state != "exited"
    )
    managers = coordinator.managers
    managers._projections = ProjectionHub("G3", current)
    manager = AgentsServerManager(None)
    managers.conversations["parent"].manager = manager
    resume = SessionResumeState(session.session_id, str(tmp_path), None, None, "codex", status="completed")
    manager.expired_sessions[session.session_id] = resume
    monkeypatch.setattr(manager, "_refresh_resume_state", AsyncMock(return_value=resume))
    monkeypatch.setattr(
        session_registry,
        "resolve",
        lambda *_args, **_kwargs: SimpleNamespace(
            server_instance="foreign-instance",
            recorded_turn_seq=None,
            interrupted_turns=(),
            phase=session_registry.Phase.ENDED,
            resume_info=None,
            handoff_info=None,
        ),
    )
    local_send = AsyncMock(return_value={"delivery": "reply_started", "label": "引継ぎ"})
    monkeypatch.setattr(manager, "send_message", local_send)
    monkeypatch.setattr(mcp_tools, "_SERVICE_MANAGERS", managers)
    monkeypatch.setattr(mcp_tools, "_manager", lambda: manager)

    @contextlib.asynccontextmanager
    async def scope(*_args, **_kwargs):
        yield manager

    monkeypatch.setattr(managers, "scope", scope)
    remote = AsyncMock()
    monkeypatch.setattr(service_rpc, "request", remote)
    home = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    with runtime_environment.bind(runtime_environment.CallerContext(home, tmp_path)):
        listed = await mcp_tools.list_sessions(include_terminated=True)
        shown = await coordinator.call_tool(
            None, CallToolRequestParams(name="show", arguments={"session_id": session.session_id})
        )
        sent = await coordinator.call_tool(
            None,
            CallToolRequestParams(name="send_message", arguments={"session_id": session.session_id, "prompt": "継続"}),
        )
    remote.assert_not_awaited()
    if owner_state != "running":
        assert "operation_unavailable" not in listed["sessions"][0]
        assert not shown.is_error and shown.structured_content is not None
        assert shown.structured_content["status"] == "completed"
        assert not sent.is_error and sent.structured_content is not None
        assert sent.structured_content["delivery"] == "reply_started"
        local_send.assert_awaited_once()
        return
    diagnosis = listed["sessions"][0]["operation_unavailable"]
    assert str(current) in diagnosis["reason"] and str(foreign) in diagnosis["reason"]
    for response in (shown, sent):
        assert response.is_error
        assert diagnosis["reason"] in response.content[0].text
        assert diagnosis["next_action"] in response.content[0].text
    assert "未配送" in sent.content[0].text and "未確定" not in sent.content[0].text
    local_send.assert_not_awaited()


def test_windows_owner_token_selects_distinct_registry_and_pipe(monkeypatch, tmp_path):
    caller = runtime_environment.CallerContext(
        {"USERPROFILE": str(tmp_path), "LOCALAPPDATA": str(tmp_path), "HOME": str(tmp_path)}, tmp_path
    )
    monkeypatch.setattr(service_transport, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(service_distribution, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(service_distribution, "current_process_elevated", lambda: False)
    standard = service_transport.namespace(caller)
    monkeypatch.setattr(service_distribution, "current_process_elevated", lambda: True)
    elevated = service_transport.namespace(caller)
    assert standard.name == "agents-server-standard" and elevated.name == "agents-server-elevated"
    assert standard.parent == elevated.parent
    assert standard.parent.parent == elevated.parent.parent == service_transport.namespace(caller).parent.parent
    assert service_transport.endpoint(standard, "G1") != service_transport.endpoint(elevated, "G1")


@pytest.mark.parametrize("pid,code,missing", [(123, 87, True), (123, 5, False), (0, 87, False)])
def test_windows_process_identity_distinguishes_missing_process_from_api_failure(monkeypatch, pid, code, missing):
    error = OSError("injected OpenProcess failure")
    monkeypatch.setattr(windows_service_transport, "_api", lambda: (SimpleNamespace(OpenProcess=lambda *_: None), None))
    monkeypatch.setattr(
        windows_service_transport, "_windows", SimpleNamespace(WinError=lambda _: error, get_last_error=lambda: code)
    )
    with pytest.raises(ProcessLookupError if missing else OSError) as caught:
        windows_service_transport.process_identity(pid)
    if missing:
        assert caught.value.__cause__ is error
    else:
        assert caught.value is error


@pytest.mark.skipif(sys.platform != "linux", reason="実SO_PEERCREDが必要")
@pytest.mark.parametrize("mismatch", ["account", "process"])
def test_peer_identity_rejects_wrong_account_or_process_before_payload(
    monkeypatch: pytest.MonkeyPatch,
    mismatch: str,
) -> None:
    first, second = socket.socketpair()
    with first, second, connection.Connection(os.dup(first.fileno())) as peer:
        expected = service_transport.process_identity(os.getpid())
        with monkeypatch.context() as changed:
            if mismatch == "account":
                other_uid = os.geteuid() + 1
                changed.setattr(service_transport.os, "geteuid", lambda: other_uid)
            else:
                expected = "different-process-generation"
            with pytest.raises(PermissionError):
                service_transport.authenticate(peer, server=False, expected_process=expected)
        assert (
            service_transport.authenticate(
                peer,
                server=False,
                expected_process=service_transport.process_identity(os.getpid()),
            )
            == os.getpid()
        )
        assert not peer.poll()


def _denied(_pid: int) -> str:
    raise PermissionError(13, "Access is denied", None, 5)


@pytest.mark.parametrize("listed_offset,alive", [(0, True), (1, False), (None, False)])
def test_windows_process_alive_matches_unopenable_process_by_process_list(
    monkeypatch: pytest.MonkeyPatch, listed_offset: int | None, alive: bool
) -> None:
    """開けない同じアカウントの世代をプロセス一覧の作成時刻で生存と判定し、PID再利用の別プロセスと、一覧に無い世代は終了とする。

    2026-11-18、Windowsで非昇格の対話ログオンのtokenからSSHログオンの昇格プロセスを開くと、アクセス拒否（5）になった。
    """
    created = 134_000_000_000_000_000
    monkeypatch.setattr(service_transport, "process_identity", _denied)
    monkeypatch.setattr(service_transport, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        windows_service_transport,
        "_listed_create_time",
        lambda pid: None if listed_offset is None or pid != 4242 else created + listed_offset,
    )
    assert service_transport.process_alive(f"4242:{created}") is alive


def test_windows_process_list_entries_are_read_by_pid() -> None:
    entry_size = ctypes.sizeof(windows_service_transport._SystemProcessInformation)
    entries = [(4, 111), (4242, 222), (99, 333)]
    snapshot = ctypes.create_string_buffer(entry_size * len(entries) + 7)
    for index, (pid, created) in enumerate(entries):
        entry = windows_service_transport._SystemProcessInformation.from_buffer(snapshot, index * entry_size)
        entry.UniqueProcessId, entry.CreateTime = pid, created
        entry.NextEntryOffset = entry_size if index + 1 < len(entries) else 0
    assert windows_service_transport._find_create_time(snapshot, 4242) == 222
    assert windows_service_transport._find_create_time(snapshot, 99) == 333
    assert windows_service_transport._find_create_time(snapshot, 5) is None


def test_windows_process_alive_does_not_report_exit_when_both_queries_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """直接照会も一覧も利用できないときは、照会の失敗を呼出元に返す。"""
    monkeypatch.setattr(service_transport, "process_identity", _denied)
    monkeypatch.setattr(service_transport, "os", SimpleNamespace(name="nt"))
    error = OSError("プロセス一覧の取得に失敗しました")
    monkeypatch.setattr(windows_service_transport, "_listed_create_time", Mock(side_effect=error))

    with pytest.raises(OSError) as caught:
        service_transport.process_alive("4242:134000000000000000")
    assert caught.value is error


@pytest.mark.parametrize("reports_needed", [True, False], ids=["needed", "no-needed"])
@pytest.mark.parametrize("status", [0xC0000004, 0xC0000023], ids=["info-length-mismatch", "buffer-too-small"])
def test_windows_process_list_grows_buffer_until_listing_fits(
    monkeypatch: pytest.MonkeyPatch, status: int, reports_needed: bool
) -> None:
    required = 3 << 20
    sizes: list[int] = []

    def query(_information_class: int, snapshot: Any, size: int, needed: Any) -> int:
        sizes.append(size)
        assert len(sizes) <= 8, f"バッファが広がらない: {sizes}"
        if size < required:
            needed._obj.value = required if reports_needed else 0
            return status - (1 << 32)
        entry = windows_service_transport._SystemProcessInformation.from_buffer(snapshot)
        entry.UniqueProcessId, entry.CreateTime = 4242, 222
        return 0

    monkeypatch.setattr(
        windows_service_transport,
        "_windows",
        SimpleNamespace(WinDLL=lambda _name: SimpleNamespace(NtQuerySystemInformation=query)),
    )
    assert windows_service_transport._listed_create_time(4242) == 222


def test_stdlib_only_forwarding_side_does_not_import_psutil() -> None:
    """標準ライブラリだけで動く転送側が使う生存判定のモジュールは、psutilを読み込まない。

    転送側が別ログオンの昇格世代に当たると、依存環境の外でpsutilを読み込んで失敗した。
    """
    for module in (service_transport, windows_service_transport):
        tree = ast.parse(pathlib.Path(module.__file__ or "").read_text(encoding="utf-8"))
        imported = {
            alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
        } | {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
        assert "psutil" not in imported, module.__name__


# 終了した世代の起動単位。PIDは別アカウントのプロセスが再利用し、照会がアクセス拒否で失敗する。
_REUSED_PID = 4242
_REUSED = f"{_REUSED_PID}:1"


def _deny_reused_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    real = service_transport.process_identity

    def identity(pid: int) -> str:
        if pid == _REUSED_PID:
            # WindowsのOpenProcessがERROR_ACCESS_DENIEDで失敗した場合と同じ例外。
            raise PermissionError(13, "Access is denied", None, 5)
        return real(pid)

    monkeypatch.setattr(service_transport, "process_identity", identity)


async def _publish(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
    coordinator.target.update(endpoint="G3", server_instance="instance-G3")
    monkeypatch.setattr(coordinator.registry, "current", lambda: {"generation": "G0", "epoch": 1, "process": _REUSED})
    accepted = {"generation": coordinator.generation, "epoch": 3}
    monkeypatch.setattr(coordinator.registry, "publish", lambda *_args, **_kwargs: accepted)
    coordinator.projections = cast(Any, SimpleNamespace(activate=AsyncMock(), seed=AsyncMock()))
    request = AsyncMock()
    monkeypatch.setattr(service_rpc, "request", request)
    assert await coordinator.publish() is accepted
    request.assert_not_awaited()


async def _commit(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """確定が届かず、退役を記録しないまま終了した旧世代は、退役を待たずに公開の失敗として返す。"""
    coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
    registry = GenerationRegistry(tmp_path)
    registry.reserve("G0", tmp_path, "1.0.0")
    registry.publish("G0", endpoint="G0", process=_REUSED)
    monkeypatch.setattr(service_rpc, "request", AsyncMock(side_effect=EOFError))
    with pytest.raises(RuntimeError, match="会話移転の確定記録"):
        await coordinator._commit({"generation": "G0", "epoch": 1, "process": _REUSED}, "token")


async def _deferred(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
    monkeypatch.setattr(service_rpc, "request", AsyncMock(side_effect=EOFError))
    previous = {"generation": "G0", "epoch": 1, "process": _REUSED}
    deferred = await coordinator._deferred(previous, "token", TimeoutError("静止できない"))
    assert "生存=False" in str(deferred)
    assert deferred.next_action == "旧世代は終了している。接続し直して公開を再試行する"


def _freezable(coordinator: Any) -> None:
    coordinator.projections = cast(Any, SimpleNamespace(freeze=AsyncMock(), thaw=AsyncMock(), inventory=dict))
    coordinator.registrations = cast(Any, SimpleNamespace(freeze=AsyncMock(), thaw=Mock()))


async def _tick(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
    coordinator._received["received"] = ("transfer", {"process": _REUSED})
    coordinator._incoming["incoming"] = {"source": {"process": _REUSED}}
    await coordinator.tick()
    assert not coordinator._received
    assert not coordinator._incoming


async def _reclaim_unadopted(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for acknowledged in (True, False):
        coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
        coordinator.managers.conversations.clear()
        coordinator._pending_adoptions["expired"] = {
            "parent": "parent",
            "resource": {"identifier": "raw", "origin": {"generation": "G0", "process": _REUSED}},
        }
        release = None if acknowledged else EOFError()
        monkeypatch.setattr(service_rpc, "request", AsyncMock(side_effect=[release, ConnectionRefusedError()]))
        await coordinator.tick()
        assert coordinator.holds_handover() == (not acknowledged)


async def _close_unmoved_client(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """元の世代が終了したか照会を拒まれた移譲済みの資源も、巡回を失敗させずに参照を片付ける。  pyfltr: allow-comment"""
    coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
    coordinator.managers.conversations.clear()
    assert coordinator._runtime is not None
    client = SdkResource(service_io.Resource(coordinator._runtime, "raw", {"generation": "G0", "process": _REUSED}))
    client.pause()
    coordinator._ended["expired"] = (1, None)
    coordinator._ended_sdk_clients["expired"] = client
    monkeypatch.setattr(service_rpc, "request", AsyncMock(return_value=True))
    await coordinator.tick()
    assert "expired" not in coordinator._ended_sdk_clients


async def _foreign_sessions(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """親会話のsession一覧を失敗させず、終了した世代へ照会しない。"""
    coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
    monkeypatch.setattr(coordinator.registry, "generations", lambda: {"G2": {"ready": True}})
    monkeypatch.setattr(service_rpc, "discovery", lambda *_: {"process": _REUSED, "server_instance": "instance-G2"})
    request = AsyncMock()
    monkeypatch.setattr(service_rpc, "request", request)
    assert await coordinator._foreign_sessions("parent", include_terminated=False) == {"sessions": [], "unreachable": []}
    request.assert_not_awaited()


async def _owns(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """所有世代が終了していれば、配送の失敗を返さず自世代の操作（登録簿による所有者喪失の判定）へ渡す。"""
    coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
    manager = coordinator.managers.conversations["parent"].manager

    @contextlib.asynccontextmanager
    async def scope(_params: CallToolRequestParams, **_kwargs):
        yield manager

    async def owner(_identifier: str) -> dict:
        return {"generation": "G0", "process": _REUSED, "server_instance": "instance-G0"}

    monkeypatch.setattr(coordinator.managers, "scope", scope)
    monkeypatch.setattr(coordinator, "_owner", owner)
    monkeypatch.setattr(service_rpc, "request", AsyncMock(side_effect=ConnectionRefusedError("所有世代は終了済み")))
    local = AsyncMock(return_value=CallToolResult(content=[]))
    monkeypatch.setattr(mcp_tools.mcp, "_call_registered_tool", local)
    params = CallToolRequestParams(name="show", arguments={"session_id": "other"})
    with runtime_environment.bind(runtime_environment.CallerContext({}, tmp_path)):
        assert await coordinator.call_tool(None, params) is local.return_value
    local.assert_awaited_once()


async def _generations(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """listの世代一覧を失敗させず、終了した世代を除く。"""
    del monkeypatch
    hub = ProjectionHub("new", tmp_path / "services/agents-server")
    for name, process in (("reused", _REUSED), ("new", service_transport.process_identity(os.getpid()))):
        hub.registry.reserve(name, tmp_path, "1.0.0")
        hub.registry.publish(name, endpoint=name, process=process, server_instance=f"instance-{name}")
    managers = service_context.ServiceManagers(state_root=tmp_path, projections=hub)
    assert [item["generation"] for item in await managers.generations()] == ["new"]


async def _close(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """資源を所有した世代が終了していれば、資源の終了処理を失敗させない。"""
    del tmp_path

    class _Gone:
        origin = {"generation": "G1", "process": _REUSED}

        async def operation(self, *_args: Any, **_kwargs: Any) -> None:
            raise ConnectionRefusedError("所有世代は終了済み")

    async def unexpected(*_args: Any) -> None:
        raise AssertionError("呼ばれない")

    client = service_io.CodexResource(cast(Any, _Gone()), unexpected, unexpected, unexpected)
    monkeypatch.setattr(service_io.psutil, "pid_exists", lambda _pid: False)
    assert not await client.close()


async def _ensure_service(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "services/agents-server"
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: directory)
    monkeypatch.setattr(service_forward, "code_identity", lambda _root, _directory: ("G1", "1.0.0"))
    GenerationRegistry(directory).reserve("G1", tmp_path, "1.0.0")
    (directory / "G1.json").write_text(json.dumps({"generation": "G1", "process": _REUSED}), encoding="utf-8")
    request = AsyncMock()
    monkeypatch.setattr(service_rpc, "request_sync", request)

    class _Launch(Exception):
        pass

    def launch(*_args: Any) -> None:
        raise _Launch

    monkeypatch.setattr(service_forward.plugin_environment, "prepared_python", launch)
    with pytest.raises(_Launch):
        service_forward.ensure_service(runtime_environment.CallerContext({}, tmp_path), tmp_path)
    request.assert_not_called()


async def _supervise(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
    _freezable(coordinator)
    coordinator.managers.conversations.clear()
    await coordinator.prepare("token", {"generation": "G4", "epoch": 4, "process": _REUSED})
    async with coordinator.gate.admit(new_turn=True):
        pass
    coordinator.registrations.thaw.assert_called_once_with("token")


async def _restore(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del monkeypatch
    registry = GenerationRegistry(tmp_path)
    for name, process in (("live", service_transport.process_identity(os.getpid())), ("reused", _REUSED)):
        registry.reserve(name, tmp_path, "1.0.0")
        registry.publish(name, endpoint=name, process=process)
    restored = registry.restore()
    assert restored is not None and restored["generation"] == "live"


def _registry_with_reused(directory: pathlib.Path) -> GenerationRegistry:
    registry = GenerationRegistry(directory)
    for name, process in (("reused", _REUSED), ("live", service_transport.process_identity(os.getpid()))):
        registry.reserve(name, directory, "1.0.0")
        registry.publish(name, endpoint=name, process=process)
    return registry


async def _forget_exited(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del monkeypatch
    registry = _registry_with_reused(tmp_path)
    registry.forget_exited()
    assert "live" in registry.generations()


async def _prune_targets(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_prune, "_unrecorded_processes", lambda _directory, _candidates=None: [])
    assert service_prune._targets(tmp_path, _registry_with_reused(tmp_path)) == []


async def _prune_unrecorded(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    argv = ["python", "agent_toolkit/_agents_server/service.py", str(tmp_path), "reused"]
    process = SimpleNamespace(info={"pid": _REUSED_PID, "cmdline": argv})
    monkeypatch.setattr(service_prune.psutil, "process_iter", lambda _attributes: [process])
    assert service_prune._unrecorded_processes(tmp_path) == []


async def _prune_alive(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del tmp_path, monkeypatch
    service_prune._alive({"generation": "G", "endpoint": "G", "process": _REUSED})  # noqa: SLF001


async def _prune_signal(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del monkeypatch
    _registry_with_reused(tmp_path)
    target: Any = {"generation": "G", "endpoint": "G", "process": _REUSED}
    report = service_prune.PruneReport()
    reason = service_prune._signal(tmp_path, target, victim=None, report=report)  # noqa: SLF001
    assert isinstance(reason, str) and "確かめられない" in reason


async def _conversation_generation(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del monkeypatch
    session_id = "0b4cb3ae-e1cd-43b7-9067-5fc9ed09d8a6"
    status = tmp_path / "agents-server" / session_id / "root.json"
    status.parent.mkdir(parents=True)
    status.write_text(json.dumps({"writer_process": {"pid": _REUSED_PID, "create_time": 1.0}}), encoding="utf-8")
    registry = GenerationRegistry(tmp_path / "services" / "agents-server")
    registry.reserve("reused", tmp_path, "1.0.0")
    registry.publish("reused", endpoint="reused", process=_REUSED)
    assert tool_commands._conversation_generation(registry, {"CLAUDE_CODE_SESSION_ID": session_id}) is None


async def _cli_dispatch(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = GenerationRegistry(tmp_path / "services" / "agents-server")
    registry.reserve("reused", tmp_path, "1.0.0")
    registry.publish("reused", endpoint="reused", process=_REUSED)
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: registry.directory)
    monkeypatch.setattr(service_rpc, "request_sync", Mock(side_effect=service_rpc.RequestNotSentError("受付先は終了済み")))
    arguments = argparse.Namespace(agents_subcommand="start", schema=False, arguments="{}", arguments_file=None)
    assert tool_commands.dispatch(arguments, {}) == 1


async def _publish_service(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "services/agents-server"
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: directory)
    monkeypatch.setattr(service_forward, "code_identity", lambda _root, _directory: ("G1", "1.0.0"))
    GenerationRegistry(directory).reserve("G1", tmp_path, "1.0.0")
    (directory / "G1.json").write_text(json.dumps({"generation": "G1", "process": _REUSED}), encoding="utf-8")
    request = AsyncMock()
    monkeypatch.setattr(service_rpc, "request_sync", request)
    with pytest.raises(RuntimeError, match="生存していないため公開しません"):
        service_forward.publish_service(runtime_environment.CallerContext({}, tmp_path), tmp_path, timeout=5)
    request.assert_not_called()


async def _update_can_use_shared_acceptance(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = GenerationRegistry(tmp_path)
    registry.reserve("G1", tmp_path, "1.0.0")
    registry.publish("G1", endpoint="G1", process=_REUSED)
    request = Mock()
    monkeypatch.setattr(service_rpc, "request_sync", request)
    assert service_forward.update_can_use_shared_acceptance(registry) is (sys.platform != "linux")
    request.assert_not_called()


async def _foreign_owner_scopes(tmp_path: pathlib.Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    current = tmp_path / "agents-server"
    foreign = current.with_name("agents-server-isolated-" + "a" * 64)
    registry = GenerationRegistry(foreign)
    registry.reserve("G0", tmp_path, "1.0.0")
    registry.publish("G0", endpoint="G0", process=_REUSED, server_instance="foreign-owner")
    assert await asyncio.to_thread(service_context._foreign_owner_scopes, current, {"foreign-owner"}) == {}


async def _disconnect(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """現行受付先が終了していれば、切断の転送の失敗を接続の終了処理のエラーにしない。  pyfltr: allow-comment"""
    coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
    current = {"generation": "G0", "epoch": 9, "process": _REUSED}
    monkeypatch.setattr(coordinator.registry, "current", lambda: current)
    monkeypatch.setattr(service_rpc, "request", AsyncMock(side_effect=ConnectionRefusedError("受付先は終了済み")))
    await coordinator.disconnect("conn-1")


async def _record_spawn(_tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(codex_spawn_diagnostics.ENV, "1")
    info = Mock()
    monkeypatch.setattr(codex_spawn_diagnostics._LOG, "info", info)
    observe = codex_spawn_diagnostics.observe("weekly_usage")
    assert observe is not None
    observe(_REUSED_PID)
    info.assert_called_once_with("codex_query_spawn operation=%s child=unavailable pid=%d", "weekly_usage", _REUSED_PID)


async def _record_service_launch(_tmp_path: pathlib.Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    stderr = io.BytesIO()
    process = cast(Any, SimpleNamespace(pid=_REUSED_PID))
    service_forward._record_service_launch(stderr, process, reason="test-start")
    lines = stderr.getvalue().decode().splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("service_launch ")
    assert f"reason=test-start launcher={service_transport.process_identity(os.getpid())}" in lines[0]
    assert f"child={_REUSED_PID}:unknown " in lines[0]


async def _runtime_version(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del monkeypatch
    directory = tmp_path / "agents-server"
    registry = GenerationRegistry(directory)
    registry.reserve("reused", tmp_path, "1.0.0")
    registry.publish("reused", endpoint="reused", process=_REUSED)
    assert registry.current() is not None
    assert runtime_version._observe(directory) == (False, None)


async def _owner_process_ended(_tmp_path: pathlib.Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    assert not service_owner_lookup.process_ended(_REUSED)


async def _can_retire(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
    current = {"generation": "G4", "epoch": coordinator.target["epoch"] + 1, "process": _REUSED}
    monkeypatch.setattr(coordinator, "_current", lambda: current)
    assert not coordinator.can_retire()


DENIED_GENERATION_SCENES: dict[str, Callable[[pathlib.Path, pytest.MonkeyPatch], Awaitable[None]]] = {
    "service_coordinator.ServiceCoordinator.can_retire": _can_retire,
    "codex_spawn_diagnostics.observe.record": _record_spawn,
    "service_acceptance.ServiceAcceptance.publish": _publish,
    "service_acceptance.ServiceAcceptance._commit": _commit,
    "service_acceptance.ServiceAcceptance._deferred": _deferred,
    "service_coordinator.ServiceCoordinator.tick": _tick,
    "service_adoption.ServiceAdoption._reclaim_unadopted": _reclaim_unadopted,
    "service_adoption.ServiceAdoption._close_unmoved_client": _close_unmoved_client,
    "service_session_control.ServiceSessionControl._foreign_sessions": _foreign_sessions,
    "service_session_control.ServiceSessionControl._owns": _owns,
    "service_session_control.ServiceSessionControl.disconnect": _disconnect,
    "service_coordinator.ServiceCoordinator._supervise": _supervise,
    "service_context.ServiceManagers.generations": _generations,
    "service_context._foreign_owner_scopes": _foreign_owner_scopes,
    "service_io.CodexResource._close": _close,
    "service_owner_lookup.process_ended": _owner_process_ended,
    "runtime_version._observe": _runtime_version,
    "service_forward._ensure_service_once": _ensure_service,
    "service_forward._record_service_launch.identity": _record_service_launch,
    "service_forward.publish_service": _publish_service,
    "service_forward.update_can_use_shared_acceptance": _update_can_use_shared_acceptance,
    "service_generations.GenerationRegistry.restore": _restore,
    "service_generations.GenerationRegistry.forget_exited": _forget_exited,
    "service_prune._targets": _prune_targets,
    "service_prune._unrecorded_processes": _prune_unrecorded,
    "service_prune._alive": _prune_alive,
    "service_prune._signal": _prune_signal,
    "tool_commands._conversation_generation": _conversation_generation,
    "tool_commands.dispatch": _cli_dispatch,
}


@pytest.mark.parametrize("caller", sorted(DENIED_GENERATION_SCENES))
@pytest.mark.asyncio
async def test_callers_handle_denied_query_of_reused_pid(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    _deny_reused_pid(monkeypatch)
    await DENIED_GENERATION_SCENES[caller](tmp_path, monkeypatch)


@pytest.mark.parametrize(
    ("rejected", "alive", "expected"),
    [
        (ProcessIdentityMismatch, False, FileNotFoundError),
        (ProcessIdentityMismatch, True, ProcessIdentityMismatch),
        (PermissionError, False, PermissionError),
    ],
)
def test_connect_distinguishes_expired_generation_from_account_denial(
    monkeypatch: pytest.MonkeyPatch, rejected: type[PermissionError], alive: bool, expected: type[OSError]
) -> None:
    monkeypatch.setattr(service_transport.connection, "Client", lambda *args, **kw: contextlib.nullcontext(Mock()))
    monkeypatch.setattr(service_transport, "authenticate", Mock(side_effect=rejected("接続拒否")))
    monkeypatch.setattr(service_transport, "process_alive", lambda _identity: alive)
    with pytest.raises(expected), service_transport.connect("endpoint", "42:1"):
        pytest.fail("操作を実行してはならない")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["start", "send_to_user"])
async def test_missing_service_copy_returns_recovery_steps(tmp_path, monkeypatch, tool):
    coordinator, _session, _backend = _coordinator(tmp_path, monkeypatch)
    missing = tmp_path / "removed-copy"
    monkeypatch.setattr(plugin_root, "SERVER_PLUGIN_ROOT", missing)
    scope = Mock(side_effect=AssertionError("欠落時にツールを実行した"))
    monkeypatch.setattr(coordinator.managers, "scope", scope)

    with runtime_environment.bind(runtime_environment.CallerContext({}, tmp_path)):
        result = await coordinator.call_tool(None, CallToolRequestParams(name=tool, arguments={}))

    assert result.is_error
    message = result.content[0].text
    assert str(missing) in message
    assert "update-dotfiles" in message
    assert "受付世代を切り替え" in message
    scope.assert_not_called()
