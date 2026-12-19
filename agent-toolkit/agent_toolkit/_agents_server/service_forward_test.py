"""MCP中継の配送と再接続を確かめる。  pyfltr: allow-comment

接続先世代の停止中の要求を有限時間で配送未確定として返す契約と、受付の公開と再接続を扱う。
"""

import asyncio
import contextlib
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from types import SimpleNamespace
from typing import Any

import mcp.types
import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp_types import PROTOCOL_VERSION_META_KEY

from agent_toolkit._agents_server import service_forward, service_forward_link, service_rpc, service_transport, service_types
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import runtime_environment
from agent_toolkit._testing import service_lifetime
from agent_toolkit._testing.codex_plugin_support import (
    _real_mcp_environment,
    _stop_mcp_services,
)
from agent_toolkit._testing.plugin_environment_support import prepare_plugin_environment

# 中継の監視と受信の内部状態を、公開のstdio経路を起動せずに確かめる。


def test_close_reaps_discovery_while_local_stdout_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = service_forward_link.Forwarder(runtime_environment.CallerContext({}, pathlib.Path.cwd()))
    bridge.startup_messages = []
    writing, release, stopped = threading.Event(), threading.Event(), threading.Event()
    reply = {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}
    discovery = SimpleNamespace(start=lambda: True, exchange=lambda _message: reply, stop_discovery=stopped.set)
    monkeypatch.setattr(bridge, "discovery", discovery)

    def blocked_write(_fd: int, data: memoryview) -> int:
        writing.set()
        release.wait()
        return len(data)

    monkeypatch.setattr(service_forward_link, "os", SimpleNamespace(close=os.close, write=blocked_write))
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    dispatch = threading.Thread(target=bridge._dispatch, args=(request,), daemon=True)
    dispatch.start()
    try:
        assert writing.wait()
        assert bridge.condition.acquire(blocking=False), "stdout出力中に状態ロックが保持されている"
        bridge.condition.release()
        bridge.close()
        assert stopped.is_set()
    finally:
        release.set()
        dispatch.join()
        bridge.close()
    assert not dispatch.is_alive()


def test_discover_during_startup_is_rejected_locally_to_keep_the_legacy_era(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = service_forward_link.Forwarder(runtime_environment.CallerContext({}, pathlib.Path.cwd()))
    bridge.startup_messages = []
    outputs: list[dict] = []
    monkeypatch.setattr(bridge, "output", outputs.append)
    monkeypatch.setattr(bridge, "_write_output", outputs.append)
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    reply = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}
    discovery = SimpleNamespace(start=lambda: True, exchange=lambda _message: reply, stop_discovery=lambda: None)
    monkeypatch.setattr(bridge, "discovery", discovery)
    discover = {"jsonrpc": "2.0", "id": 2, "method": "server/discover"}
    try:
        bridge._dispatch(discover)
        bridge._dispatch(initialize)
        bridge._dispatch({**discover, "id": 3})
        assert outputs == [
            {"jsonrpc": "2.0", "id": 2, "error": {"code": -32601, "message": "Method not found"}},
            reply,
            {"jsonrpc": "2.0", "id": 3, "error": {"code": -32601, "message": "Method not found"}},
        ]
        assert [message["method"] for message, _replied in bridge.startup_messages or []] == ["initialize"]
    finally:
        os.close(bridge._stdin)


