"""OpenSSHの`ControlMaster`を使えない接続元（Windows）で、`atk serve`のSSH接続を接続先ごとに1本へ集約する。



接続先ごとに1本のsshで多重化サーバー（`ssh_mux_server.py`）を常駐させ、各コマンドをその上の論理チャネルで実行する。
`path`は接続口を表す文字列（以下、接続口）を返し、呼び出し側はPOSIXの`ControlPath`と同じく
`ssh_transport.client_options`でsshのコマンド行へ入れる。
`create_process`と`run`は、接続口を含むsshのコマンド行をチャネルへ置き換え、含まないコマンド行はそのまま起動する。

接続口は1本の接続に対応し、その接続が終わった後に同じ接続口で始めた要求は別の接続で実行しない（POSIXの`ProxyCommand=false`と同じ）。
新しい接続は次の`path`だけが作る。
失敗の終了コードと標準エラーは、直接のsshの接続失敗と区別に合わせる。

- `open`の要求を書き込む前に接続が終わっていた要求は、未実行として終了コード255と未送信の診断で終える。
- `open`を書き込んだ後に終了を受け取る前に接続が終わった要求は、成否不明として終了コード255と、
  共有の接続が閉じたときのOpenSSHの文言（`Shared connection to <host> closed.`）で終える。

チャネルが1つもない状態が`idle_timeout`秒続くと接続を閉じる。常駐のチャネルがある間は保つ。
多重化サーバーの本体はsshのコマンド行ではなく標準入力の1行目でbase64として渡し、cmd.exeの1行の上限と記号の制約を避ける。
接続先から接続元への出力に流量の制御はなく、受け取った出力は呼び出し側が読むまで接続元のメモリーに置く。
pyfltr: allow-comment(判断の理由)
"""

import asyncio
import base64
import contextlib
import itertools
import json
import pathlib
import subprocess
import threading
import time
import typing

from agent_toolkit._atk.ssh import remote
from agent_toolkit._common.process_tree import CommandTimeoutError, ProcessCancelled, cancellation_requested, close_pipes

TOKEN_PREFIX = "atk-ssh-mux:"
_SSH_FAILED = 255
_FRAME_LIMIT = 4 * 1024 * 1024
_INPUT_CHUNK = 48 * 1024
_STDERR_TAIL = 4096
_STOP_GRACE = 2.0
_SYNC_POLL = 0.1
_CONNECTION_OPTIONS = (*remote.SSH_SESSION_OPTIONS, "-o", "ClearAllForwardings=yes")
_SSH_OPTIONS_WITH_VALUE = frozenset({"-S", "-o", "-F", "-i", "-p", "-l", "-J"})

type CommandCandidates = typing.Callable[[str, float], typing.AsyncGenerator[tuple[list[str], str | None]]]

_registry: dict[str, _Connection] = {}
_registry_lock = threading.Lock()
_tokens = itertools.count(1)


def is_token(socket: str | None) -> bool:
    return socket is not None and socket.startswith(TOKEN_PREFIX)


def server_source() -> bytes:
    return pathlib.Path(__file__).with_name("ssh_mux_server.py").read_bytes()


def route(cmd: typing.Sequence[str]) -> tuple[str, str, str] | None:
    if len(cmd) < 3 or cmd[0] != "ssh" or cmd[1] != "-S" or not is_token(cmd[2]):
        return None
    index = 1
    while index < len(cmd):
        argument = cmd[index]
        if argument == "--":
            index += 1
            break
        if argument in _SSH_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if argument.startswith("-"):
            raise ValueError(f"集約した接続では扱えないsshのオプションです: {argument}")
        break
    if index >= len(cmd) - 1:
        raise ValueError("集約した接続へ渡すsshのコマンド行に、接続先かコマンドがありません")
    return cmd[2], cmd[index], " ".join(cmd[index + 1 :])


def _not_sent(host: str) -> bytes:
    return f"atk-ssh-mux: the shared connection to {host} had closed; the command was not sent\n".encode()


def _result_unknown(host: str, tail: bytes) -> bytes:
    return (
        f"Shared connection to {host} closed.\n"
        "atk-ssh-mux: the shared connection closed before the command finished; the result is unknown\n"
    ).encode() + tail


