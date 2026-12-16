import asyncio
import contextlib
import itertools
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import time
import uuid
from multiprocessing.connection import Connection
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from mcp_types import CLIENT_CAPABILITIES_META_KEY, CLIENT_INFO_META_KEY, PROTOCOL_VERSION_META_KEY

from agent_toolkit._agents_server import (
    retained_results,
    service,
    service_forward,
    service_io,
    service_rpc,
    service_state,
    service_transport,
    state,
    turn_state,
)
from agent_toolkit._agents_server.service_context import ServiceManagers
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._agents_server.service_resources import ResourceBroker
from agent_toolkit._common import (
    agents_generation_index,
    file_lock,
    process_identity,
    process_tree,
    runtime_environment,
    service_alive,
    service_distribution,
    session_registry,
)
from agent_toolkit._testing import service_lifetime


def test_shutdown_guard_keeps_ownership_for_all_orderings_of_three_obligations(tmp_path: pathlib.Path) -> None:
    target = {"generation": "G1", "epoch": 1, "process": service_transport.process_identity(os.getpid())}
    coordinator = ServiceCoordinator(target, tmp_path, ServiceManagers(), Mock(), Mock())
    coordinator.bind_runtime(service_io.Runtime("G1", target, ResourceBroker("G1")))
    moving = Mock()
    obligations: dict[str, dict[str, Any]] = {
        "conversation": coordinator.managers.conversations,
        "move": coordinator._moving,
        "update": coordinator._updates,
    }
    events = tuple((name, acquire) for name in obligations for acquire in (True, False))
    checked = 0
    for order in itertools.permutations(events):
        if any(order.index((name, False)) < order.index((name, True)) for name in obligations):
            continue
        checked += 1
        active: set[str] = set()
        assert coordinator.can_shutdown()
        for name, acquire in order:
            store = obligations[name]
            if acquire:
                active.add(name)
                store[name] = moving
            else:
                active.remove(name)
                del store[name]
            moving.done.return_value = "move" not in active
            assert coordinator.can_shutdown() == (not active), (order, active)
    assert checked == 90


@pytest.mark.asyncio
@pytest.mark.parametrize("publish_first", [False, True])
@pytest.mark.parametrize("stop_before_transfer", [False, True])
async def test_service_shutdown_waits_for_transferred_resource(
    tmp_path: pathlib.Path, publish_first: bool, stop_before_transfer: bool
) -> None:
    directory = tmp_path / "state" / "services" / "agents-server"
    registry = GenerationRegistry(directory)
    registry.reserve("G1", tmp_path, "1.0.0")
    shutdown = asyncio.Event()
    force_stop = asyncio.Event()
    broker = ResourceBroker("G1")
    closed = AsyncMock()
    resource = broker.register({"close": closed, "read": AsyncMock(return_value="retained")})
    serving = asyncio.create_task(service.run(directory, "G1", shutdown_requested=shutdown, stop=force_stop, resources=broker))
    try:
        async with asyncio.timeout(12):
            ready = directory / "G1.json"
            while not ready.exists():
                assert not serving.done()
                await asyncio.sleep(0.01)
            target = json.loads(ready.read_text(encoding="utf-8"))
            if publish_first:
                assert (await service_rpc.request(target, "publish", {}))["generation"] == "G1"
            if stop_before_transfer:
                shutdown.set()
            assert await service_rpc.request(
                target, "transfer", {"resource_id": resource, "expected_owner": "G1", "new_owner": "G2"}
            )
            if not stop_before_transfer:
                shutdown.set()
            if not publish_first:
                assert (await service_rpc.request(target, "publish", {}))["generation"] == "G1"
            await asyncio.sleep(0.6)
            assert not serving.done()
            assert (
                await service_rpc.request(
                    target, "call", {"resource_id": resource, "owner_generation": "G2", "operation": "read", "arguments": {}}
                )
                == "retained"
            )
            closed.assert_not_called()
            await service_rpc.request(target, "release", {"resource_id": resource, "owner_generation": "G2"})
            await serving
            closed.assert_awaited_once()
    finally:
        force_stop.set()
        await asyncio.gather(serving, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["abandoned", "deferred", "published"])
async def test_unpublished_candidate_expiry_respects_explicit_deferral(tmp_path: pathlib.Path, mode: str) -> None:
    directory = tmp_path / "state" / "services" / "agents-server"
    registry = GenerationRegistry(directory)
    registry.reserve("G1", tmp_path, "1.0.0")
    force_stop = asyncio.Event()
    serving = asyncio.create_task(
        service.run(directory, "G1", stop=force_stop, unpublished_grace=None if mode == "deferred" else 0.75)
    )
    try:
        if mode != "abandoned":
            ready = directory / "G1.json"
            while not ready.exists():
                assert not serving.done()
                await asyncio.sleep(0.01)
            target = json.loads(ready.read_text(encoding="utf-8"))
            if mode == "published":
                assert (await service_rpc.request(target, "publish", {}))["generation"] == "G1"
            await asyncio.sleep(1.1)
            assert await service_rpc.request(target, "ping", {}) == {"generation": "G1"}
        else:
            await serving
        assert (registry.current() is not None) == (mode == "published")
    finally:
        force_stop.set()
        await asyncio.gather(serving, return_exceptions=True)