_FORWARDER_PROBE = r"""
import json
import os
import pathlib
import resource
import subprocess
import sys
import threading

from agent_toolkit._agents_server import service_forward, service_forward_link

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
workdir, mode = pathlib.Path(sys.argv[1]), sys.argv[2]
dispatched = threading.Event()
children = []
spawn = subprocess.Popen
write_fd = os.write
dispatch = service_forward_link.Forwarder._dispatch
write_output = service_forward_link.Forwarder._write_output
close = service_forward_link.Forwarder.close

def spawn_discovery(command, **kwargs):
    assert command[-1] == "agent_toolkit._agents_server.mcp_discovery"
    child = spawn(
        [sys.executable, "-c",
         "import json, sys; request = json.loads(sys.stdin.readline()); "
         "print(json.dumps(dict(id=request['id'], result=json.loads(sys.argv[1]))), flush=True); sys.stdin.read()",
         json.dumps({"tools": [{"name": "example", "description": "応答\n本文", "inputSchema": {"type": "object"}}]})],
        **kwargs,
    )
    children.append(child)
    return child

def dispatch_request(self, message):
    dispatch(self, message)
    dispatched.set()

def observe_output(message):
    assert message["id"] == 1
    assert ("result" in message) == (mode != "startup-error")
    if mode != "short-write":
        pending = workdir / "writing.pending"
        pending.write_text(str(threading.get_native_id()), encoding="ascii")
        pending.replace(workdir / "writing")
    write_output(message)

def observe_close(self):
    close(self)
    if children and children[0].returncode is not None:
        (workdir / "discovery-reaped").touch()

def short_write(fd, data):
    return write_fd(fd, data[:2] if fd == 1 else data)

def prepare(*args, **kwargs):
    if mode == "discovery":
        threading.Event().wait()
    assert dispatched.wait(10)
    raise RuntimeError("準備失敗")

subprocess.Popen = spawn_discovery
service_forward_link.Forwarder._dispatch = dispatch_request
service_forward_link.Forwarder._write_output = staticmethod(observe_output)
service_forward_link.Forwarder.close = observe_close
service_forward.ensure_service = prepare
if mode == "short-write":
    os.write = short_write
raise SystemExit(service_forward.forward(environment={"XDG_STATE_HOME": str(workdir)}))
"""


@pytest.mark.skipif(sys.platform != "linux", reason="実パイプの停止試験と同じ子プロセスを使う")
def test_forward_delivers_utf8_line_across_short_writes(tmp_path: pathlib.Path) -> None:
    completed = subprocess.run(
        [sys.executable, "-c", _FORWARDER_PROBE, str(tmp_path), "short-write"],
        input=b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n',
        capture_output=True,
        timeout=15,
        check=False,
    )
    lines = completed.stdout.splitlines(keepends=True)
    assert len(lines) == 1 and lines[0].endswith(b"\n"), completed.stderr.decode("utf-8")
    assert "応答".encode() in lines[0]
    message = json.loads(lines[0])
    assert message["id"] == 1 and message["result"]["tools"][0]["description"] == "応答\n本文"


@pytest.mark.skipif(sys.platform != "linux", reason="Linuxのprocfsでstdoutのパイプ待ちを観測する")
@pytest.mark.parametrize("mode", ["discovery", "startup-error"])
def test_sigterm_exits_when_stdout_pipe_is_full(tmp_path: pathlib.Path, mode: str) -> None:
    import fcntl

    read_fd, write_fd = os.pipe()
    try:
        capacity = fcntl.fcntl(write_fd, fcntl.F_GETPIPE_SZ)
        assert os.write(write_fd, b"x" * capacity) == capacity
        with (
            (tmp_path / "forwarder.stderr").open("w+", encoding="utf-8") as stderr,
            subprocess.Popen(
                [sys.executable, "-c", _FORWARDER_PROBE, str(tmp_path), mode],
                stdin=subprocess.PIPE,
                stdout=write_fd,
                stderr=stderr,
            ) as process,
        ):
            try:
                assert process.stdin is not None
                method = "tools/list" if mode == "discovery" else "tools/call"
                process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method}).encode("utf-8") + b"\n")
                process.stdin.flush()
                deadline = time.monotonic() + 10
                writing = tmp_path / "writing"
                while time.monotonic() < deadline and process.poll() is None:
                    if writing.exists():
                        tid = writing.read_text(encoding="ascii")
                        wchan = pathlib.Path(f"/proc/{process.pid}/task/{tid}/wchan")
                        if wchan.read_text(encoding="ascii") in {"pipe_write", "anon_pipe_write"}:
                            break
                    time.sleep(0.01)
                else:
                    stderr.seek(0)
                    pytest.fail(f"待機中のstdout書き込みを確認できませんでした: {stderr.read()}")
                process.send_signal(signal.SIGTERM)
                code = process.wait()
                if mode == "discovery":
                    assert (tmp_path / "discovery-reaped").exists()
                stderr.seek(0)
                assert code == 128 + signal.SIGTERM, stderr.read()
            finally:
                if process.poll() is None:
                    process.kill()
    finally:
        os.close(write_fd)
        os.close(read_fd)


