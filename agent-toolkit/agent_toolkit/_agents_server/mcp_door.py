"""MCPホストの標準入出力と、ツールを実行するプロセス（`mcp_worker.py`）をつなぐ。  pyfltr: allow-comment

ツールの実装は読み込みだけで約100MBを使い、開いている会話の数だけ増えるため、使わない間は止める。
担当は別のプロセスで動き、状態はDBにあるので、ツールのプロセスが終わっても担当と結果は失われない。
会話を開いた時の初期化と一覧には保存した応答（`mcp_answers.py`）を返し、最初のツールの呼び出しまで実装を読み込まない。
本モジュールは標準ライブラリだけで動く。
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from agent_toolkit._agents_server.mcp_answers import Answers
from agent_toolkit._common import runtime_environment, storage_locations

IDLE_SECONDS = 300.0
"""処理中の要求がないまま、ツールのプロセスを残す時間。  pyfltr: allow-comment"""
_EXIT_SECONDS = 10.0
_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"


class _Request(NamedTuple):
    worker: _Worker
    message: Mapping[str, Any]
    key: str | None

    @property
    def label(self) -> str:
        params = self.message.get("params")
        tool = params.get("name") if isinstance(params, dict) else None
        return f"{self.message['method']}({tool})" if tool else str(self.message["method"])


class _Worker:
    """ツールを実行する1つのプロセス。標準入力を閉じると、応答を返し終えてから終わる。  pyfltr: allow-comment"""

    def __init__(self, command: Sequence[str]) -> None:
        # 時間上限なし: MCPの接続の間、使われる限り動く。止める時の上限は`stop`が持つ。  # pyfltr: allow-comment
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.replayed: set[str] = set()
        self.answered = False
        self.answering: str | int | None = None
        """応答をホストへ渡している途中の要求。渡し終えるまで、応答待ちの一覧にも残る。  pyfltr: allow-comment"""
        self.handshake_free: bool | None = None
        """初期化を使わない方式の接続か。最初の要求で決まり、それまでは空にする。  pyfltr: allow-comment"""

    def send(self, message: Mapping[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
        self.process.stdin.flush()

    def close_input(self) -> None:
        assert self.process.stdin is not None
        with contextlib.suppress(OSError):
            self.process.stdin.close()

    def stop(self) -> None:
        self.close_input()
        for end in (self.process.terminate, self.process.kill):
            try:
                self.process.wait(_EXIT_SECONDS)
                return
            except subprocess.TimeoutExpired:
                end()
        self.process.wait()


class Door:
    def __init__(self, command: Sequence[str], *, answers: Answers, idle_seconds: float = IDLE_SECONDS) -> None:
        self._command = command
        self._answers = answers
        self._idle_seconds = idle_seconds
        self._state = threading.Condition()
        self._output = threading.Lock()
        self._worker: _Worker | None = None
        self._pending: dict[str | int, _Request] = {}
        self._initialize: dict[str, Any] | None = None
        self._initialized: dict[str, Any] | None = None
        self._used_at = time.monotonic()
        self._closed = False

    def run(self) -> int:
        received = 0

        def interrupt(number: int, _frame: Any) -> None:
            nonlocal received
            received = number
            raise KeyboardInterrupt

        for number in (signal.SIGINT,) if os.name == "nt" else (signal.SIGINT, signal.SIGTERM):
            signal.signal(number, interrupt)
        threading.Thread(target=self._stop_when_idle, daemon=True).start()
        try:
            with os.fdopen(os.dup(0), "rb") as stream:
                for line in stream:
                    if line.strip():
                        self._receive(line)
            with self._state:
                self._state.wait_for(lambda: not self._pending, timeout=_EXIT_SECONDS)
            return 0
        except KeyboardInterrupt:
            return 128 + (received or signal.SIGINT)
        finally:
            with self._state:
                self._closed = True
                worker, self._worker = self._worker, None
                self._state.notify_all()
            if worker is not None:
                if received:
                    worker.process.terminate()
                worker.stop()

    def _receive(self, line: bytes) -> None:
        try:
            message = json.loads(line)
        except ValueError as error:
            self._answer(None, -32700, f"MCPメッセージをJSONとして解釈できません: {error}")
            return
        if not isinstance(message, dict):
            self._answer(None, -32600, "MCPメッセージはJSON objectで指定する")
            return
        identifier, method = message.get("id"), message.get("method")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        expects_answer = isinstance(method, str) and isinstance(identifier, (str, int)) and not isinstance(identifier, bool)
        key = self._answers.key(message) if expects_answer else None
        with self._state:
            if method == "initialize":
                self._initialize = message
            elif method == "notifications/initialized":
                self._initialized = message
            idle = self._worker is None or self._worker.process.poll() is not None
            if key is not None and (result := self._answers.find(key)) is not None:
                self._reply(identifier, result)
                return
            if idle and method == "ping" and expects_answer:
                self._reply(identifier, {})
                return
            if idle and not expects_answer:
                # 初期化の通知は実装を始める時に送り、ほかの通知は届ける相手の処理がない。  # pyfltr: allow-comment
                return
            self._used_at = time.monotonic()
            try:
                handshake_free = _handshake_free(params)
                if handshake_free:
                    self._retire_handshaken()
                worker = self._running(replay=method != "initialize" and not handshake_free)
                if expects_answer:
                    if worker.handshake_free is None:
                        worker.handshake_free = handshake_free
                    self._pending[identifier] = _Request(worker, message, key)
                worker.send(message)
            except OSError as error:
                self._pending.pop(identifier, None)
                failure = f"{type(error).__name__}: {error}"
            else:
                failure = None
                if method == "notifications/cancelled":
                    self._pending.pop(params.get("requestId"), None)
        if failure is not None and expects_answer:
            self._answer(
                identifier,
                -32000,
                _not_executed(str(method), failure),
            )

    def _retire_handshaken(self) -> None:
        """`initialize`で始まった実装を、初期化を使わない要求の前に手放す。  pyfltr: allow-comment

        その要求を断る実装を、使われる限り残してしまうため。最初の`server/discover`へ保存した応答を返した後、
        ホストが試した`initialize`で実装が始まると起こる。
        """
        worker = self._worker
        # ホストは、応答待ちの一覧から外れる前に応答を読み、次の要求を送ることがある。  # pyfltr: allow-comment
        if worker is None or worker.handshake_free is not False or self._pending.keys() - {worker.answering}:
            return
        self._worker = None
        threading.Thread(target=worker.stop, daemon=True).start()

    def _running(self, *, replay: bool) -> _Worker:
        if self._worker is not None and self._worker.process.poll() is None:
            return self._worker
        self._worker = worker = _Worker(self._command)
        threading.Thread(target=self._relay, args=(worker,), daemon=True).start()
        if replay and self._initialize is not None:
            identifier = f"door-{uuid.uuid4().hex}"
            worker.replayed.add(identifier)
            worker.handshake_free = False
            worker.send({**self._initialize, "id": identifier})
            if self._initialized is not None:
                worker.send(self._initialized)
        return worker

    def _relay(self, worker: _Worker) -> None:
        assert worker.process.stdout is not None
        with contextlib.suppress(OSError, ValueError), worker.process.stdout:
            for line in worker.process.stdout:
                worker.answered = True
                answer = _answered(line)
                identifier = answer.get("id")
                if identifier in worker.replayed:
                    continue
                with self._state:
                    worker.answering = identifier
                self._write(line)
                with self._state:
                    worker.answering = None
                    self._used_at = time.monotonic()
                    request = self._pending.pop(identifier, None)
                    self._state.notify_all()
                if request is None or request.key is None or not isinstance(result := answer.get("result"), dict):
                    continue
                # 応答を作る間に配布物が替わっていれば、どちらの中身の応答か分からない。  # pyfltr: allow-comment
                if self._answers.key(request.message) == request.key:
                    self._answers.save(request.key, result)
        code = worker.process.wait()
        with self._state:
            if self._worker is worker:
                self._worker = None
            lost = {identifier: request for identifier, request in self._pending.items() if request.worker is worker}
            for identifier in lost:
                del self._pending[identifier]
            self._state.notify_all()
            if self._closed:
                return
        for identifier, request in lost.items():
            label = request.label
            if not worker.answered:
                # 初期化の応答も出さずに終わったプロセスは、どの要求も始めていない。  # pyfltr: allow-comment
                self._answer(identifier, -32000, _not_executed(label, f"終了コード{code}"))
                continue
            self._answer(
                identifier,
                -32000,
                f"MCPのツールを動かすプロセスが応答の前に終わり（終了コード{code}）、{label}の成否を確定できません。\n"
                "次の操作: 再送せず、`atk agents list`と`atk agents show <session_id>`で状態を確かめる。"
                "動いている担当と結果は失われない",
            )

    def _stop_when_idle(self) -> None:
        while True:
            with self._state:
                remaining = self._used_at + self._idle_seconds - time.monotonic()
                self._state.wait(max(remaining, 0.0) if self._worker is not None and not self._pending else self._idle_seconds)
                if self._closed:
                    return
                if self._pending or self._worker is None or time.monotonic() - self._used_at < self._idle_seconds:
                    continue
                worker, self._worker = self._worker, None
                worker.close_input()
            worker.stop()

    def _reply(self, identifier: Any, result: Mapping[str, Any]) -> None:
        payload = {"jsonrpc": "2.0", "id": identifier, "result": result}
        self._write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")

    def _answer(self, identifier: str | int | None, code: int, message: str) -> None:
        payload = {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}}
        self._write(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")

    def _write(self, line: bytes) -> None:
        with self._output:
            frame = memoryview(line)
            while frame:
                frame = frame[os.write(1, frame) :]


def _not_executed(label: str, reason: str) -> str:
    return (
        f"MCPのツールを動かすプロセスを始められず、{label}は実行していません（{reason}）。\n"
        "次の操作: 同じ操作を`atk agents`で行う。更新で古い配布物が消えた後も続く時は、新しい会話を開くと直る"
    )


def _handshake_free(params: Mapping[str, Any]) -> bool:
    """2026-07-28の版からの、初期化を使わない方式の要求かを返す。  pyfltr: allow-comment

    ツールのプロセスは、最初に受けた要求で接続の方式を決め、以後はもう一方の方式の要求を断る。
    この方式の会話でも、ホストが先に`initialize`を試して断られていることがあるので、要求の形で見分ける。
    """
    metadata = params.get("_meta")
    return isinstance(metadata, dict) and _PROTOCOL_VERSION in metadata


def _answered(line: bytes) -> dict[str, Any]:
    try:
        message = json.loads(line)
    except ValueError:
        return {}
    return message if isinstance(message, dict) and "method" not in message else {}


def run(command: Sequence[str], root: pathlib.Path) -> int:
    environment = dict(os.environ)
    environment.setdefault("USERPROFILE" if os.name == "nt" else "HOME", str(storage_locations.process_home()))
    # 呼出元の環境を渡せば、保存先は標準ライブラリだけで決まる。渡さなければ`platformdirs`が要る。  # pyfltr: allow-comment
    with runtime_environment.bind(runtime_environment.CallerContext(environment, pathlib.Path.cwd())):
        answers = Answers(root, environment)
    return Door(command, answers=answers).run()