class _ChannelInput:
    def __init__(self, process: MuxProcess) -> None:
        self._process = process
        self._closing = False

    def write(self, data: bytes) -> None:
        if self._closing:
            return
        for start in range(0, len(data), _INPUT_CHUNK):
            self._process.send("in", d=base64.b64encode(data[start : start + _INPUT_CHUNK]).decode("ascii"))

    async def drain(self) -> None:
        connection = self._process.connection
        if connection is None or self._process.returncode is not None or not connection.alive:
            raise ConnectionResetError("集約したSSH接続のチャネルは終了しました")
        await connection.drain()

    def close(self) -> None:
        if not self._closing:
            self._closing = True
            self._process.send("eof")

    def is_closing(self) -> bool:
        return self._closing or self._process.returncode is not None


class MuxProcess:
    def __init__(self, connection: _Connection | None, number: int, *, use_stdin: bool, limit: int) -> None:
        self.connection = connection
        self.number = number
        self.pid: int | None = None
        self.returncode: int | None = None
        self.stdin = _ChannelInput(self) if use_stdin else None
        self.stdout = asyncio.StreamReader(limit=limit)
        self.stderr = asyncio.StreamReader(limit=limit)
        self._exited: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    def send(self, kind: typing.Literal["open", "in", "eof", "kill"], **fields: object) -> None:
        if self.connection is not None and self.returncode is None:
            self.connection.send(kind, self.number, **fields)

    def feed(self, kind: typing.Literal["out", "err"], data: bytes) -> None:
        if self.returncode is None:
            (self.stdout if kind == "out" else self.stderr).feed_data(data)

    def finish(self, code: int, diagnostic: bytes = b"") -> None:
        if self.returncode is not None:
            return
        if diagnostic:
            self.stderr.feed_data(diagnostic)
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.returncode = code
        self._exited.set_result(code)

    async def wait(self) -> int:
        return await asyncio.shield(self._exited)

    def terminate(self) -> None:
        self.send("kill", sig="term")

    def kill(self) -> None:
        self.send("kill", sig="kill")

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:  # noqa: A002  # asyncioの公開引数とそろえる
        if self.stdin is not None:
            if input:
                self.stdin.write(input)
                with contextlib.suppress(ConnectionResetError):
                    await self.stdin.drain()
            self.stdin.close()
        stdout, stderr = await asyncio.gather(self.stdout.read(), self.stderr.read())
        await self.wait()
        return stdout, stderr


class _Connection:
    def __init__(
        self, host: str, process: asyncio.subprocess.Process, idle_timeout: float, stopping: set[asyncio.Task[None]]
    ) -> None:
        self.host = host
        self.token = f"{TOKEN_PREFIX}{next(_tokens)}"
        self._stop_task: asyncio.Task[None] | None = None
        self.loop = asyncio.get_running_loop()
        self._process = process
        self._stopping = stopping
        self._idle_timeout = idle_timeout
        self._channels: dict[int, MuxProcess] = {}
        self._numbers = itertools.count(1)
        self._idle: asyncio.TimerHandle | None = None
        self._stderr_tail = bytearray()
        self._reader = asyncio.create_task(self._read())
        self._stderr_reader = asyncio.create_task(self._read_stderr())
        with _registry_lock:
            _registry[self.token] = self
        self._schedule_idle()

    @classmethod
    async def start(
        cls, host: str, argv: list[str], timeout: float, idle_timeout: float, stopping: set[asyncio.Task[None]]
    ) -> _Connection:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_FRAME_LIMIT,
            creationflags=remote.SSH_CREATIONFLAGS,
        )
        try:
            assert process.stdin is not None and process.stdout is not None
            try:
                process.stdin.write(base64.b64encode(server_source()) + b"\n")
                await process.stdin.drain()
                ready = await asyncio.wait_for(_wait_ready(process.stdout), timeout)
            except TimeoutError:
                raise CommandTimeoutError(argv, timeout) from None
            except ConnectionResetError, BrokenPipeError:
                ready = False
            if not ready:
                await _stop(process, close=False)
                assert process.stderr is not None
                stderr = await process.stderr.read()
                raise subprocess.CalledProcessError(process.returncode or _SSH_FAILED, argv, b"", stderr)
        except BaseException:
            task = asyncio.create_task(_stop(process))
            stopping.add(task)
            task.add_done_callback(stopping.discard)
            await asyncio.shield(task)
            raise
        return cls(host, process, idle_timeout, stopping)

    def send(self, kind: typing.Literal["open", "in", "eof", "kill"], channel: int, **fields: object) -> None:
        if not self.alive:
            return
        assert self._process.stdin is not None
        frame = {"t": kind, "c": channel, **fields}
        self._process.stdin.write(json.dumps(frame, separators=(",", ":")).encode("ascii") + b"\n")

    async def drain(self) -> None:
        assert self._process.stdin is not None
        await self._process.stdin.drain()

    def open(self, command: str, *, use_stdin: bool, limit: int) -> MuxProcess:
        if not self.alive:
            return finished(self.host, use_stdin=use_stdin, limit=limit)
        process = MuxProcess(self, next(self._numbers), use_stdin=use_stdin, limit=limit)
        self._channels[process.number] = process
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        self.send("open", process.number, cmd=command, stdin=use_stdin)
        return process

    def _schedule_idle(self) -> None:
        if self.alive and not self._channels and self._idle is None:
            self._idle = self.loop.call_later(self._idle_timeout, self.close)

    async def _read(self) -> None:
        assert self._process.stdout is not None
        try:
            while line := await self._process.stdout.readline():
                with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
                    self._dispatch(json.loads(line))
        except ValueError, OSError:
            pass
        finally:
            self.close()
            for channel in self._channels.values():
                channel.finish(_SSH_FAILED, _result_unknown(self.host, bytes(self._stderr_tail)))
            self._channels.clear()

    def _dispatch(self, frame: dict[str, typing.Any]) -> None:
        channel = self._channels.get(frame["c"])
        if channel is None:
            return
        kind = frame["t"]
        if kind in ("out", "err"):
            channel.feed(kind, base64.b64decode(frame["d"]))
        elif kind == "started":
            channel.pid = frame.get("pid")
        elif kind == "exit":
            channel.finish(int(frame["code"]))
            del self._channels[channel.number]
            self._schedule_idle()

    async def _read_stderr(self) -> None:
        assert self._process.stderr is not None
        with contextlib.suppress(OSError):
            while chunk := await self._process.stderr.read(4096):
                self._stderr_tail = (self._stderr_tail + chunk)[-_STDERR_TAIL:]

    @property
    def alive(self) -> bool:
        return self._stop_task is None

    def close(self) -> asyncio.Task[None]:
        if self._stop_task is not None:
            return self._stop_task
        with _registry_lock:
            _registry.pop(self.token, None)
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None

        self._stop_task = asyncio.create_task(self._stop())
        self._stopping.add(self._stop_task)
        self._stop_task.add_done_callback(self._stopping.discard)
        return self._stop_task

    async def _stop(self) -> None:
        await _stop(self._process)
        await asyncio.gather(self._reader, self._stderr_reader, return_exceptions=True)