def _launchable_source(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, setup: str = ""
) -> tuple[pathlib.Path, pathlib.Path, list[subprocess.Popen[Any]]]:
    source = tmp_path / "source"
    retained = tmp_path / "retained" / source.name
    retained.mkdir(parents=True)
    (retained.parent / ".agent-toolkit-plugin-root.json").write_text(
        json.dumps({"source": str(source), "root_name": source.name}), encoding="utf-8"
    )
    package = source / "agent_toolkit"
    (package / "_agents_server").mkdir(parents=True)
    (package / "_agents_server" / "service.py").touch()
    (package / "agents_server_mcp.py").touch()
    launch_script = source / "scripts" / "launch.py"
    launch_script.parent.mkdir()
    code = pathlib.Path(service.__file__).resolve().parents[2]
    launch_script.write_text(
        f"import sys\nsys.path.insert(0, {str(code)!r})\n"
        "from agent_toolkit._agents_server import service\n"
        f"service.__file__ = {str(retained / 'agent_toolkit' / '_agents_server' / 'service.py')!r}\n"
        "service._IDLE_SECONDS = 1.0\n"
        "service.service_transport._ACCEPT_TIMEOUT_MS = 100\n"
        f"{setup}\n"
        "sys.argv = [sys.argv[0], *sys.argv[-2:]]\n"
        "raise SystemExit(service.main())\n",
        encoding="utf-8",
    )
    shutil.copytree(source, retained, dirs_exist_ok=True)
    monkeypatch.setattr(service_forward, "code_identity", lambda *_args: ("G1", "1.0.0"))
    monkeypatch.setattr(service_forward.plugin_environment, "prepared_python", lambda *_args: None)
    processes: list[subprocess.Popen[Any]] = []
    launch = service_forward._launch_service

    def record_launch(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        process = launch(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(service_forward, "_launch_service", record_launch)
    return source, retained, processes


def _idle_caller(
    tmp_path: pathlib.Path, *, isolated: bool
) -> tuple[pathlib.Path, dict[str, str], runtime_environment.CallerContext, pathlib.Path]:
    state_root = tmp_path / "state"
    environment = {**os.environ, "XDG_STATE_HOME": str(state_root), "LOCALAPPDATA": str(state_root)}
    if isolated:
        environment[service_distribution.SCOPE_ENV] = "idle-test"
    else:
        environment[service_distribution.UPDATE_ENV] = "1"
        environment.pop(service_distribution.SCOPE_ENV, None)
    environment.pop(service_forward.DEFER_PUBLISH_ENV, None)
    caller = runtime_environment.CallerContext(environment, tmp_path, connection_id="idle-test")
    return state_root, environment, caller, service_transport.namespace(caller)


def _initialize_mcp(peer: Connection, name: str) -> None:
    service_transport.send(
        peer,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": name, "version": "1"},
            },
        },
    )
    assert peer.poll(5)
    response = service_transport.receive(peer)
    assert response["id"] == 1 and "result" in response
    service_transport.send(peer, {"jsonrpc": "2.0", "method": "notifications/initialized"})


@pytest.mark.timeout(30)
def test_duplicate_start_keeps_published_owner_and_existing_mcp_connection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root, environment, caller, directory = _idle_caller(tmp_path, isolated=True)
    source, _retained, _processes = _launchable_source(tmp_path, monkeypatch)
    registry = GenerationRegistry(directory)
    with service_lifetime.guard(state_root):
        owner = service_forward.ensure_service(caller, source)
        ready = directory / f"{owner['generation']}.json"
        before = ready.read_bytes()
        with service_transport.connect(owner["endpoint"], owner["process"]) as peer:
            service_transport.send(
                peer, {"environment": environment, "cwd": str(tmp_path), "connection_id": caller.connection_id}
            )
            assert peer.poll(5) and service_transport.receive(peer) == {"ready": True, "protocol": 1}
            _initialize_mcp(peer, "owner-test")
            alternate = service_transport.endpoint(directory, f"{owner['generation']}-alternate")
            monkeypatch.setattr(service_transport, "endpoint", lambda *_: alternate)

            async def attempt_start() -> None:
                await service.run(directory, owner["generation"])

            with pytest.raises(ValueError, match="同じ世代の管理サービスが既に稼働"):
                asyncio.run(attempt_start())

            assert ready.read_bytes() == before
            current = registry.current()
            assert current is not None and current["process"] == owner["process"]
            service_transport.send(peer, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            assert peer.poll(5)
            result = service_transport.receive(peer)
            assert result["id"] == 2 and result["result"]["tools"]


@pytest.mark.timeout(30)
def test_displaced_service_closes_new_handshakes_but_keeps_accepted_connection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_root, environment, caller, directory = _idle_caller(tmp_path, isolated=True)
    source, _retained, processes = _launchable_source(tmp_path, monkeypatch)
    with service_lifetime.guard(state_root):
        owner = service_forward.ensure_service(caller, source)
        address, process = owner["endpoint"], owner["process"]
        with service_transport.connect(address, process) as accepted:
            hello = {"environment": environment, "cwd": str(tmp_path), "connection_id": caller.connection_id}
            service_transport.send(accepted, hello)
            assert accepted.poll(5) and service_transport.receive(accepted) == {"ready": True, "protocol": 1}

            # pyfltr: allow-comment 旧版の重複起動が記録を書き換えて終了した後の状態を、隔離した索引に用意する。
            with agents_generation_index.locked_index(directory) as data:
                entry = data["generations"][owner["generation"]]
                entry.update(process="ended-duplicate", ready=False, retired=True)
                (directory / f"{owner['generation']}.json").unlink()

            with service_transport.connect(address, process) as newcomer:
                service_transport.send(newcomer, {**hello, "connection_id": "newcomer"})
                assert newcomer.poll(5)
                with pytest.raises(EOFError):
                    service_transport.receive(newcomer)
            assert service_rpc.request_sync(owner, "ping", {}, timeout=5) == {"generation": owner["generation"]}
            _initialize_mcp(accepted, "retained-owner-test")
            service_transport.send(
                accepted,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "start", "arguments": {}}},
            )
            assert accepted.poll(5)
            reply = service_transport.receive(accepted)
            assert reply["id"] == 2 and reply["result"]["isError"]
            assert "新しい委譲を起動していません" in reply["result"]["content"][0]["text"]
        assert processes[0].wait(timeout=6) == 0
        assert GenerationRegistry(directory).generations()[owner["generation"]]["process"] == "ended-duplicate"


