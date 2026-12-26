import asyncio
import contextlib
import pathlib
import signal
import typing
from collections.abc import AsyncGenerator, Callable

import pytest

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import cli as serve
from agent_toolkit._testing.serve_support import _bind_target, _held_port


@contextlib.asynccontextmanager
async def _serve_connection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[tuple[asyncio.StreamReader, asyncio.StreamWriter, Callable[[], asyncio.Task[None]]]]:
    handlers: dict[int, tuple[typing.Callable[[str], None], str]] = {}
    loop = asyncio.get_running_loop()

    def add_signal_handler(sig: int, callback: typing.Callable[[str], None], signal_name: str, **kwargs: object) -> None:
        del kwargs
        handlers[sig] = (callback, signal_name)

    monkeypatch.setattr(loop, "add_signal_handler", add_signal_handler)
    monkeypatch.setattr(serve.stop_report, "arm", lambda _loop: None)
    with _held_port() as (held, port):
        server = asyncio.create_task(serve._serve(tmp_path, config.ServeConfig("127.0.0.1", port), bind=_bind_target(held)))
        writer: asyncio.StreamWriter | None = None
        try:
            while True:
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    break
                except OSError:
                    if server.done():
                        await server
                        raise
                    await asyncio.sleep(0.05)

            def terminate() -> asyncio.Task[None]:
                callback, signal_name = handlers[signal.SIGTERM]
                callback(signal_name)
                return server

            yield reader, writer, terminate
        finally:
            if writer is not None:
                writer.close()
            if not server.done():
                server.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await server