async def _wait_ready(stream: asyncio.StreamReader) -> bool:
    while line := await stream.readline():
        with contextlib.suppress(ValueError):
            frame = json.loads(line)
            if isinstance(frame, dict) and frame.get("t") == "ready":
                return True
    return False


async def _stop(process: asyncio.subprocess.Process, *, close: bool = True) -> None:
    if process.stdin is not None and not process.stdin.is_closing():
        process.stdin.close()
    for action in (None, process.terminate, process.kill):
        if action is not None:
            with contextlib.suppress(ProcessLookupError):
                action()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), _STOP_GRACE)
            break
    if close:
        await close_pipes(process)


def finished(host: str, *, use_stdin: bool, limit: int) -> MuxProcess:
    process = MuxProcess(None, 0, use_stdin=use_stdin, limit=limit)
    process.finish(_SSH_FAILED, _not_sent(host))
    return process


def _lookup(socket: str) -> _Connection | None:
    with _registry_lock:
        return _registry.get(socket)


async def create_process(*cmd: str, **kwargs: typing.Any) -> asyncio.subprocess.Process:
    parsed = route(cmd)
    if parsed is None:
        return await asyncio.create_subprocess_exec(*cmd, **kwargs)
    socket, host, command = parsed
    use_stdin = kwargs.get("stdin") == asyncio.subprocess.PIPE
    limit = kwargs.get("limit", 2**16)
    connection = _lookup(socket)
    channel = (
        finished(host, use_stdin=use_stdin, limit=limit)
        if connection is None
        else connection.open(command, use_stdin=use_stdin, limit=limit)
    )
    return typing.cast("asyncio.subprocess.Process", channel)


def run(cmd: list[str], *, input: bytes | None, timeout: float | None) -> subprocess.CompletedProcess[bytes]:  # noqa: A002  # subprocess.runの公開引数とそろえる
    parsed = route(cmd)
    if parsed is None:
        raise ValueError("接続口を含まないsshのコマンド行です")
    socket, host, command = parsed
    connection = _lookup(socket)
    if connection is None:
        return subprocess.CompletedProcess(cmd, _SSH_FAILED, b"", _not_sent(host))

    async def communicate() -> tuple[int, bytes, bytes]:
        channel = connection.open(command, use_stdin=input is not None, limit=2**16)
        try:
            stdout, stderr = await channel.communicate(input)
        except asyncio.CancelledError:
            channel.kill()
            raise
        assert channel.returncode is not None
        return channel.returncode, stdout, stderr

    returncode, stdout, stderr = _wait_from_thread(connection.loop, communicate(), timeout, cmd)
    return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)


