import asyncio
import contextlib
import pathlib
import signal
import typing

import pytest

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import cli as serve
from agent_toolkit._testing.serve_support import _bind_target, _held_port


@pytest.mark.parametrize("path", ["/api/events", "/api/plans/events", "/api/sessions/events"])
@pytest.mark.asyncio
async def test_serve_stops_promptly_while_sse_client_is_connected(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    handlers: dict[int, tuple[typing.Callable[[str], None], str]] = {}
    loop = asyncio.get_running_loop()

    def add_signal_handler(sig: int, callback: typing.Callable[[str], None], signal_name: str, **kwargs: object) -> None:
        del kwargs
        handlers[sig] = (callback, signal_name)

    monkeypatch.setattr(loop, "add_signal_handler", add_signal_handler)
    monkeypatch.setattr(serve.stop_report, "arm", lambda _loop: None)
    with _held_port() as (held, port):
        server = asyncio.create_task(serve._serve(tmp_path, config.ServeConfig("127.0.0.1", port), bind=_bind_target(held)))
        reader: asyncio.StreamReader | None = None
        writer: asyncio.StreamWriter | None = None
        try:
            for _ in range(200):
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            assert reader is not None and writer is not None
            writer.write(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept: text/event-stream\r\n\r\n".encode())
            await writer.drain()
            status_line = await reader.readline()
            assert status_line.startswith(b"HTTP/1.1 200")

            callback, signal_name = handlers[signal.SIGTERM]
            callback(signal_name)
            started = loop.time()
            await server

            assert loop.time() - started < 5
        finally:
            if writer is not None:
                writer.close()
            if not server.done():
                server.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await server
