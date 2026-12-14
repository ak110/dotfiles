"""画面試験のサーバーが、ポートの割当からbindまでの間に他の試験へポートを取られないことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import asyncio
import contextlib
import socket

import pytest
import quart

from agent_toolkit._testing.serve_browser_support import _bind_target, _held_port, _wait_for_server


@pytest.mark.asyncio
async def test_held_port_cannot_be_taken_before_the_server_listens() -> None:
    app = quart.Quart(__name__)

    @app.get("/")
    async def index() -> str:
        return "ok"

    with _held_port() as (held, port):
        # 並列の他の試験が同じポートを先に取ろうとする条件。保持しているので取れない。  pyfltr: allow-comment
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as intruder, pytest.raises(OSError):
            intruder.bind(("127.0.0.1", port))
        for _ in range(2):
            shutdown = asyncio.Event()

            async def trigger(event: asyncio.Event = shutdown) -> None:
                await event.wait()

            task = asyncio.create_task(app.run_task(_bind_target(held), shutdown_trigger=trigger))
            try:
                await _wait_for_server(port)
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                assert (await reader.read()).endswith(b"ok")
                writer.close()
                await writer.wait_closed()
            finally:
                shutdown.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