def _wait_from_thread[T](
    loop: asyncio.AbstractEventLoop,
    coroutine: typing.Coroutine[typing.Any, typing.Any, T],
    timeout: float | None,
    cmd: list[str],
) -> T:
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        coroutine.close()
        raise RuntimeError("集約したSSH接続の同期の口は、イベントループのスレッドから呼べません")
    future = asyncio.run_coroutine_threadsafe(coroutine, loop)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        wait = _SYNC_POLL if deadline is None else max(0.0, min(_SYNC_POLL, deadline - time.monotonic()))
        try:
            return future.result(timeout=wait)
        except TimeoutError:
            if cancellation_requested():
                future.cancel()
                raise ProcessCancelled from None
            if deadline is not None and time.monotonic() >= deadline:
                future.cancel()
                assert timeout is not None
                raise CommandTimeoutError(cmd, timeout) from None


async def _ssh_commands(host: str, deadline: float) -> typing.AsyncGenerator[tuple[list[str], str | None]]:
    async with contextlib.aclosing(remote.mux_pythons(host, deadline)) as pythons:
        async for python in pythons:
            yield ["ssh", *_CONNECTION_OPTIONS, "--", host, *remote.mux_server_argv(python)], python


class _Peer:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.connecting: asyncio.Task[str] | None = None
        self.connection: _Connection | None = None


class MuxTransport:
    def __init__(
        self, loop: asyncio.AbstractEventLoop, *, idle_timeout: float, commands: CommandCandidates | None = None
    ) -> None:
        self._loop = loop
        self._idle_timeout = idle_timeout
        self._commands = commands or _ssh_commands
        self._peers: dict[str, _Peer] = {}
        self._stopping: set[asyncio.Task[None]] = set()
        self._closed = False

    def path(self, host: str, timeout: float) -> str:
        if self._closed:
            raise OSError("リモート接続の受付を終了しました")
        return _wait_from_thread(self._loop, self._path(host, timeout), timeout, ["ssh", host])

    async def _path(self, host: str, timeout: float) -> str:
        deadline = self._loop.time() + timeout
        peer = self._peers.setdefault(host, _Peer())
        async with peer.lock:
            if self._closed:
                raise OSError("リモート接続の受付を終了しました")
            if peer.connection is not None and peer.connection.alive:
                return peer.connection.token
            peer.connection = None
            peer.connecting = asyncio.create_task(self._connect(peer, host, deadline, timeout))
            try:
                return await peer.connecting
            except asyncio.CancelledError:
                if self._closed:
                    raise OSError("リモート接続の受付を終了しました") from None
                raise
            except remote.RemoteHelperError as error:
                raise subprocess.CalledProcessError(error.returncode, ["ssh", host], b"", str(error).encode()) from error
            finally:
                peer.connecting = None

    async def _connect(self, peer: _Peer, host: str, deadline: float, timeout: float) -> str:
        failure: subprocess.CalledProcessError | None = None
        async with contextlib.aclosing(self._commands(host, deadline)) as candidates:
            async for argv, python in candidates:
                remaining = deadline - self._loop.time()
                if remaining <= 0:
                    raise CommandTimeoutError(argv, timeout)
                try:
                    connection = await _Connection.start(host, argv, remaining, self._idle_timeout, self._stopping)
                except subprocess.CalledProcessError as error:
                    if error.returncode == _SSH_FAILED:
                        raise
                    failure = error
                    continue
                if python is not None:
                    remote.remember_python(host, python)
                if self._closed:
                    await asyncio.shield(connection.close())
                    raise OSError("リモート接続の受付を終了しました")
                peer.connection = connection
                return connection.token
        if failure is None:
            raise subprocess.CalledProcessError(_SSH_FAILED, ["ssh", host], b"", b"")
        raise failure

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _wait_from_thread(self._loop, self._stop_all(), None, ["ssh"])

    async def _stop_all(self) -> None:
        connecting = []
        for peer in self._peers.values():
            if peer.connecting is not None:
                peer.connecting.cancel()
                connecting.append(peer.connecting)
            if peer.connection is not None:
                peer.connection.close()
        self._peers.clear()
        await asyncio.gather(*connecting, return_exceptions=True)
        await asyncio.gather(*self._stopping, return_exceptions=True)