@pytest.mark.timeout(30)
@pytest.mark.parametrize("isolated", [False, True], ids=["shared", "isolated"])
def test_idle_service_exits_and_next_mcp_restarts_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, isolated: bool
) -> None:
    state_root, environment, caller, directory = _idle_caller(tmp_path, isolated=isolated)
    source, retained, processes = _launchable_source(tmp_path, monkeypatch)
    with service_lifetime.guard(state_root):
        first = service_forward.ensure_service(caller, source)
        assert pathlib.Path(first["root"]) == retained
        with service_transport.connect(first["endpoint"], first["process"]) as peer:
            service_transport.send(
                peer, {"environment": environment, "cwd": str(tmp_path), "connection_id": caller.connection_id}
            )
            assert peer.poll(5) and service_transport.receive(peer) == {"ready": True, "protocol": 1}
            _initialize_mcp(peer, "idle-test")
            with pytest.raises(subprocess.TimeoutExpired):
                processes[0].wait(timeout=1.5)
            service_transport.send(peer, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
            assert peer.poll(5) and service_transport.receive(peer) == {"jsonrpc": "2.0", "id": 2, "result": {}}
        if isolated:
            with pytest.raises(subprocess.TimeoutExpired):
                processes[0].wait(timeout=0.5)
        else:
            with pytest.raises(subprocess.TimeoutExpired):
                processes[0].wait(timeout=2)
            with (directory / "startup.lock").open("a+", encoding="utf-8") as startup:
                file_lock.acquire_lock(startup)
                service_distribution.publish(directory, service_distribution.identity(source))
                current = GenerationRegistry(directory).current()
                assert current is not None and pathlib.Path(current["root"]) == retained
        assert processes[0].wait(timeout=6) == 0
        assert not (directory / "G1.json").exists()
        current = GenerationRegistry(directory).current()
        assert current is not None and not current["ready"] and pathlib.Path(current["root"]) == source
        shutil.rmtree(retained)

        shutil.copytree(source, retained)
        second = service_forward.ensure_service(caller, source)
        assert second["generation"] == first["generation"] and second["process"] != first["process"]
        assert service_rpc.request_sync(second, "ping", {}, timeout=5) == {"generation": "G1"}
        assert processes[1].wait(timeout=6) == 0


# pyfltr: allow-comment 終了済みの委譲の結果だけを保持する会話を、実際の委譲を起動せずに作る。
_EXPIRED_CONVERSATION = """
from agent_toolkit._agents_server import service_context, state_resume
_create = service_context.ServiceManagers._create_conversation
async def _create_with_expired(self, identifier, *args, **kwargs):
    conversation = await _create(self, identifier, *args, **kwargs)
    conversation.manager.expired_sessions["expired-child"] = state_resume.SessionResumeState(
        "expired-child", conversation.caller.cwd.as_posix(), None, None, "claude"
    )
    return conversation
service_context.ServiceManagers._create_conversation = _create_with_expired
"""

# pyfltr: allow-comment ネイティブ版Claude Codeのように、実行ファイル名と異なるプロセス名`claude`で動くホストCLIを再現する。
_HOST = "import subprocess, sys\nraise SystemExit(subprocess.run(sys.argv[1:], check=False).returncode)\n"

_CLIENT = """
import json, os, pathlib, sys
from agent_toolkit._agents_server import service_transport
spec = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
environment = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
with service_transport.connect(spec["endpoint"], spec["process"]) as peer:
    service_transport.send(
        peer, {"environment": environment, "cwd": spec["cwd"], "connection_id": "retained-host"}
    )
    assert peer.poll(10) and service_transport.receive(peer) == {"ready": True, "protocol": 1}
    service_transport.send(peer, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": spec["initialize"]})
    assert peer.poll(10) and service_transport.receive(peer)["id"] == 1
    service_transport.send(peer, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    service_transport.send(
        peer, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list", "arguments": {}}}
    )
    assert peer.poll(30)
    reply = service_transport.receive(peer)
    assert reply["id"] == 2 and "result" in reply, reply
"""


@pytest.mark.timeout(30)
@pytest.mark.parametrize(
    ("isolated", "published", "exits"),
    [(False, True, True), (True, False, True), (False, False, False)],
    ids=["shared-published", "isolated", "shared-unpublished"],
)
def test_idle_service_exits_after_source_distribution_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, isolated: bool, published: bool, exits: bool
) -> None:
    """複製元の配布物が更新されて複製と一致しなくても、接続が無ければアイドル終了する。  pyfltr: allow-comment

    標準名前空間では、公開承認前の複製元を次回の起動先にしない保護が一致の判定と別に残る。
    """
    state_root, environment, caller, directory = _idle_caller(tmp_path, isolated=isolated)
    source, retained, processes = _launchable_source(tmp_path, monkeypatch)
    with service_lifetime.guard(state_root):
        first = service_forward.ensure_service(caller, source)
        assert pathlib.Path(first["root"]) == retained
        (source / "agent_toolkit" / "updated.py").write_text("VALUE = 2\n", encoding="utf-8")
        assert service_distribution.identity(retained) != service_distribution.identity(source)
        if published:
            with (directory / "startup.lock").open("a+", encoding="utf-8") as startup:
                file_lock.acquire_lock(startup)
                service_distribution.publish(directory, service_distribution.identity(source))
        if exits:
            assert processes[0].wait(timeout=8) == 0
            assert not (directory / "G1.json").exists()
            current = GenerationRegistry(directory).current()
            assert current is not None and not current["ready"] and pathlib.Path(current["root"]) == source
            shutil.rmtree(retained)
            shutil.copytree(source, retained)
            second = service_forward.ensure_service(caller, source)
            assert second["process"] != first["process"]
            assert service_rpc.request_sync(second, "ping", {}, timeout=5) == {"generation": "G1"}
            assert processes[1].wait(timeout=8) == 0
        else:
            with pytest.raises(subprocess.TimeoutExpired):
                processes[0].wait(timeout=4)
            current = GenerationRegistry(directory).current()
            assert current is not None and current["ready"] and pathlib.Path(current["root"]) == retained
        shutil.rmtree(retained)


