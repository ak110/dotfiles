"""接続先には標準ライブラリしかない前提のため、標準ライブラリだけを使い、`agent_toolkit`を読み込まない。
pyfltr: allow-comment(外部制約)
"""

import base64
import contextlib
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from typing import Literal

_CHUNK = 65536
_SIGNAL_EXIT = 255
_SPAWN_FAILED = 127
_STOP_GRACE = 0.3


def parse_frame(line: bytes) -> dict:
    frame = json.loads(line)
    if not isinstance(frame, dict) or not isinstance(frame.get("t"), str) or not isinstance(frame.get("c"), int):
        raise ValueError("frame")
    if frame["t"] == "open" and not isinstance(frame.get("cmd"), str):
        raise ValueError("frame")
    if frame["t"] == "in" and not isinstance(frame.get("d"), str):
        raise ValueError("frame")
    return frame


def encode_frame(kind: str, channel: int, **fields: object) -> bytes:
    return json.dumps({"t": kind, "c": channel, **fields}, separators=(",", ":")).encode("ascii") + b"\n"


def exit_code(returncode: int) -> int:
    return _SIGNAL_EXIT if returncode < 0 else returncode


class _Output:
    def __init__(self, stream) -> None:
        self._stream = stream
        self._lock = threading.Lock()

    def send(self, kind: Literal["ready", "started", "out", "err", "exit"], channel: int, **fields: object) -> None:
        data = encode_frame(kind, channel, **fields)
        with self._lock, contextlib.suppress(OSError, ValueError):
            self._stream.write(data)
            self._stream.flush()


def _shell_command(command: str) -> dict:
    if os.name == "nt":
        return {"args": command, "shell": True, "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"args": command, "shell": True, "executable": os.environ.get("SHELL") or "/bin/sh", "start_new_session": True}


def _stop_tree(process: subprocess.Popen, force: bool) -> None:
    if os.name == "nt":
        if process.poll() is not None:
            return
        subprocess.run(
            ["taskkill", "/T", *(["/F"] if force else []), "/PID", str(process.pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    with contextlib.suppress(OSError):
        os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)


class _Channel:
    def __init__(self, number: int, output: _Output, channels: dict, command: str, use_stdin: bool) -> None:
        self.number = number
        self._output = output
        self._channels = channels
        self._inputs: queue.Queue = queue.Queue()
        self.process = subprocess.Popen(
            stdin=subprocess.PIPE if use_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_shell_command(command),
        )
        self._use_stdin = use_stdin
        output.send("started", number, pid=self.process.pid)

    def start(self) -> None:
        readers = [
            threading.Thread(target=self._pump, args=(self.process.stdout, "out"), daemon=True),
            threading.Thread(target=self._pump, args=(self.process.stderr, "err"), daemon=True),
        ]
        for reader in readers:
            reader.start()
        if self._use_stdin:
            threading.Thread(target=self._feed, daemon=True).start()
        self.finished = threading.Thread(target=self._finish, args=(readers,), daemon=True)
        self.finished.start()

    def _pump(self, stream, kind: Literal["out", "err"]) -> None:
        with stream:
            while True:
                try:
                    chunk = stream.read1(_CHUNK)
                except OSError, ValueError:
                    return
                if not chunk:
                    return
                self._output.send(kind, self.number, d=base64.b64encode(chunk).decode("ascii"))

    def _feed(self) -> None:
        stream = self.process.stdin
        assert stream is not None
        while True:
            data = self._inputs.get()
            if data is None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()
                return
            with contextlib.suppress(OSError, ValueError):
                stream.write(data)
                stream.flush()

    def _finish(self, readers: list) -> None:
        for reader in readers:
            reader.join()
        self._output.send("exit", self.number, code=exit_code(self.process.wait()))
        self._channels.pop(self.number, None)
        self.close_input()

    def write(self, data: bytes) -> None:
        self._inputs.put(data)

    def close_input(self) -> None:
        self._inputs.put(None)


def serve(source, sink) -> None:
    output = _Output(sink)
    channels: dict = {}
    output.send("ready", 0, v=1)
    try:
        _dispatch(source, output, channels)
    finally:
        remaining = list(channels.values())
        for channel in remaining:
            _stop_tree(channel.process, False)
            channel.close_input()
        deadline = time.monotonic() + _STOP_GRACE
        for channel in remaining:
            channel.finished.join(max(0, deadline - time.monotonic()))
            if os.name != "nt" and not channel.finished.is_alive():
                try:
                    while time.monotonic() < deadline:
                        os.killpg(channel.process.pid, 0)
                        time.sleep(0.01)
                except ProcessLookupError:
                    continue
            _stop_tree(channel.process, True)
        deadline = time.monotonic() + _STOP_GRACE
        for channel in remaining:
            channel.finished.join(max(0, deadline - time.monotonic()))


def _dispatch(source, output: _Output, channels: dict) -> None:
    for line in iter(source.readline, b""):
        try:
            frame = parse_frame(line)
        except ValueError:
            continue
        number, kind = frame["c"], frame["t"]
        if kind == "open":
            try:
                opened = _Channel(number, output, channels, frame["cmd"], bool(frame.get("stdin")))
            except OSError as error:
                output.send("err", number, d=base64.b64encode(f"atk-ssh-mux: {error}\n".encode()).decode("ascii"))
                output.send("exit", number, code=_SPAWN_FAILED)
                continue
            channels[number] = opened
            opened.start()
            continue
        channel = channels.get(number)
        if channel is None:
            continue
        if kind == "in":
            channel.write(base64.b64decode(frame["d"]))
        elif kind == "eof":
            channel.close_input()
        elif kind == "kill":
            _stop_tree(channel.process, frame.get("sig") == "kill")


if __name__ == "__main__":
    serve(sys.stdin.buffer, sys.stdout.buffer)
