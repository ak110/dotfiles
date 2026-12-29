from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Mapping
from typing import Any

import psutil
from agent_toolkit._common import async_operations, process_identity, process_tree
from pydantic import BaseModel, ConfigDict, model_validator
from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, CloseConnection, Ping, Pong, RejectConnection, Request, TextMessage

type RpcMessage = dict[str, Any]


class _Envelope(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    id: str | int | None = None
    method: str | None = None
    params: dict[str, Any] | None = None
    result: Any = None
    error: Any = None

    @model_validator(mode="after")
    def _reject_conflicting_response(self) -> _Envelope:
        if "result" in self.model_fields_set and "error" in self.model_fields_set:
            raise ValueError("JSON-RPC応答にresultとerrorが同時に含まれている")
        return self


class RpcChannel:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, client: bool) -> None:
        self.reader, self.writer = reader, writer
        self.codec = WSConnection(ConnectionType.CLIENT if client else ConnectionType.SERVER)
        self._messages: deque[RpcMessage] = deque()
        self._fragments: list[str] = []
        self._closed = False
        self._sending = asyncio.Lock()

    async def send(self, value: RpcMessage) -> None:
        await self._send_frame(TextMessage(data=json.dumps(value, ensure_ascii=False)))

    async def _send_frame(self, frame: TextMessage | CloseConnection | Pong) -> None:
        async with self._sending:
            if self._closed and not isinstance(frame, CloseConnection):
                raise ConnectionError("CodexのWebSocket接続が終了した")
            self.writer.write(self.codec.send(frame))
            await self.writer.drain()

    async def stop_sending(self) -> None:
        self._closed = True
        async with self._sending:
            self.writer.close()

    async def receive(self) -> RpcMessage:
        while not self._messages:
            if self._closed:
                raise EOFError("CodexのWebSocket接続が終了した")
            data = await self.reader.read(65536)
            if not data:
                self._closed = True
                raise EOFError("CodexのIPC接続が終了した")
            self.codec.receive_data(data)
            for event in self.codec.events():
                if isinstance(event, CloseConnection):
                    self._closed = True
                    with contextlib.suppress(ConnectionError):
                        await self._send_frame(event.response())
                    break
                if isinstance(event, Ping):
                    await self._send_frame(event.response())
                if isinstance(event, TextMessage):
                    self._fragments.append(event.data)
                    if event.message_finished:
                        self._messages.append(
                            _Envelope.model_validate_json("".join(self._fragments)).model_dump(exclude_unset=True)
                        )
                        self._fragments.clear()
        return self._messages.popleft()

    async def handshake(self, *, token: str | None = None) -> None:
        if self.codec.client:
            self.writer.write(self.codec.send(Request(host="localhost", target="/")))
            await self.writer.drain()
        while True:
            data = await self.reader.read(65536)
            if not data:
                raise EOFError("CodexのIPC handshakeが終了した")
            self.codec.receive_data(data)
            for event in self.codec.events():
                if isinstance(event, RejectConnection):
                    raise ConnectionError(f"CodexがIPC接続を拒否した: HTTP {event.status_code}")
                if isinstance(event, AcceptConnection):
                    return
                if isinstance(event, Request):
                    values = [value for name, value in event.extra_headers if name.lower() == b"authorization"]
                    expected = f"Bearer {token}".encode("ascii") if token is not None else None
                    if expected is None or len(values) != 1 or not secrets.compare_digest(values[0], expected):
                        self.writer.write(self.codec.send(RejectConnection(status_code=401)))
                        await self.writer.drain()
                        raise PermissionError("Codex中継接続の起動トークンが一致しない")
                    self.writer.write(self.codec.send(AcceptConnection()))
                    await self.writer.drain()
                    return


@contextlib.asynccontextmanager
async def accept_tui(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, token: str, *, timeout: float
) -> AsyncGenerator[RpcChannel]:
    try:
        channel = RpcChannel(reader, writer, client=False)
        try:
            async with asyncio.timeout(timeout):
                await channel.handshake(token=token)
        except TimeoutError as error:
            raise TimeoutError("TUIの接続") from error
        yield channel
    finally:
        writer.close()

        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()


@contextlib.asynccontextmanager
async def native_proxy(binary: str, environment: Mapping[str, str], *, timeout: float) -> AsyncGenerator[RpcChannel]:
    process = await asyncio.create_subprocess_exec(
        binary,
        "app-server",
        "proxy",
        env=dict(environment),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    identity = None
    stderr = None
    try:
        try:
            identity = psutil.Process(process.pid)
            process_identity.start_id(identity)
        except psutil.NoSuchProcess:
            pass
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        stderr = asyncio.create_task(process.stderr.read())
        channel = RpcChannel(process.stdout, process.stdin, client=True)
        try:
            async with asyncio.timeout(timeout):
                await channel.handshake()
        except TimeoutError as error:
            raise TimeoutError("制御用プロキシの接続") from error
        except EOFError as error:
            await process.wait()
            diagnostic = (await stderr).decode("utf-8", errors="replace").strip()
            raise ConnectionError(f"Codexの制御用プロキシへ接続できない: {diagnostic or process.returncode}") from error
        try:
            yield channel
        finally:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(timeout):
                    await channel.stop_sending()
    finally:
        await async_operations.finish_task(asyncio.create_task(_reclaim_proxy(process, identity, stderr)))


async def _reclaim_proxy(
    process: asyncio.subprocess.Process, identity: psutil.Process | None, stderr: asyncio.Task[bytes] | None
) -> None:
    try:
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), process_tree.RECLAIM_TIMEOUT_SECONDS)
            except TimeoutError:
                result = await asyncio.to_thread(process_tree.stop_tree, identity)
                process_tree.log_residual(result.descriptions(), context="Codex control proxy")
                try:
                    await asyncio.wait_for(process.wait(), process_tree.RECLAIM_TIMEOUT_SECONDS)
                except TimeoutError as error:
                    raise TimeoutError("制御用プロキシの終了待機") from error
        # wait()は子の終了で戻り、パイプのトランスポートはEOFを処理してから閉じる。
        # 閉じる前にイベントループが終わると、破棄時にWindowsのProactorがValueErrorを出す。
        # pyfltr: allow-comment(外部制約)
        readers: list[Awaitable[bytes]] = [process.stdout.read()] if process.stdout is not None else []
        if stderr is not None:
            readers.append(stderr)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.gather(*readers, return_exceptions=True), process_tree.RECLAIM_TIMEOUT_SECONDS)
    finally:
        if stderr is not None:
            stderr.cancel()
            await asyncio.gather(stderr, return_exceptions=True)