@pytest.mark.parametrize("dependent", [True, False], ids=["dependent", "no-dependent"])
def test_idle_exit_waits_for_dependent_generation_even_if_source_changed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, dependent: bool
) -> None:
    """複製元と一致しなくても、依存する世代がある間はアイドル終了しない。  pyfltr: allow-comment"""
    source, retained, _processes = _launchable_source(tmp_path, monkeypatch)
    (source / "agent_toolkit" / "updated.py").write_text("VALUE = 2\n", encoding="utf-8")
    directory = tmp_path / "services" / "agents-server-isolated-test"
    directory.mkdir(parents=True)
    current = {"generation": "G1", "epoch": 1, "process": "1:own", "root": str(retained)}
    registry = Mock()
    registry.current.return_value = current
    coordinator = Mock(directory=directory, generation="G1", target={"process": "1:own"}, registry=registry)
    coordinator.has_dependent_generation.return_value = dependent
    with contextlib.ExitStack() as cleanup:
        assert service._lock_idle_exit(coordinator, cleanup) is not dependent
    if dependent:
        registry.withdraw_idle.assert_not_called()
    else:
        registry.withdraw_idle.assert_called_once_with(current, source.resolve())


@pytest.mark.timeout(30)
@pytest.mark.skipif(os.name == "nt", reason="POSIXの管理サービスにSIGTERMを送る")
def test_isolated_service_without_connections_exits_on_sigterm(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """接続の無い隔離名前空間のサービスは、アイドル終了を待たずにSIGTERMで終了する。  pyfltr: allow-comment

    2026-11-30に隔離名前空間のサービスがSIGTERMの後も残った観測の確認。
    """
    state_root, _environment, caller, directory = _idle_caller(tmp_path, isolated=True)
    assert "-isolated-" in directory.name
    _source, _retained, processes = _launchable_source(tmp_path, monkeypatch, setup="service._IDLE_SECONDS = 3600.0")
    with service_lifetime.guard(state_root):
        first = service_forward.ensure_service(caller, _source)
        assert service_rpc.request_sync(first, "ping", {}, timeout=5) == {"generation": "G1"}
        with pytest.raises(subprocess.TimeoutExpired):
            processes[0].wait(timeout=1.5)
        processes[0].send_signal(signal.SIGTERM)
        assert processes[0].wait(timeout=15) == 0


def _host_environment(state_root: pathlib.Path, scope: str) -> dict[str, str]:
    return {
        **{name: value for name, value in os.environ.items() if name in {"PATH", "HOME", "TMPDIR", "LANG"}},
        "XDG_STATE_HOME": str(state_root),
        service_distribution.SCOPE_ENV: scope,
        "CLAUDE_CODE_SESSION_ID": str(uuid.uuid4()),
    }


def _host_cli(
    tmp_path: pathlib.Path, host_script: str, client_script: str, target: dict, environment: dict[str, str], **options: object
) -> tuple[list[str], dict[str, str]]:
    """`claude`という名前のホストCLIから管理サービスへ接続するクライアントの起動引数と環境を返す。  pyfltr: allow-comment"""
    host = tmp_path / "bin" / "claude"
    host.parent.mkdir()
    host.symlink_to(sys.executable)
    client = tmp_path / "client.py"
    client.write_text(client_script, encoding="utf-8")
    spec = {
        "endpoint": target["endpoint"],
        "process": target["process"],
        "cwd": str(tmp_path),
        "initialize": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "host-cli-test", "version": "1"},
        },
        **options,
    }
    # 環境変数の値がプロセス一覧へ出ないよう、引数にはファイルの所在だけを渡す。  pyfltr: allow-comment
    spec_file = tmp_path / "client.json"
    spec_file.write_text(json.dumps(spec), encoding="utf-8")
    code = pathlib.Path(service.__file__).resolve().parents[2]
    return [str(host), "-c", host_script, sys.executable, str(client), str(spec_file)], {
        **environment,
        "PYTHONPATH": str(code),
    }


