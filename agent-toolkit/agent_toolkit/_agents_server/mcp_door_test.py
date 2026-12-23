"""MCPの中継が、ツールのプロセスの休止・終了・起動の失敗をホストへ正しく伝えることを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import json
import pathlib
import queue
import subprocess
import sys
import textwrap
import threading
from typing import Any

import psutil
import pytest

pytestmark = [pytest.mark.real_host, pytest.mark.timeout(60)]

_PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]
_WAIT = 30.0

_WORKER = textwrap.dedent(
    """
    import json, os, pathlib, sys

    record = pathlib.Path(sys.argv[1])
    with record.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"start": os.getpid()}) + "\\n")
    if (record.parent / "broken").exists():
        sys.exit(3)
    initialized = False
    for line in sys.stdin:
        message = json.loads(line)
        with record.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"pid": os.getpid(), "message": message}) + "\\n")
        method = message.get("method")
        if method == "initialize":
            initialized = True
        tool = (message.get("params") or {}).get("name")
        if tool == "crash":
            os._exit(7)
        if "id" in message and tool != "slow":
            result = {"pid": os.getpid(), "initialized": initialized}
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
    """
)


class _Host:
    """中継を実プロセスで動かすMCPホスト。  pyfltr: allow-comment"""

    def __init__(self, directory: pathlib.Path, *, idle: float = 300.0) -> None:
        self.record = directory / "worker.jsonl"
        self.directory = directory
        worker = directory / "worker.py"
        worker.write_text(_WORKER, encoding="utf-8")
        command = [sys.executable, str(worker), str(self.record)]
        code = (
            "import json, sys; from agent_toolkit._agents_server import mcp_door; "
            "sys.exit(mcp_door.Door(json.loads(sys.argv[1]), idle_seconds=float(sys.argv[2])).run())"
        )
        self.process = subprocess.Popen(
            [sys.executable, "-S", "-c", code, json.dumps(command), str(idle)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            cwd=_PLUGIN_ROOT,
        )
        self._lines: queue.Queue[bytes] = queue.Queue()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self._lines.put(line)

    def __enter__(self) -> _Host:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.process.kill()
        self.process.wait()
        self._reader.join(_WAIT)
        for stream in (self.process.stdin, self.process.stdout):
            assert stream is not None
            stream.close()

    def raw(self, line: bytes) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(line + b"\n")
        self.process.stdin.flush()

    def send(self, method: str, identifier: int | None = None, **params: Any) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        self.raw(json.dumps(message if identifier is None else {**message, "id": identifier}).encode())

    def receive(self) -> dict[str, Any]:
        return json.loads(self._lines.get(timeout=_WAIT))

    def initialize(self) -> int:
        self.send("initialize", 1)
        answer = self.receive()
        assert answer["id"] == 1
        self.send("notifications/initialized")
        return answer["result"]["pid"]

    def call(self, identifier: int, name: str = "echo") -> dict[str, Any]:
        self.send("tools/call", identifier, name=name)
        answer = self.receive()
        assert answer["id"] == identifier
        return answer

    def records(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines()]


def _wait_ended(pid: int) -> None:
    with contextlib.suppress(psutil.NoSuchProcess):
        psutil.Process(pid).wait(_WAIT)


def test_a_worker_is_started_only_by_the_first_message(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path) as host:
        assert not host.record.exists()
        first = host.initialize()
        assert host.call(2)["result"]["pid"] == first


def test_an_idle_worker_stops_and_the_next_request_sees_an_initialized_one(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path, idle=0.2) as host:
        first = host.initialize()
        _wait_ended(first)
        answer = host.call(2)
        assert answer["result"]["pid"] != first and answer["result"]["initialized"]
        sent = [row["message"]["method"] for row in host.records() if row.get("pid") == answer["result"]["pid"]]
        assert sent == ["initialize", "notifications/initialized", "tools/call"]


def test_a_running_request_keeps_the_worker_beyond_the_idle_limit(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path, idle=0.2) as host:
        first = host.initialize()
        host.send("tools/call", 2, name="slow")
        with pytest.raises(queue.Empty):
            host._lines.get(timeout=1.0)  # noqa: SLF001
        assert host.call(3)["result"]["pid"] == first


def test_a_worker_that_ends_during_a_request_leaves_the_outcome_unknown(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path) as host:
        first = host.initialize()
        message = host.call(2, "crash")["error"]["message"]
        assert "tools/call(crash)の成否を確定できません" in message and "終了コード7" in message
        assert "再送せず" in message
        assert host.call(3)["result"]["pid"] != first


def test_a_worker_that_cannot_start_has_executed_nothing(tmp_path: pathlib.Path) -> None:
    """更新で配布物が消えた時も、成否が不明とは言わず、別の手段を示す。  pyfltr: allow-comment"""
    with _Host(tmp_path, idle=0.2) as host:
        _wait_ended(host.initialize())
        (tmp_path / "broken").touch()
        message = host.call(2)["error"]["message"]
        assert "tools/call(echo)は実行していません" in message and "`atk agents`" in message
        (tmp_path / "broken").unlink()
        assert host.call(3)["result"]["initialized"]


def test_malformed_input_is_answered_and_the_connection_continues(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path) as host:
        for line, code in ((b"{", -32700), (b"[]", -32600)):
            host.raw(line)
            assert host.receive()["error"]["code"] == code
        host.initialize()


def test_closed_input_delivers_the_last_answer_before_the_exit(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path) as host:
        first = host.initialize()
        host.send("tools/call", 2, name="echo")
        assert host.process.stdin is not None
        host.process.stdin.close()
        assert host.receive()["id"] == 2
        assert host.process.wait(timeout=_WAIT) == 0
        _wait_ended(first)
