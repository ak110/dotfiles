import pathlib

import pytest

from agent_toolkit._testing.serve_cli_support import _serve_connection


@pytest.mark.asyncio
async def test_serve_stops_promptly_while_sse_client_is_connected(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _serve_connection(tmp_path, monkeypatch) as (reader, writer, terminate):
        writer.write(b"GET /api/updates HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept: text/event-stream\r\n\r\n")
        await writer.drain()
        status_line = await reader.readline()
        assert status_line.startswith(b"HTTP/1.1 200")

        server = terminate()
        await server
        assert (await reader.read()).endswith(b"0\r\n\r\n")