@pytest.mark.skipif(os.name == "nt", reason="実行ファイル名とプロセス名が異なるホストCLIはシンボリックリンクで再現する")
def test_idle_service_exits_after_host_cli_of_retained_conversation_exits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-12-01、終了済みの委譲だけを保持する会話が残り、隔離名前空間の管理サービスが利用後3時間以上終了しなかった。

    ネイティブ版Claude Codeは実行ファイル名が版番号のため、ホストCLIを観測できず、会話の回収条件
    （ホストCLIの終了）が成立しなかった。 pyfltr: allow-comment
    """
    state_root = tmp_path / "state"
    environment = _host_environment(state_root, "idle-test")
    caller = runtime_environment.CallerContext(environment, tmp_path, connection_id="idle-test")
    source, _retained, processes = _launchable_source(tmp_path, monkeypatch, setup=_EXPIRED_CONVERSATION)
    with service_lifetime.guard(state_root):
        target = service_forward.ensure_service(caller, source)
        command, client_environment = _host_cli(tmp_path, _HOST, _CLIENT, target, environment)
        completed = subprocess.run(command, env=client_environment, check=False, timeout=60)
        assert completed.returncode == 0
        assert processes[0].wait(timeout=15) == 0


# pyfltr: allow-comment 完了か`stop`済みの担当を持つ会話と、その担当のCLIに当たる子プロセスを資源として作る。
_FINISHED_DELEGATE = """
import asyncio, os, pathlib, subprocess, sys, types
from agent_toolkit._agents_server import codex, service_context, state, state_resume, turn_state
_create = service_context.ServiceManagers._create_conversation
async def _create_with_finished(self, identifier, *args, **kwargs):
    conversation = await _create(self, identifier, *args, **kwargs)
    cwd = conversation.caller.cwd.as_posix()
    if os.environ["TEST_DELEGATE_CASE"] == "stopped":
        conversation.manager.stopped_sessions["finished-child"] = state_resume.SessionResumeState(
            "finished-child", cwd, None, None, "claude"
        )
    else:
        conversation.manager.sessions["finished-child"] = state.SessionState(
            "finished-child", cwd, publish_registry=False, status="completed", turn_end=turn_state.TurnEnd.COMPLETED,
            finalized_at="2026-12-15T00:00:00Z",
        )
    cli = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"], stdin=subprocess.DEVNULL)

    async def close():
        cli.terminate()
        await asyncio.to_thread(cli.wait, 10)

    coordinator = self.before_controls.__self__
    broker = coordinator._runtime.broker
    resource = broker.register({"close": close})

    async def release():
        await broker.reclaim(resource, broker.owner_identity)
        return []

    client = types.SimpleNamespace(resource=types.SimpleNamespace(identifier=resource), close=release)
    # pyfltr: allow-comment Codexの接続は会話のbackendに、ClaudeのSDKの接続は調整役に、turnの終了後も残る。
    if os.environ["TEST_DELEGATE_CASE"] == "completed-codex":
        backend = conversation.manager._backends["codex"] = codex.AppServerManager(conversation.manager.sessions)
        backend._clients["finished-child"] = client
    else:
        coordinator._ended_sdk_clients["finished-child"] = client
    pathlib.Path(os.environ["TEST_DELEGATE_CLI_PID"]).write_text(str(cli.pid), encoding="utf-8")
    return conversation
service_context.ServiceManagers._create_conversation = _create_with_finished
"""

# pyfltr: allow-comment 一覧の応答を受けた後、`hold`なら別の接続を保ち、接続がそろった印を書いてから待つ。
_HOLDING_CLIENT = (
    _CLIENT
    + """
