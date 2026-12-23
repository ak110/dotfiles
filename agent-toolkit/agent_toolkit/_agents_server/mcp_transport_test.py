"""`scripts/launch.py`から始めたMCPの、起動・応答・終了を実プロセスで検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib

# テストでは共有状態とバックエンドの内部境界も直接検証する。
import json
import os
import pathlib
import queue
import signal
import subprocess
import sys
import threading
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from agent_toolkit._agents_server import logging_config, tool_call_metrics
from agent_toolkit._common import process_tree, service_processes
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX
from agent_toolkit._testing import late_descendant
from agent_toolkit._testing.agents_server_tool_contract import EXPECTED_TOOL_NAMES
from agent_toolkit._testing.plugin_environment_support import prepare_plugin_environment

pytestmark = [pytest.mark.usefixtures("agents_server_isolation"), pytest.mark.real_host]


_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]
_LAUNCH_TIMEOUT = 60.0


@pytest.fixture(scope="session", name="launcher_runtime")
def _launcher_runtime(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    return tmp_path_factory.mktemp("launcher-runtime")


@pytest.fixture(name="launcher_environment")
def _launcher_environment(launcher_runtime: pathlib.Path, share_package_caches: None) -> dict[str, str]:
    del share_package_caches
    environment = dict(os.environ)
    environment["AGENT_TOOLKIT_RUNTIME_DATA"] = str(launcher_runtime)
    environment.pop("UV_FROZEN", None)
    prepare_plugin_environment(_PLUGIN_ROOT, environment)
    return environment


class _LaunchedServer:
    def __init__(
        self,
        tmp_path: pathlib.Path,
        host_environment: dict[str, str],
        *,
        direct: bool = False,
        arguments: tuple[str, ...] = (),
    ) -> None:
        # 準備済み依存環境は呼出側の一時runtimeを使い、依存取得のcacheは実行ホストと共有する。
        # `UV_FROZEN`は起動ランチャーが実行するlock固定の依存同期と重なるため、CIのjob環境から引き継がない。
        env = {
            key: value
            for key, value in host_environment.items()
            if key not in {"AGENT_TOOLKIT_OWNER_SESSION", "CLAUDE_CODE_SESSION_ID", "VIRTUAL_ENV", "CLAUDECODE", "UV_FROZEN"}
        }
        env.update(
            XDG_STATE_HOME=str(tmp_path),
            LOCALAPPDATA=str(tmp_path),
            TMPDIR=str(tmp_path / "tmp"),
        )
        (tmp_path / "tmp").mkdir(parents=True, exist_ok=True)
        search_path = os.pathsep.join(
            directory for directory in os.get_exec_path(host_environment) if pathlib.Path(directory).name != "shims"
        )
        env["PATH"] = search_path
        target = str(_PLUGIN_ROOT / "agent_toolkit" / "agents_server_mcp.py")
        command = (
            [sys.executable, target, "--serve", *arguments]
            if direct
            else [sys.executable, str(_PLUGIN_ROOT / "scripts" / "launch.py"), "agent_toolkit/agents_server_mcp.py", *arguments]
        )
        self.state_dir = tmp_path / "agent-toolkit"
        self.temporary = tmp_path / "tmp"

        self._owner = contextlib.ExitStack()
        self._closed = False
        self._lines: queue.Queue[bytes] = queue.Queue()
        self.stderr = b""
        self._readers: list[threading.Thread] = []
        try:
            self.process = self._owner.enter_context(
                process_tree.process_scope(
                    command,
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=os.name != "nt",
                    close_streams=False,
                )
            )
        except BaseException:
            self._owner.close()
            raise
        try:
            for target in (self._read_stdout, self._drain_stderr):
                reader = threading.Thread(target=target, daemon=True)
                self._readers.append(reader)
                reader.start()
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> _LaunchedServer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.ExitStack() as cleanup:
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                if stream is not None:
                    cleanup.callback(stream.close)
            for reader in self._readers:
                if reader.ident is not None:
                    cleanup.callback(self._join_reader, reader)
            self._owner.close()

    @staticmethod
    def _join_reader(reader: threading.Thread) -> None:
        reader.join(timeout=_LAUNCH_TIMEOUT)
        assert not reader.is_alive(), "サーバーの読取threadが終了しませんでした"

    def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self._lines.put(line)

    def _drain_stderr(self) -> None:
        assert self.process.stderr is not None
        self.stderr = self.process.stderr.read()

    def request(self, request_id: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            payload = json.loads(self._lines.get(timeout=_LAUNCH_TIMEOUT))
            if payload.get("id") == request_id:
                return payload

    def send(self, payload: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(payload).encode() + b"\n")
        self.process.stdin.flush()

    def initialize(self) -> None:
        """initializeの応答を同期点とし、シグナルの記録handlerの設置後に操作を始める。"""
        response = self.request(
            1,
            "initialize",
            {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        )
        assert "result" in response
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        listed = self.request(10, "tools/call", {"name": "list", "arguments": {}})
        assert "result" in listed and not listed["result"].get("isError", False)

    def wait(self) -> int:
        returncode = self.process.wait(timeout=_LAUNCH_TIMEOUT)
        self.close()
        return returncode

    def events(self) -> list[dict[str, Any]]:
        [path] = (self.state_dir / logging_config.INSTANCE_DIRECTORY_NAME).glob("*.jsonl")
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def diagnostics_status(self) -> str:
        [path] = (self.state_dir / logging_config.INSTANCE_DIRECTORY_NAME).glob("*.jsonl")
        reference = logging_config.diagnostics_reference(
            logging_config.InstanceReference(path.stem, 1), state_root=self.state_dir
        )
        return reference["status"]

    def server_pid(self) -> int:
        return next(event["pid"] for event in self.events() if event["event"] == "started")


@pytest.mark.cpu_limit(3.0, reason="中継とツールの2つの実プロセスで、初期化から終了の記録までを確かめる。")
@pytest.mark.timeout(60)
def test_mcp_serves_tools_without_a_management_service(tmp_path: pathlib.Path, launcher_environment: dict[str, str]) -> None:
    """新しいセッションのMCPは、管理サービスを起動せず、世代の記録も作らない。  pyfltr: allow-comment"""
    with _LaunchedServer(tmp_path, launcher_environment) as server:
        server.initialize()
        tools = {tool["name"]: tool for tool in server.request(2, "tools/list", {})["result"]["tools"]}
        assert tools.keys() == EXPECTED_TOOL_NAMES
        for tool in tools.values():
            assert tool["description"]
            assert tool["inputSchema"]["type"] == "object"
            assert all(field.get("description") for field in tool["inputSchema"]["properties"].values())
        for identifier, (name, arguments) in enumerate(
            [
                ("show", {"session_id": "missing"}),
                ("start", {}),
                ("send_message", {"session_id": "missing", "prompt": "追加の指示"}),
                ("send_message", {"session_id": "missing", "prompt": "追加の指示", "timeout": 5}),
            ],
            3,
        ):
            result = server.request(identifier, "tools/call", {"name": name, "arguments": arguments})["result"]
            assert result["isError"]
            assert NEXT_ACTION_PREFIX in "\n".join(part["text"] for part in result["content"])
        assert server.process.stdin is not None
        server.process.stdin.close()
        assert server.wait() == 0
        events = server.events()
        names = [event["event"] for event in events]
        assert names[0] == "started"
        assert next(event for event in events if event["event"] == "exited")["outcome"] == "normal"
        exited = next(event for event in events if event["event"] == "process_exited")
        assert exited["writer"] == "launcher" and exited["returncode"] == 0
        assert not list(server.state_dir.rglob("generations.json"))
        assert not service_processes.targets(tmp_path)
        assert not list(server.temporary.glob("agent-toolkit-agents-server-launch-*"))
    log = (server.state_dir / "agents-server.log").read_text(encoding="utf-8")
    assert "MCP initializeを受信しました" in log
    assert "MCP initialize応答が完了しました" in log
    rows = [json.loads(line) for line in (server.state_dir / tool_call_metrics.FILE_NAME).read_text("utf-8").splitlines()]
    start, end = [row for row in rows if row["tool"] == "list"][:2]
    assert (start["phase"], end["phase"], end["result"]) == ("start", "end", "success")
    assert start["call_id"] == end["call_id"]
    assert (server.state_dir / logging_config.INSTANCE_DIRECTORY_NAME / f"{start['instance_id']}.jsonl").is_file()
    [rejected] = [row for row in rows if row["tool"] == "start" and row["phase"] == "end"]
    assert rejected["result"] == "invalid_input"


@pytest.mark.cpu_limit(
    2.0,
    reason=("実launcherの依存確認をwarmupと確認の2起動で比較し、両起動の資源回収まで検証する（Linux CI CPU合計最大0.852秒）。"),
)
def test_launcher_check_dependencies_exits_silently(tmp_path: pathlib.Path, launcher_environment: dict[str, str]) -> None:

    with _LaunchedServer(tmp_path / "warmup", launcher_environment, arguments=("--check-dependencies",)) as warmup:
        assert warmup.wait() == 0, warmup.stderr
        with _LaunchedServer(tmp_path, launcher_environment, arguments=("--check-dependencies",)) as server:
            assert server.wait() == 0
            assert server.stderr == b"", server.stderr
            assert not list((server.state_dir / logging_config.INSTANCE_DIRECTORY_NAME).glob("*.jsonl"))


def test_recovery_checks_status_only_for_processes_owned_by_the_test(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    namespace = tmp_path / "agent-toolkit" / "services" / "agents-server"
    checked: list[int] = []

    def status(pid: int) -> str:
        checked.append(pid)
        return psutil.STATUS_RUNNING

    processes = {
        1: SimpleNamespace(pid=1, cmdline=lambda: ["python", "unrelated.py"], status=lambda: status(1)),
        2: SimpleNamespace(
            pid=2,
            cmdline=lambda: ["python", "agent_toolkit/_agents_server/service.py", str(namespace), "socket"],
            status=lambda: status(2),
        ),
        # pyfltr: allow-comment 試験がモジュール指定で起動する管理サービスも回収の対象にする。
        3: SimpleNamespace(
            pid=3,
            cmdline=lambda: ["python", "-m", "agent_toolkit._agents_server.service", str(namespace), "G2"],
            status=lambda: status(3),
        ),
        # pyfltr: allow-comment 旧世代を動かす試験用スクリプトは、名前空間の後にも引数を持つ。
        4: SimpleNamespace(
            pid=4,
            cmdline=lambda: ["python", "previous_generation.py", str(namespace), "parent", "normal"],
            status=lambda: status(4),
        ),
        5: SimpleNamespace(
            pid=5,
            cmdline=lambda: ["python", "service.py", str(namespace.parent.parent / "other" / namespace.name), "G2"],
            status=lambda: status(5),
        ),
        # pyfltr: allow-comment 名前空間を別の位置の引数に持つ試験の起動元は止めない。
        6: SimpleNamespace(
            pid=6,
            cmdline=lambda: ["python", "-c", "worker", "marker", str(namespace)],
            status=lambda: status(6),
        ),
    }
    monkeypatch.setattr(service_processes.psutil, "process_iter", lambda: iter(processes.values()))
    monkeypatch.setattr(service_processes.psutil, "Process", processes.__getitem__)
    identity = object()
    monkeypatch.setattr(service_processes.process_identity.ProcessIdentity, "capture", lambda _: identity)

    assert service_processes.targets(tmp_path) == [(2, processes[pid], identity) for pid in (2, 3, 4)]
    assert checked == [2, 3, 4]


@pytest.mark.skipif(os.name == "nt", reason="POSIXのシグナル転送と終了状態を検証する")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
@pytest.mark.cpu_limit(3.0, reason="中継とツールの2つの実プロセスへシグナルを送り、終了の順序を確かめる。")
@pytest.mark.timeout(60)
def test_a_signal_ends_the_relay_and_its_tool_process(
    tmp_path: pathlib.Path, signum: signal.Signals, launcher_environment: dict[str, str]
) -> None:
    with _LaunchedServer(tmp_path, launcher_environment) as server:
        server.initialize()
        members = psutil.Process(server.process.pid).children(recursive=True)
        assert members
        server.process.send_signal(signum)
        assert server.process.wait(timeout=_LAUNCH_TIMEOUT) == 128 + signum
        assert not process_tree.wait_until_released(members, timeout=_LAUNCH_TIMEOUT)
        assert any(event["event"] == "process_exited" for event in server.events())


@pytest.mark.skipif(os.name == "nt", reason="POSIXのSIGKILLを使う")
@pytest.mark.cpu_limit(4.0, reason="ツールの実プロセスを強制終了し、次の要求で作り直されることを確かめる。")
@pytest.mark.timeout(60)
def test_a_killed_tool_process_is_replaced_and_recorded(tmp_path: pathlib.Path, launcher_environment: dict[str, str]) -> None:
    with _LaunchedServer(tmp_path, launcher_environment) as server:
        server.initialize()
        psutil.Process(server.server_pid()).kill()
        listed = server.request(11, "tools/call", {"name": "list", "arguments": {}})
        while "error" in listed:
            # 終わりを見る前に渡した要求は、成否が分からないと答える。  # pyfltr: allow-comment
            assert "再送せず" in listed["error"]["message"]
            listed = server.request(12, "tools/call", {"name": "list", "arguments": {}})
        assert not listed["result"].get("isError", False)
        paths = list((server.state_dir / logging_config.INSTANCE_DIRECTORY_NAME).glob("*.jsonl"))
        assert len(paths) == 2
        records = [[json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] for path in paths]
        [killed] = [events for events in records if any(event["event"] == "process_exited" for event in events)]
        assert next(event for event in killed if event["event"] == "process_exited")["returncode"] != 0
        assert "exited" not in {event["event"] for event in killed}


@pytest.mark.parametrize("failure", ["start-reader", "body", "wait"])
def test_launched_server_reclaims_resources_on_failure(
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """reader開始途中、本文、待機の失敗でも獲得済み子・thread・全pipeを回収する。"""
    original_scope = process_tree.process_scope
    original_start = threading.Thread.start
    processes: list[subprocess.Popen] = []
    readers: list[threading.Thread] = []

    @contextlib.contextmanager
    def sleeping_process(_command: list[str], **kwargs: Any) -> Generator[subprocess.Popen]:
        with original_scope(
            [sys.executable, "-c", late_descendant.held_source(tmp_path / "transport.release")], **kwargs
        ) as process:
            processes.append(process)
            yield process

    def start(reader: threading.Thread) -> None:
        readers.append(reader)
        if failure == "start-reader" and len(readers) == 2:
            raise RuntimeError("reader開始失敗")
        original_start(reader)

    monkeypatch.setattr(process_tree, "process_scope", sleeping_process)
    monkeypatch.setattr(threading.Thread, "start", start)
    expected = subprocess.TimeoutExpired if failure == "wait" else RuntimeError
    with pytest.raises(expected), _LaunchedServer(tmp_path, dict(os.environ)) as server:
        if failure == "wait":
            original_wait = server.process.wait

            def wait(timeout: float | None = None) -> int:
                if timeout == _LAUNCH_TIMEOUT:
                    raise subprocess.TimeoutExpired(server.process.args, _LAUNCH_TIMEOUT)
                return original_wait(timeout=timeout)

            monkeypatch.setattr(server.process, "wait", wait)
            server.wait()
        raise RuntimeError("本文失敗")

    assert len(processes) == 1 and processes[0].poll() is not None
    assert all(not reader.is_alive() for reader in readers)
    assert all(
        stream is not None and stream.closed for stream in (processes[0].stdin, processes[0].stdout, processes[0].stderr)
    )
