from __future__ import annotations

import contextlib
import json
import os
import pathlib
import queue
import subprocess
import sys
import textwrap
import threading
import time
from typing import Any, Self

import psutil
import pytest

from agent_toolkit._agents_server import mcp_answers, mcp_door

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
    handshake = None
    for line in sys.stdin:
        message = json.loads(line)
        with record.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"pid": os.getpid(), "message": message}) + "\\n")
        method = message.get("method")
        if method == "initialize":
            initialized = True
        params = message.get("params") or {}
        tool = params.get("name")
        envelope = "io.modelcontextprotocol/protocolVersion" in params.get("_meta", {})
        if "id" in message:
            # mcpの`serve_dual_era_loop`と同じく、最初の要求が接続の方式を決める。
            handshake = not envelope if handshake is None else handshake
            if handshake == envelope:
                error = {"code": -32600, "message": "wrong era"}
                print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "error": error}), flush=True)
                continue
        if tool == "crash":
            os._exit(7)
        if "id" in message and tool not in ("slow", "atk_agents"):
            result = {"pid": os.getpid(), "initialized": initialized}
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
    """
)


class _Host:
    def __init__(
        self,
        directory: pathlib.Path,
        *,
        idle: float = 300.0,
        environment: dict[str, str] | None = None,
        leave: float = 10.0,
        interpreter: str = sys.executable,
    ) -> None:
        self.record = directory / "worker.jsonl"
        self.directory = directory
        worker = directory / "worker.py"
        worker.write_text(_WORKER, encoding="utf-8")
        command = [interpreter, str(worker), str(self.record)]
        self.code = directory / "plugin" / "agent_toolkit" / "tools.py"
        if not self.code.exists():
            self.code.parent.mkdir(parents=True)
            self.code.write_text("", encoding="utf-8")
            (directory / "plugin" / "scripts").mkdir()
            (directory / "plugin" / "scripts" / "launch.py.lock").write_text("", encoding="utf-8")
        code = (
            "import json, pathlib, sys; from agent_toolkit._agents_server import mcp_answers, mcp_door; "
            "place = pathlib.Path(sys.argv[3]); "
            "mcp_door._EXIT_SECONDS = float(sys.argv[5]); "
            "answers = mcp_answers.Answers(place / 'plugin', json.loads(sys.argv[4]), place / 'answers.json'); "
            "sys.exit(mcp_door.Door(json.loads(sys.argv[1]), answers=answers, idle_seconds=float(sys.argv[2])).run())"
        )
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-S",
                "-c",
                code,
                json.dumps(command),
                str(idle),
                str(directory),
                json.dumps(environment or {}),
                str(leave),
            ],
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

    def __enter__(self) -> Self:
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

    def initialize(self, client: str = "claude-code") -> int:
        self.send("initialize", 1, clientInfo={"name": client})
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


class _LocalHost(_Host):
    def __init__(  # pylint: disable=super-init-not-called
        self, directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._monkeypatch = monkeypatch
        self.record = directory / "worker.jsonl"
        worker = directory / "worker.py"
        worker.write_text(_WORKER, encoding="utf-8")
        answers = mcp_answers.Answers(directory / "plugin", {}, directory / "answers.json")
        self.door = mcp_door.Door([sys.executable, str(worker), str(self.record)], answers=answers, idle_seconds=0.0)
        self._lines: queue.Queue[bytes] = queue.Queue()
        monkeypatch.setattr(self.door, "_write", self._lines.put)
        self._threads = set(threading.enumerate())

    def __exit__(self, *_exc: object) -> None:
        with self.door._state:  # noqa: SLF001
            self.door._closed = True  # noqa: SLF001
            running = self.door._worker  # noqa: SLF001
            self.door._state.notify_all()  # noqa: SLF001
        if running is not None:
            running.stop()
        for thread in set(threading.enumerate()) - self._threads:
            thread.join(_WAIT)

    def raw(self, line: bytes) -> None:
        self.door._receive(line)  # noqa: SLF001

    def pass_idle_limit(self) -> None:
        judged = threading.Event()
        state = self.door._state  # noqa: SLF001
        wait = state.wait
        waits = 0

        def observe(_timeout: float | None = None) -> bool:
            nonlocal waits
            waits += 1
            if waits == 1 or self.door._closed:  # noqa: SLF001
                return wait(0)
            judged.set()
            return wait()

        self._monkeypatch.setattr(state, "wait", observe)
        threading.Thread(target=self.door._stop_when_idle, daemon=True).start()  # noqa: SLF001
        judged.wait()


def _wait_ended(pid: int) -> None:
    with contextlib.suppress(psutil.NoSuchProcess):
        psutil.Process(pid).wait(_WAIT)


def _wait_saved(directory: pathlib.Path) -> None:
    deadline = time.monotonic() + _WAIT
    while not (directory / "answers.json").exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_a_worker_is_started_only_by_the_first_message(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path) as host:
        assert not host.record.exists()
        first = host.initialize()
        assert host.call(2)["result"]["pid"] == first


def test_a_later_conversation_opens_without_the_tool_implementation(tmp_path: pathlib.Path) -> None:
    def opened(host: _Host, client: str = "claude-code") -> list[Any]:
        initialized = host.initialize(client)
        host.send("tools/list", 2)
        listed = host.receive()
        assert listed["id"] == 2
        host.send("ping", 3)
        assert host.receive()["id"] == 3
        return [initialized, listed["result"]]

    def workers(host: _Host) -> int:
        return sum("start" in row for row in host.records())

    with _Host(tmp_path) as host:
        first = opened(host)
        assert workers(host) == 1
    with _Host(tmp_path) as host:
        assert opened(host) == first
        assert workers(host) == 1
        answer = host.call(4)["result"]
        assert answer["initialized"] and workers(host) == 2
        sent = [row["message"]["method"] for row in host.records() if row.get("pid") == answer["pid"]]
        assert sent == ["initialize", "notifications/initialized", "tools/call"]
        host.code.write_text("changed = True", encoding="utf-8")
    with _Host(tmp_path) as host:
        assert opened(host) != first
        assert workers(host) == 3
    with _Host(tmp_path, environment={"AGENT_TOOLKIT_DELEGATED_SESSION": "1"}) as host:
        opened(host)
        assert workers(host) == 4
    with _Host(tmp_path) as host:
        opened(host, "codex-mcp-client")
        assert workers(host) == 5


def test_an_idle_worker_stops_and_the_next_request_sees_an_initialized_one(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path, idle=0.2) as host:
        first = host.initialize()
        _wait_ended(first)
        answer = host.call(2)
        assert answer["result"]["pid"] != first and answer["result"]["initialized"]
        sent = [row["message"]["method"] for row in host.records() if row.get("pid") == answer["result"]["pid"]]
        assert sent == ["initialize", "notifications/initialized", "tools/call"]


def test_a_connection_that_refused_the_handshake_works_after_the_worker_stops(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    envelope = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
    with _LocalHost(tmp_path, monkeypatch) as host:
        host.send("server/discover", 1, _meta=envelope)
        first = host.receive()["result"]["pid"]
        host.send("initialize", 2)
        refused = host.receive()
        assert (refused["id"], refused["error"]["code"]) == (2, -32600)
        with host.door._state:  # noqa: SLF001
            host.door._state.wait_for(lambda: not host.door._pending)  # noqa: SLF001
        host.pass_idle_limit()
        _wait_ended(first)
        host.send("tools/call", 3, name="list", _meta=envelope)
        second = host.receive()["result"]["pid"]
        assert second != first
        sent = [row["message"]["method"] for row in host.records() if row.get("pid") == second]
        assert sent == ["tools/call"]


def test_a_handshake_after_a_saved_discovery_does_not_refuse_the_following_calls(tmp_path: pathlib.Path) -> None:
    envelope = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
    with _Host(tmp_path) as host:
        host.send("server/discover", 1, _meta=envelope)
        saved = host.receive()["result"]
        _wait_saved(tmp_path)
    with _Host(tmp_path) as host:
        host.send("server/discover", 1, _meta=envelope)
        assert host.receive()["result"] == saved
        host.send("initialize", 2)
        handshaken = host.receive()["result"]["pid"]
        assert handshaken != saved["pid"]
        host.send("tools/call", 3, name="echo", _meta=envelope)
        worker = host.receive()["result"]["pid"]
        assert worker != handshaken
        _wait_ended(handshaken)
        host.send("tools/call", 4, name="echo", _meta=envelope)
        assert host.receive()["result"]["pid"] == worker


def test_a_call_sent_as_soon_as_the_handshake_is_answered_is_not_refused(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = tmp_path / "worker.py"
    worker.write_text(_WORKER, encoding="utf-8")
    answers = mcp_answers.Answers(tmp_path / "plugin", {}, tmp_path / "answers.json")
    door = mcp_door.Door([sys.executable, str(worker), str(tmp_path / "worker.jsonl")], answers=answers)
    written: queue.Queue[dict[str, Any]] = queue.Queue()
    envelope = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "echo", "_meta": envelope}}

    def write(line: bytes) -> None:
        answer = json.loads(line)
        written.put(answer)
        if answer["id"] == 1:
            door._receive(json.dumps(call).encode())  # noqa: SLF001

    monkeypatch.setattr(door, "_write", write)
    before = set(threading.enumerate())
    try:
        door._receive(b'{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}')  # noqa: SLF001
        assert written.get(timeout=_WAIT)["id"] == 1
        answer = written.get(timeout=_WAIT)
        assert answer["id"] == 2 and "result" in answer
    finally:
        if (running := door._worker) is not None:  # noqa: SLF001
            running.stop()
        for thread in set(threading.enumerate()) - before:
            thread.join(_WAIT)


def test_a_running_request_keeps_the_worker_beyond_the_idle_limit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _LocalHost(tmp_path, monkeypatch) as host:
        first = host.initialize()
        host.send("tools/call", 2, name="slow")
        host.pass_idle_limit()
        assert host.call(3)["result"]["pid"] == first


def test_a_worker_that_ends_during_a_request_leaves_the_outcome_unknown(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path) as host:
        first = host.initialize()
        message = host.call(2, "crash")["error"]["message"]
        assert "tools/call(crash)の成否を確定できません" in message and "終了コード7" in message
        assert "再送せず" in message
        assert host.call(3)["result"]["pid"] != first


def test_a_first_request_that_ends_the_worker_leaves_the_outcome_unknown(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path) as host:
        host.send("tools/call", 1, name="crash", _meta={"io.modelcontextprotocol/protocolVersion": "2026-07-28"})
        message = host.receive()["error"]["message"]
        assert [row["message"]["params"]["name"] for row in host.records() if "message" in row] == ["crash"]
        assert "tools/call(crash)の成否を確定できません" in message and "再送せず" in message


def test_a_worker_that_cannot_be_created_has_executed_nothing(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path, interpreter=str(tmp_path / "missing")) as host:
        message = host.call(2)["error"]["message"]
        assert "tools/callは実行していません" in message and "`atk agents`" in message


def test_the_next_request_works_after_a_worker_that_ended_at_startup(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path, idle=0.2) as host:
        _wait_ended(host.initialize())
        (tmp_path / "broken").touch()
        assert "error" in host.call(2)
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


def test_closed_input_does_not_wait_for_an_agent_result_that_nobody_reads(tmp_path: pathlib.Path) -> None:
    with _Host(tmp_path, leave=3600) as host:
        first = host.initialize()
        host.send("tools/call", 2, name="atk_agents")
        assert host.process.stdin is not None
        host.process.stdin.close()
        assert host.process.wait(timeout=_WAIT) == 0
        _wait_ended(first)


def test_the_door_starts_without_the_prepared_environment(tmp_path: pathlib.Path) -> None:
    code = (
        "import pathlib, sys; from agent_toolkit._agents_server import mcp_door; sys.exit(mcp_door.run([], pathlib.Path('.')))"
    )
    environment = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT") if name in os.environ}
    environment |= {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "PYTHONPATH": str(_PLUGIN_ROOT)}
    result = subprocess.run(
        [sys.executable, "-S", "-c", code],
        input=b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n',
        capture_output=True,
        env=environment,
        cwd=tmp_path,
        check=False,
        timeout=_WAIT,
    )
    assert result.returncode == 0, result.stderr.decode()
    assert json.loads(result.stdout) == {"jsonrpc": "2.0", "id": 1, "result": {}}