def _bridge(monkeypatch: pytest.MonkeyPatch, probe: str | None) -> tuple[service_forward_link.Forwarder, list[dict]]:
    monkeypatch.setattr(service_forward_link, "_STALL_SECONDS", 0.05)
    monkeypatch.setattr(service_forward_link, "_probe", lambda _target: probe)
    bridge = service_forward_link.Forwarder(runtime_environment.CallerContext({}, pathlib.Path.cwd()))
    outputs: list[dict] = []
    monkeypatch.setattr(bridge, "output", outputs.append)
    bridge.target = {"generation": "G1", "process": "123:owner", "endpoint": "unused"}
    with bridge.condition:
        bridge.pending[1] = "tools/call"
        bridge.sent_at[1] = time.monotonic() - 1
    return bridge, outputs


def _stop(bridge: service_forward_link.Forwarder) -> None:
    with bridge.condition:
        bridge.closed = True
        bridge.condition.notify_all()
    bridge.watchdog.join()
    os.close(bridge._stdin)


def test_stalled_request_returns_one_actionable_error_and_drops_late_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge, outputs = _bridge(monkeypatch, "TimeoutError: 応答なし")
    bridge.watchdog.start()
    deadline = time.monotonic() + 5
    while not outputs and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)
    replies = iter([{"jsonrpc": "2.0", "id": 1, "result": {}}])

    def receive(_peer: Any) -> dict:
        try:
            return next(replies)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr(service_forward.service_transport, "receive", receive)
    with pytest.raises(EOFError):
        bridge.receive(object())
    _stop(bridge)
    assert len(outputs) == 1
    error = outputs[0]["error"]
    assert outputs[0]["id"] == 1
    assert "未確定" in error["message"] and "server_generations" in error["data"]["next_action"]
    assert not bridge.pending and not bridge.abandoned