if spec["hold"]:
    with service_transport.connect(spec["endpoint"], spec["process"]) as held:
        service_transport.send(held, {"environment": environment, "cwd": spec["cwd"], "connection_id": "held-host"})
        assert held.poll(10) and service_transport.receive(held) == {"ready": True, "protocol": 1}
        service_transport.send(held, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": spec["initialize"]})
        assert held.poll(10) and service_transport.receive(held)["id"] == 1
        service_transport.send(held, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        pathlib.Path(spec["ready"]).touch()
        try:  # 管理サービスの終了（接続の切断）まで接続を保つ
            while True:
                service_transport.receive(held)
        except (EOFError, OSError):
            pass
pathlib.Path(spec["ready"]).touch()
"""
)


@pytest.mark.timeout(60)
@pytest.mark.skipif(os.name == "nt", reason="ホストCLIをシンボリックリンクで再現し、POSIXのSIGTERMを送る")
@pytest.mark.parametrize(
    ("case", "hold"), [("completed", False), ("completed", True), ("completed-codex", True), ("stopped", True)]
)
def test_service_with_finished_delegate_exits_on_sigterm_while_caller_lives(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str, hold: bool
) -> None:
    """2026-12-15、隔離した管理サービスが、担当をstopした後のSIGTERMで40秒以上終了せず、担当のCLIも残った。

    呼出元のCLIが動き続ける間は会話が回収されず、終了要求が会話と担当のCLIの資源の保持で待ち続けた。
    完了・stop済みの担当だけを持つ会話とその資源は終了を妨げず、担当のCLIも止めて10秒以内に終わる。 pyfltr: allow-comment
    """
    state_root = tmp_path / "state"
    cli_pid = tmp_path / "delegate-cli.pid"
    environment = _host_environment(state_root, "shutdown-test") | {
        "TEST_DELEGATE_CLI_PID": str(cli_pid),
        "TEST_DELEGATE_CASE": case,
    }
    monkeypatch.setenv("TEST_DELEGATE_CLI_PID", str(cli_pid))
    monkeypatch.setenv("TEST_DELEGATE_CASE", case)
    caller = runtime_environment.CallerContext(environment, tmp_path, connection_id="shutdown-test")
    source, _retained, processes = _launchable_source(
        tmp_path, monkeypatch, setup="service._IDLE_SECONDS = 3600.0\n" + _FINISHED_DELEGATE
    )
    # pyfltr: allow-comment ホストCLIは接続の後も生存し、会話の回収条件（ホストの終了）を満たさない。
    lingering_host = "import subprocess, sys\nsubprocess.run(sys.argv[1:], check=True)\nsys.stdin.read()\n"
    with service_lifetime.guard(state_root):
        target = service_forward.ensure_service(caller, source)
        command, client_environment = _host_cli(
            tmp_path, lingering_host, _HOLDING_CLIENT, target, environment, hold=hold, ready=str(tmp_path / "caller-ready")
        )
        with subprocess.Popen(command, env=client_environment, stdin=subprocess.PIPE) as caller_cli:
            try:
                deadline = time.monotonic() + 30
                while not cli_pid.exists() or not (tmp_path / "caller-ready").exists():
                    assert caller_cli.poll() is None, "呼出元のホストCLIが先に終了した"
                    assert time.monotonic() < deadline, "終了した担当を持つ会話が作られない"
                    time.sleep(0.05)
                delegate_cli = process_identity.ProcessIdentity.of(int(cli_pid.read_text(encoding="utf-8")))
                assert delegate_cli is not None
                processes[0].send_signal(signal.SIGTERM)
                assert processes[0].wait(timeout=10) == 0
                assert not delegate_cli.exists()
            finally:
                caller_cli.kill()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["origin-alive", "executor-alive", "uncollected", "consumed", "delivered"])
async def test_adoption_without_conversation_keeps_only_outstanding_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    identity = service_transport.process_identity(os.getpid())
    target = {"generation": "G1", "epoch": 1, "process": identity}
    directory = tmp_path / "services" / "agents-server"
    coordinator = ServiceCoordinator(target, directory, ServiceManagers(), Mock(), Mock())
    coordinator.bind_runtime(service_io.Runtime("G1", target, ResourceBroker("G1")))
    session = state.SessionState(
        "child-session",
        str(tmp_path),
        publish_registry=False,
        status="completed",
        turn_end=turn_state.TurnEnd.COMPLETED,
        finalized_at="2026-11-28T00:00:00Z",
        result_delivered=case == "delivered",
    )
    if case == "executor-alive":
        session.executor_process = process_identity.ProcessIdentity.of(os.getpid())
        assert session.executor_process is not None
    dead = f"{os.getpid()}:0"
    coordinator._pending_adoptions[session.session_id] = {
        "parent": "parent",
        "session": await service_state.snapshot(session),
        "resource": {
            "identifier": "raw",
            "origin": {
                "generation": "G0",
                "process": identity if case == "origin-alive" else dead,
                "endpoint": "unused",
            },
        },
    }
    monkeypatch.setattr(
        session_registry,
        "resolve",
        lambda *_args, **_kwargs: session_registry.SessionResolution(
            session_registry.Resolution.RELEASED, owner_root_session_id="root"
        ),
    )
    monkeypatch.setattr(retained_results, "result_state", lambda *_args: "consumed" if case == "consumed" else "published")
    rpc = AsyncMock(side_effect=ConnectionRefusedError)
    monkeypatch.setattr(service_rpc, "request", rpc)
    assert not coordinator.can_shutdown()
    await coordinator.tick()
    assert coordinator.can_shutdown() == (case in {"consumed", "delivered"})
    assert rpc.await_count == (2 if case == "origin-alive" else 0)


@pytest.mark.asyncio
async def test_shutdown_request_cancels_stuck_preparation_and_ignores_unresponsive_connection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """終了要求で、受理済みturnを待つ更新の準備を取り消し、手順の途中で止まった接続が残っても終了する。  pyfltr: allow-comment

    2026-11-29の旧世代2.320.0はSIGTERMの後も終了せず、SIGKILLまで受付を抱えた。
    修正前は準備中の更新と接続の残存がそれぞれ終了条件を塞ぎ、どちらも解く主体が無かった。
    """
    from agent_toolkit._agents_server import mcp_tools, service_coordinator

    monkeypatch.setattr(service_coordinator, "_PUBLISHER_PROBE_SECONDS", 0.01)
    directory = tmp_path / "state" / "services" / "agents-server"
    GenerationRegistry(directory).reserve("G1", tmp_path, "1.0.0")
    shutdown = asyncio.Event()
    force_stop = asyncio.Event()
    serving = asyncio.create_task(service.run(directory, "G1", shutdown_requested=shutdown, stop=force_stop))
    release = asyncio.Event()
    holder = None
    try:
        async with asyncio.timeout(15):
            ready = directory / "G1.json"
            while not ready.exists():
                assert not serving.done()
                await asyncio.sleep(0.01)
            target = json.loads(ready.read_text(encoding="utf-8"))
            managers = mcp_tools._SERVICE_MANAGERS
            assert managers is not None and managers.before_controls is not None
            coordinator: Any = cast(Any, managers.before_controls).__self__
            entered = asyncio.Event()

            async def hold() -> None:
                async with coordinator.gate.admit(new_turn=True, session_id="held"):
                    entered.set()
                    await release.wait()

            holder = asyncio.create_task(hold())
            await entered.wait()
            publisher = {"generation": "G2", "epoch": 2, "process": service_transport.process_identity(os.getpid())}
            preparing = asyncio.create_task(
                service_rpc.request(target, "prepare_update", {"token": "token", "target": publisher})
            )
            while not coordinator._updates:
                await asyncio.sleep(0.01)
            with service_transport.connect(target["endpoint"], target["process"]):
                await asyncio.sleep(0.6)
                assert not serving.done() and not preparing.done()
                shutdown.set()
                with pytest.raises(RuntimeError, match="終了要求"):
                    await preparing
                await serving
    finally:
        release.set()
        force_stop.set()
        await asyncio.gather(serving, return_exceptions=True)
        if holder is not None:
            await asyncio.gather(holder, return_exceptions=True)


# pyfltr: allow-comment 終了要求を受けた世代は接続口と転送プロセスとの接続を閉じた後も、gateファイルが消えるまで生存する。
_GATED_SHUTDOWN = """
import asyncio, os, pathlib
_gate = pathlib.Path({gate!r})
_close = service.ProjectionHub.close
async def _gated_close(self):
    if _gate.exists():
        (_gate.parent / f"closed-{{os.getpid()}}").touch()
        while _gate.exists():
            await asyncio.sleep(0.02)
    return await _close(self)
service.ProjectionHub.close = _gated_close
service._IDLE_SECONDS = 3600.0
"""

# pyfltr: allow-comment MCPの転送プロセス。配布物の識別と起動経路は_launchable_sourceと同じ置換を当てる。
_FORWARDER = """
import contextlib, pathlib, sys, time
from agent_toolkit._agents_server import service_forward, service_forward_link, service_transport
service_forward.code_identity = lambda *_args: ("G1", "1.0.0")
service_forward.plugin_environment.prepared_python = lambda *_args: None
service_forward_link.StartupDiscovery.start = lambda _self: False
_connect = service_transport.connect
_visible = service_transport.process_visible
_markers = pathlib.Path(sys.argv[2]).parent
_refused_process = None
@contextlib.contextmanager
def trace_connect(endpoint, expected_process):
    global _refused_process
    try:
        with _connect(endpoint, expected_process) as peer:
            yield peer
    except (FileNotFoundError, ConnectionRefusedError):
        pathlib.Path(sys.argv[2]).touch()
        _refused_process = expected_process
        raise
service_transport.connect = trace_connect
_attach = service_forward_link.Forwarder.attach
def trace_attach(self, peer):
    attached = _attach(self, peer)
    if attached and len(sys.argv) == 4:
        with pathlib.Path(sys.argv[3]).open("a", encoding="utf-8") as markers:
            markers.write("attached")
    return attached
service_forward_link.Forwarder.attach = trace_attach
if len(sys.argv) == 4:
    def exit_after_visible(identity):
        visible = _visible(identity)
        if visible and identity == _refused_process and (_markers / "gate").exists():
            (_markers / "visible").write_text(str(identity), encoding="utf-8")
            deadline = time.monotonic() + 15
            while not (_markers / "reaped").exists():
                assert time.monotonic() < deadline, "G2の終了を待てなかった"
                time.sleep(0.02)
        return visible
    service_transport.process_visible = exit_after_visible
raise SystemExit(service_forward.forward(root=pathlib.Path(sys.argv[1])))
"""

_INITIALIZE_REQUEST = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "order-test", "version": "1"}},
}


def _blocked_on(lock: pathlib.Path, pid: int) -> bool:
    inode = lock.stat().st_ino
    for line in pathlib.Path("/proc/locks").read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if "->" not in fields:
            continue
        kind, _mode, _access, holder, device = fields[fields.index("->") + 1 :][:5]
        if kind == "FLOCK" and int(holder) == pid and int(device.rsplit(":", 1)[1]) == inode:
            return True
    return False


@pytest.mark.timeout(60)
@pytest.mark.skipif(sys.platform != "linux", reason="/proc/locksで転送プロセスの起動ロック待ちを観測する")
@pytest.mark.parametrize("held", [True, False], ids=["startup-lock", "unlocked"])
def test_forwarder_recovers_when_published_generation_closes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """公開先が接続口を閉じた後も生存していても、転送プロセスは代替を起動する。

    2026-11-30の独立文脈レビューで、公開先のプロセスが生きていれば接続先として返す近道の版は、
    この順序で接続を拒否されて終了コード1になった。 pyfltr: allow-comment
    """
    state_root, environment, caller, directory = _idle_caller(tmp_path, isolated=False)
    gate = tmp_path / "gate"
    refused = tmp_path / "refused"
    source, _retained, processes = _launchable_source(tmp_path, monkeypatch, setup=_GATED_SHUTDOWN.format(gate=str(gate)))
    code = pathlib.Path(service.__file__).resolve().parents[2]
    replacement = None
    with service_lifetime.guard(state_root):
        first = service_forward.ensure_service(caller, source)
        try:
            with process_tree.process_scope(
                [sys.executable, "-c", _FORWARDER, str(source), str(refused)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                cwd=tmp_path,
                env={**environment, "PYTHONPATH": str(code)},
            ) as forwarder:
                assert forwarder.stdin is not None and forwarder.stdout is not None
                stdin, stdout = forwarder.stdin, forwarder.stdout

                def request(message: dict) -> dict:
                    stdin.write(json.dumps(message).encode() + b"\n")
                    stdin.flush()
                    while True:
                        line = stdout.readline()
                        assert line, f"応答の前に転送プロセスが終了した（終了コード {forwarder.wait(5)}）"
                        reply = json.loads(line)
                        if reply.get("id") == message["id"]:
                            return reply

                assert request(_INITIALIZE_REQUEST)["result"]["serverInfo"]["name"] == "agents_server"
                stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode() + b"\n")
                assert request({"jsonrpc": "2.0", "id": 2, "method": "ping"}) == {"jsonrpc": "2.0", "id": 2, "result": {}}

                lock = directory / "startup.lock"
                with lock.open("a+", encoding="utf-8") as startup:
                    if held:
                        file_lock.acquire_lock(startup)
                    gate.touch()
                    processes[0].send_signal(signal.SIGTERM)
                    deadline = time.monotonic() + 20
                    while not (_blocked_on(lock, forwarder.pid) if held else refused.exists()):
                        exited = forwarder.poll()
                        assert exited is None, f"公開先の終了中に転送プロセスが終了した（終了コード {exited}）"
                        assert time.monotonic() < deadline, "転送プロセスが接続の復旧へ進まない"
                        time.sleep(0.02)
                    # pyfltr: allow-comment 公開先は接続口を閉じた後も生存し、受付世代のまま残っている。
                    # pyfltr: allow-comment 終了処理の待機の印は、接続口を閉じた後に書かれる。
                    while not (tmp_path / f"closed-{processes[0].pid}").exists():
                        assert time.monotonic() < deadline, "公開先が終了処理の待機に入らない"
                        time.sleep(0.02)
                    assert processes[0].poll() is None
                    current = GenerationRegistry(directory).current()
                    assert current is not None and current["process"] == first["process"]
                    gate.unlink()
                    assert processes[0].wait(timeout=15) == 0
                while True:
                    line = stdout.readline()
                    assert line, f"再接続通知の前に転送プロセスが終了した（終了コード {forwarder.wait()}）"
                    if json.loads(line).get("method") == "notifications/tools/list_changed":
                        break
                reply = request({"jsonrpc": "2.0", "id": 3, "method": "ping"})
                assert reply == {"jsonrpc": "2.0", "id": 3, "result": {}}
                reply = request(
                    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list", "arguments": {}}}
                )
                assert not reply["result"].get("isError")
                replacement = GenerationRegistry(directory).current()
                assert replacement is not None and replacement["process"] != first["process"]
                stdin.close()
                assert forwarder.wait(timeout=15) == 0
        finally:
            gate.unlink(missing_ok=True)
            if replacement is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(replacement["process"].split(":", 1)[0]), signal.SIGTERM)


@pytest.mark.timeout(60)
@pytest.mark.skipif(sys.platform != "linux", reason="公開後に接続口を閉じる順序をSIGTERMで再現する")
def test_modern_forwarder_lists_after_second_generation_change(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_root, environment, caller, directory = _idle_caller(tmp_path, isolated=False)
    gate = tmp_path / "gate"
    trace = tmp_path / "attach.log"
    source, _, processes = _launchable_source(tmp_path, monkeypatch, setup=_GATED_SHUTDOWN.format(gate=str(gate)))
    code = pathlib.Path(service.__file__).resolve().parents[2]
    metadata = {
        PROTOCOL_VERSION_META_KEY: "2026-07-28",
        CLIENT_INFO_META_KEY: {"name": "order-test", "version": "1"},
        CLIENT_CAPABILITIES_META_KEY: {},
    }

    with service_lifetime.guard(state_root):
        first = service_forward.ensure_service(caller, source)
        try:
            with process_tree.process_scope(
                [sys.executable, "-c", _FORWARDER, str(source), str(tmp_path / "refused"), str(trace)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                cwd=tmp_path,
                env={**environment, "PYTHONPATH": str(code)},
            ) as forwarder:
                assert forwarder.stdin is not None and forwarder.stdout is not None
                stdin, stdout = forwarder.stdin, forwarder.stdout

                def await_condition(test: Any) -> None:
                    deadline = time.monotonic() + 15
                    while not test():
                        assert forwarder.poll() is None, f"転送が終了した: {forwarder.returncode}"
                        assert time.monotonic() < deadline, "順序の待機が時間切れ"
                        time.sleep(0.02)

                def list_lanes(identifier: int) -> None:
                    request = {
                        "jsonrpc": "2.0",
                        "id": identifier,
                        "method": "tools/call",
                        "params": {"name": "list", "arguments": {}, "_meta": metadata},
                    }
                    stdin.write(json.dumps(request).encode() + b"\n")
                    stdin.flush()
                    while line := stdout.readline():
                        reply = json.loads(line)
                        if reply.get("id") == identifier:
                            assert not reply["result"].get("isError"), reply
                            assert "sessions" in reply["result"]["structuredContent"], reply
                            return
                    pytest.fail(f"公開先のMCPのツール一覧を受け取る前に転送が終了した: {forwarder.poll()}")

                list_lanes(1)
                monkeypatch.setattr(service_forward, "code_identity", lambda *_args: ("G2", "1.0.0"))
                second = service_forward.ensure_service(caller, source)
                assert first["process"] != second["process"] and first["epoch"] < second["epoch"]
                await_condition(lambda: trace.is_file() and trace.read_text(encoding="utf-8").count("attached") == 2)
                marker = service_alive.marker(directory, second["process"])
                assert marker.is_file()
                gate.touch()
                processes[1].send_signal(signal.SIGTERM)
                await_condition(lambda: (tmp_path / f"closed-{processes[1].pid}").is_file())
                assert not marker.exists()
                # pyfltr: allow-comment 接続拒否後に転送側がG2を可視と判定した直後、次の観測の前にG2を終了させる。
                visible = tmp_path / "visible"
                await_condition(lambda: visible.is_file() and visible.read_text(encoding="utf-8") == second["process"])
                gate.unlink()
                assert processes[1].wait(timeout=15) == 0
                (tmp_path / "reaped").touch()
                await_condition(lambda: trace.read_text(encoding="utf-8").count("attached") == 3)
                list_lanes(2)
                third = GenerationRegistry(directory).current()
                assert third is not None and third["process"] not in {first["process"], second["process"]}
                stdin.close()
                assert forwarder.wait(timeout=15) == 0
        finally:
            gate.unlink(missing_ok=True)