def test_request_to_live_generation_is_not_abandoned(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge, outputs = _bridge(monkeypatch, None)
    probed = threading.Event()
    monkeypatch.setattr(service_forward_link, "_probe", lambda _target: probed.set())
    bridge.watchdog.start()
    assert probed.wait()
    _stop(bridge)
    assert not outputs
    assert bridge.pending == {1: "tools/call"}


@pytest.mark.skipif(sys.platform == "win32", reason="稼働中の配布物を一時的に改名して欠落を再現する")
@pytest.mark.timeout(180)
@pytest.mark.usefixtures("share_package_caches")
@pytest.mark.cpu_limit(3.0, reason="公開MCP入口から独立した管理サービスを起動し、欠落の応答をstdioで受け取る。")
def test_public_mcp_without_site_packages_reports_missing_service_copy(
    tmp_path: pathlib.Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    plugin = pathlib.Path(__file__).resolve().parents[2]
    environment = _real_mcp_environment(tmp_path, tmp_path_factory)
    # pyfltr: allow-comment 試験が失敗・中断しても、実MCPが起動した管理サービスを別プロセスで回収する。
    with service_lifetime.guard(tmp_path / "runtime-state"):
        environment[service_forward.READY_UNBOUNDED_ENV] = "1"
        prepare_plugin_environment(plugin, environment, timeout=None)
        caller = service_transport.plugin_caller(runtime_environment.CallerContext(environment, tmp_path), plugin)
        registry = GenerationRegistry(service_transport.namespace(caller))
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-S", str(plugin / "scripts/launch.py"), "agent_toolkit/agents_server_mcp.py"],
            env=environment,
            cwd=str(tmp_path),
        )

        async def probe() -> None:
            with (tmp_path / "public-mcp.stderr").open("w", encoding="utf-8") as stderr:
                async with (
                    stdio_client(parameters, errlog=stderr) as (read, write),
                    ClientSession(read, write) as client,
                ):
                    await client.initialize()
                    assert {"start", "send_to_user"} <= {tool.name for tool in (await client.list_tools()).tools}
                    await client.send_ping()
                    original = registry.current()
                    assert original is not None
                    root = pathlib.Path(original["root"])
                    assert root != plugin and root.is_relative_to(pathlib.Path(environment["XDG_CACHE_HOME"]))
                async with (
                    stdio_client(parameters, errlog=stderr) as (read, write),
                    ClientSession(read, write) as client,
                ):
                    await client.initialize()
                    assert registry.current() == original
                    displaced = root.with_name("displaced")
                    root.rename(displaced)
                    try:
                        for name, arguments in (
                            ("start", {"mode": "explore", "prompt": "実行してはいけない"}),
                            ("send_to_user", {"message": "配送してはいけない"}),
                        ):
                            result = await client.call_tool(name, arguments)
                            assert result.is_error
                            message = "\n".join(item.text for item in result.content if isinstance(item, mcp.types.TextContent))
                            assert str(root) in message and f"{name}は実行していません" in message
                            assert "保全" in message and "原因" in message and "認可の範囲" in message
                            assert "停止を保留" in message
                    finally:
                        displaced.rename(root)

        try:
            asyncio.run(probe())
        finally:
            _stop_mcp_services(pathlib.Path(environment["XDG_STATE_HOME"]))


@pytest.mark.parametrize("current_state", ["responsive", "unresponsive", "candidate"])
def test_deferred_publication_keeps_responsive_current_owner(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], current_state: str
) -> None:
    """旧世代の引継ぎ準備が成立せず公開を見送った接続は、応答する現行の受付先へつなぎ、そうでなければ理由を返す。

    pyfltr: allow-comment
    """
    candidate: service_types.GenerationTarget = {"generation": "new", "endpoint": "new-endpoint", "process": "2:new"}
    current: service_types.GenerationTarget = {"generation": "old", "endpoint": "old-endpoint", "process": "1:old"}
    if current_state == "candidate":
        current = candidate
    registry = GenerationRegistry(tmp_path)
    monkeypatch.setattr(registry, "current", lambda: current)
    calls: list[tuple[str, str]] = []

    def request_sync(target: dict[str, Any], operation: str, _arguments: dict, **_kwargs: Any) -> Any:
        calls.append((target["generation"], operation))
        if operation == "publish":
            raise service_rpc.HandoverDeferred("旧世代の引継ぎ準備が成立しない", next_action="再試行する")
        if current_state == "unresponsive":
            raise TimeoutError("応答なし")
        return {"generation": target["generation"]}

    monkeypatch.setattr(service_rpc, "request_sync", request_sync)
    if current_state == "responsive":
        assert service_forward._publish_or_keep_current(registry, candidate) == current
        assert calls == [("new", "publish"), ("old", "ping")]
        assert "現行の受付先（generation=old）へ接続を続けます" in capsys.readouterr().err
        return
    with pytest.raises(service_rpc.HandoverDeferred) as raised:
        service_forward._publish_or_keep_current(registry, candidate)
    assert raised.value.next_action == "再試行する"
    if current_state == "unresponsive":
        assert any("現行の受付先も応答しません" in note for note in raised.value.__notes__)


@pytest.mark.parametrize("outcome", ["accepted", "rejected", "pending"])
def test_reconnect_replays_only_a_successful_initialize(monkeypatch, outcome):
    class Peer:
        def __init__(self):
            self.era = None
            self.replies: deque[dict[str, Any]] = deque([{"ready": True, "protocol": 1}])

        def poll(self, _timeout):
            return bool(self.replies)

        def request(self, message):
            method = message.get("method")
            if "id" not in message:
                return
            if method == "initialize" and self is first and outcome == "pending":
                return
            modern = PROTOCOL_VERSION_META_KEY in message.get("params", {}).get("_meta", {})
            expected = "modern" if modern else "legacy"
            if self.era is None:
                self.era = expected
            reply = {"jsonrpc": "2.0", "id": message["id"]}
            if self.era != expected or (method == "initialize" and self.era == "modern"):
                reply["error"] = {"code": -32600}
            elif method == "tools/list":
                reply["result"] = {"tools": [{"name": "start"}]}
            elif method == "tools/call" and message["params"]["name"] == "start":
                reply["result"] = {"structuredContent": {"session_id": "started-after-switch"}}
            else:
                assert method == "initialize"
                reply["result"] = {"protocolVersion": "2025-11-25"}
            self.replies.append(reply)

    first, second = Peer(), Peer()
    sent: list[tuple[Peer, dict]] = []
    delivered = threading.Event()
    bridge, outputs = _bridge(monkeypatch, None)
    os.close(bridge._stdin)
    bridge._stdin, host = os.pipe()
    modern_params = {"_meta": {PROTOCOL_VERSION_META_KEY: "2026-07-28"}}

    def send(peer, message):
        sent.append((peer, message))
        peer.request(message)
        if peer is first and message.get("method") == "notifications/initialized" or message.get("id") == 4:
            delivered.set()

    def receive(peer):
        if not peer.replies:
            raise EOFError
        return peer.replies.popleft()

    def host_request(identifier, method, params):
        write_host({"jsonrpc": "2.0", "id": identifier, "method": method, "params": params})

    def write_host(message):
        os.write(host, json.dumps(message).encode() + b"\n")

    monkeypatch.setattr(service_transport, "send", send)
    monkeypatch.setattr(service_transport, "receive", receive)
    monkeypatch.setattr(service_transport, "disconnect", lambda _peer: None)
    try:
        assert bridge.attach(first)
        bridge.reader.start()
        if outcome != "accepted":
            host_request(1, "tools/list", modern_params)
        host_request(2, "initialize", {"protocolVersion": "2025-11-25"})
        write_host({"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert delivered.wait()
        with pytest.raises(EOFError):
            bridge.receive(first)
        assert first.era == ("legacy" if outcome == "accepted" else "modern")
        bridge.detach(first)
        assert bridge.attach(second)
        methods = [message["method"] for peer, message in sent if peer is second and "method" in message]
        assert methods == (["initialize", "notifications/initialized"] if outcome == "accepted" else [])
        assert any(item.get("method") == "notifications/tools/list_changed" for item in outputs) == (outcome == "accepted")

        params = {} if outcome == "accepted" else modern_params
        delivered.clear()
        host_request(3, "tools/list", params)
        host_request(4, "tools/call", {**params, "name": "start", "arguments": {}})
        assert delivered.wait()
        with pytest.raises(EOFError):
            bridge.receive(second)
        transferred = {message["id"]: message for message in outputs if message.get("id") in (3, 4)}
        assert transferred[3]["result"] == {"tools": [{"name": "start"}]}
        assert transferred[4]["result"] == {"structuredContent": {"session_id": "started-after-switch"}}
    finally:
        os.close(host)
        bridge.reader.join()
        bridge.close()


@pytest.mark.parametrize("available", (True, False))
def test_reconnect_attempts_published_generation_before_launching(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, available: bool
) -> None:
    def record(identifier: str) -> dict:
        return {"generation": identifier, "endpoint": identifier, "process": identifier, "root": str(tmp_path)}

    original, published, recovered = (record(identifier) for identifier in ("original", "published", "recovered"))
    launches: list[pathlib.Path] = []
    attempted: list[str] = []
    bridge, _outputs = _bridge(monkeypatch, None)
    bridge.pending.clear()
    monkeypatch.setattr(bridge.reader, "start", lambda: None)
    monkeypatch.setattr(bridge.watchdog, "start", lambda: None)
    monkeypatch.setattr(bridge.reader, "join", lambda timeout=None: None)
    monkeypatch.setattr(bridge.watchdog, "join", lambda timeout=None: None)
    monkeypatch.setattr(bridge, "attach", lambda _peer: True)
    monkeypatch.setattr(bridge, "detach", lambda _peer: None)
    monkeypatch.setattr(service_forward_link, "Forwarder", lambda _caller: bridge)
    monkeypatch.setattr(service_transport, "plugin_caller", lambda caller, _root: caller)
    monkeypatch.setattr(service_transport, "namespace", lambda _caller: tmp_path)
    monkeypatch.setattr(
        service_forward, "GenerationRegistry", lambda directory: SimpleNamespace(directory=directory, current=lambda: published)
    )

    def ensure(_caller, root, *, python=None, unavailable_process=None):
        assert unavailable_process == (None if not launches else published["process"])
        launches.append(root)
        return original if len(launches) == 1 else recovered

    @contextlib.contextmanager
    def connect(endpoint, expected_process):
        assert endpoint == expected_process
        attempted.append(endpoint)
        if endpoint == "published" and not available:
            raise ConnectionRefusedError("公開済み世代が受付を終了した")
        yield endpoint

    def receive(peer):
        if peer != "original":
            bridge.input_closed = True
        raise EOFError

    monkeypatch.setattr(service_forward, "ensure_service", ensure)
    monkeypatch.setattr(service_transport, "connect", connect)
    monkeypatch.setattr(bridge, "receive", receive)
    assert service_forward.forward(root=tmp_path, environment={service_forward.DEFER_PUBLISH_ENV: "1"}) == 0
    assert launches == [tmp_path] * (1 if available else 2)
    assert attempted == (["original", "published"] if available else ["original", "published", "recovered"])


def test_request_failure_replies_error_and_keeps_forwarding(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """要求1件の処理中の例外はエラー応答と終了診断に替わり、同じ接続の後続の要求は送られる。  pyfltr: allow-comment"""
    bridge = service_forward_link.Forwarder(runtime_environment.CallerContext({"XDG_STATE_HOME": str(tmp_path)}, tmp_path))
    outputs: list[dict] = []
    sent: list[dict] = []
    monkeypatch.setattr(bridge, "output", outputs.append)
    monkeypatch.setattr(service_forward_link.service_transport, "send", lambda _peer, message: sent.append(message))
    failing = {"session_id": "failing"}

    def wait_seconds(message: dict) -> float | None:
        if message["params"]["arguments"] == failing:
            raise ModuleNotFoundError("No module named 'psutil'")
        return None

    monkeypatch.setattr(service_forward_link.service_forward_delivery, "wait_seconds", wait_seconds)
    bridge.peer = object()
    bridge.target = {"generation": "G1", "process": "123:owner", "endpoint": "unused"}

    def call(identifier: int, arguments: dict) -> bytes:
        params = {"name": "send_message", "arguments": arguments}
        return json.dumps({"jsonrpc": "2.0", "id": identifier, "method": "tools/call", "params": params}).encode()

    bridge._handle_line(call(1, failing))
    bridge._handle_line(b"{broken")
    bridge._handle_line(call(2, {"session_id": "next"}))
    os.close(bridge._stdin)

    assert [message["id"] for message in sent] == [2]
    assert [output["id"] for output in outputs] == [1, None]
    assert outputs[0]["error"]["code"] == -32603
    assert "ModuleNotFoundError" in outputs[0]["error"]["message"] and "未送信" in outputs[0]["error"]["message"]
    assert outputs[0]["error"]["data"]["next_action"]
    assert outputs[1]["error"]["code"] == -32700
    assert bridge.pending == {2: "tools/call"}
    path = bridge.diagnostics.path
    assert path is not None
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [event["event"] for event in events] == ["started", "request_failed", "request_failed"]
    assert {event["writer"] for event in events} == {"forwarder"}
    assert path.parent == tmp_path / "agent-toolkit" / "agents-server-instances"
    assert "psutil" in events[1]["error"]
