import asyncio
import binascii
import contextlib
import logging
import pathlib
import signal
import struct
import subprocess
import typing
import zlib

import hypercorn.asyncio
import hypercorn.config
import pytest
from hypercorn.typing import ASGIFramework

from agent_toolkit import atk
from agent_toolkit._atk import config as toolkit_config
from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import assets, runtime, state
from agent_toolkit._atk.serve import cli as serve
from agent_toolkit._atk.serve import sessions as serve_sessions
from agent_toolkit._atk.serve.plans import views as serve_plan_views
from agent_toolkit._testing.serve_support import _bind_target, _held_port


@pytest.mark.parametrize("length", [6, 3, None], ids=["incomplete", "complete", "sse"])
@pytest.mark.asyncio
async def test_serve_finishes_or_aborts_stream_according_to_http_body_length(
    caplog: pytest.LogCaptureFixture, length: int | None
) -> None:
    body = b"abc" if length is not None else b"data: ready\n\n"
    response_headers = (
        [(b"content-length", str(length).encode())] if length is not None else [(b"content-type", b"text/event-stream")]
    )

    async def stream_response(scope: dict[str, typing.Any], receive: typing.Any, send: typing.Any) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                await send({"type": message["type"] + ".complete"})
                if message["type"] == "lifespan.shutdown":
                    return
        await send({"type": "http.response.start", "status": 200, "headers": response_headers})
        await send({"type": "http.response.body", "body": body, "more_body": True})
        await asyncio.Future()

    shutdown = asyncio.Event()
    with _held_port() as (held, port):
        server_config = hypercorn.config.Config()
        server_config.bind = [_bind_target(held)]
        server_config.errorlog = logging.getLogger("isolated_http_shutdown")
        server_config.graceful_timeout = 1
        app = typing.cast("ASGIFramework", runtime.ShutdownAwareAsgi(stream_response, shutdown))
        server = asyncio.create_task(hypercorn.asyncio.serve(app, server_config, shutdown_trigger=shutdown.wait))
        writer: asyncio.StreamWriter | None = None
        try:
            while True:
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    break
                except OSError:
                    await asyncio.sleep(0.01)
            writer.write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            await writer.drain()
            headers = await reader.readuntil(b"\r\n\r\n")
            assert headers.startswith(b"HTTP/1.1 200")
            if length is None:
                assert b"transfer-encoding: chunked" in headers.lower()
                assert int(await reader.readline(), 16) == len(body)
            else:
                assert f"content-length: {length}\r\n".encode() in headers.lower()
            assert await reader.readexactly(len(body)) == body
            if length is None:
                assert await reader.readexactly(2) == b"\r\n"
            started = asyncio.get_running_loop().time()
            shutdown.set()
            if length is None:
                assert await reader.read() == b"0\r\n\r\n"
            elif length > len(body):
                with pytest.raises(asyncio.IncompleteReadError) as result:
                    await reader.readexactly(length - len(body))
                assert result.value.partial == b""
            else:
                assert await reader.read() == b""
            await server
            assert asyncio.get_running_loop().time() - started < 3
            assert "Too little data for declared Content-Length" not in caplog.text
        finally:
            if writer is not None:
                writer.close()
                await writer.wait_closed()
            if not server.done():
                server.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await server


def test_config_precedence_and_platform_ports(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    for name in ("AGENT_TOOLKIT_SERVE_HOST", "AGENT_TOOLKIT_SERVE_PORT"):
        monkeypatch.delenv(name, raising=False)
    for key in ("SERVE_HOST", "SERVE_PORT"):
        monkeypatch.delenv(f"AGENT_TOOLKIT_CONFIG_{key}", raising=False)
    assert config.resolve_config() == config.ServeConfig("127.0.0.1", toolkit_config.serve_default_port())
    assert toolkit_config.serve_default_port("linux") == 28766
    assert toolkit_config.serve_default_port("win32") == 28876
    for key, value in (("serve_host", "saved-host"), ("serve_port", "3000")):
        with pytest.raises(SystemExit) as exited:
            atk.main(["config", "set", key, value])
        assert exited.value.code == 0
    capsys.readouterr()
    assert config.resolve_config() == config.ServeConfig("saved-host", 3000)
    monkeypatch.setenv("AGENT_TOOLKIT_SERVE_HOST", "0.0.0.0")
    monkeypatch.setenv("AGENT_TOOLKIT_SERVE_PORT", "4000")
    assert config.resolve_config() == config.ServeConfig(
        "0.0.0.0", 4000, host_source="AGENT_TOOLKIT_SERVE_HOST", port_source="AGENT_TOOLKIT_SERVE_PORT"
    )
    assert config.resolve_config(host="cli-host", port=5000) == config.ServeConfig(
        "cli-host", 5000, host_source="--host", port_source="--port"
    )


@pytest.mark.asyncio
async def test_manifest_declares_svg_icon(tmp_path: pathlib.Path) -> None:
    app = serve_app.create_app(tmp_path, config.ServeConfig("127.0.0.1", 28766), state.ServeState(tmp_path))
    client = app.test_client()
    manifest_response = await client.get("/manifest.webmanifest")
    assert manifest_response.content_type == "application/manifest+json"
    assert manifest_response.headers["Cache-Control"] == "no-cache"
    manifest = await manifest_response.get_json()
    assert manifest == {
        "name": "atk serve",
        "short_name": "atk serve",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "theme_color": assets.THEME_COLOR,
        "background_color": assets.THEME_COLOR,
        "icons": [
            {
                "src": "/favicon.svg",
                "sizes": "192x192 512x512 any",
                "type": "image/svg+xml",
                "purpose": "any",
            }
        ],
    }

    for size in (192, 512):
        response = await client.get(f"/static/icon-{size}.png")
        body = await response.get_data()
        assert isinstance(body, bytes)
        assert response.content_type == "image/png"
        assert body.startswith(b"\x89PNG\r\n\x1a\n")
        assert response.headers["Cache-Control"] == "public, max-age=31536000, immutable"

        offset = 8
        chunks: list[tuple[bytes, bytes]] = []
        while offset < len(body):
            length = struct.unpack_from(">I", body, offset)[0]
            chunk_type = body[offset + 4 : offset + 8]
            chunk_data = body[offset + 8 : offset + 8 + length]
            stored_crc = struct.unpack_from(">I", body, offset + 8 + length)[0]
            assert binascii.crc32(chunk_type + chunk_data) & 0xFFFFFFFF == stored_crc
            chunks.append((chunk_type, chunk_data))
            offset += 12 + length
        assert offset == len(body)
        assert [chunk_type for chunk_type, _ in chunks] == [b"IHDR", b"IDAT", b"IEND"]

        width, height, bit_depth, color_type, compression, filtering, interlace = struct.unpack(
            ">IIBBBBB",
            chunks[0][1],
        )
        assert (width, height) == (size, size)
        assert (bit_depth, color_type, compression, filtering, interlace) == (8, 6, 0, 0, 0)
        raw = zlib.decompress(b"".join(data for chunk_type, data in chunks if chunk_type == b"IDAT"))
        row_size = 1 + size * 4
        assert len(raw) == size * row_size
        for row_start in range(0, len(raw), row_size):
            assert raw[row_start] in range(5)


@pytest.mark.parametrize("follow", [False, True])
def test_serve_logs_reads_atk_serve_journal(monkeypatch: pytest.MonkeyPatch, follow: bool) -> None:
    commands: list[list[str]] = []

    def run(command: list[str], **_kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 7)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(serve, "_journal_available", lambda: True)

    assert serve.show_logs(follow=follow) == 7
    assert len(commands) == 1
    command = commands[0]
    assert command[:2] == ["journalctl", "--user"]
    assert "_SYSTEMD_USER_UNIT=atk-serve.service" in command
    assert ("-f" in command) is follow


@pytest.mark.parametrize("path", ["/api/sessions/list", "/api/plans/search?q=x"])
@pytest.mark.asyncio
async def test_serve_stops_promptly_while_slow_request_is_in_progress(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:

    request_started = asyncio.Event()
    request_release = asyncio.Event()

    async def slow_list_sessions(*args: object, **kwargs: object) -> typing.NoReturn:
        del args, kwargs
        request_started.set()
        await asyncio.wait_for(request_release.wait(), timeout=30)
        raise AssertionError("停止要求で打ち切られなかった")

    monkeypatch.setattr(serve_sessions, "list_sessions", slow_list_sessions)
    monkeypatch.setattr(serve_plan_views, "all_entries", slow_list_sessions)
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
            reader: asyncio.StreamReader | None = None
            for _ in range(200):
                try:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            assert reader is not None and writer is not None
            writer.write(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
            await writer.drain()
            await request_started.wait()

            callback, signal_name = handlers[signal.SIGTERM]
            callback(signal_name)
            started = loop.time()
            status_line = await reader.readline()
            await server

            assert status_line.startswith(b"HTTP/1.1 503")
            assert loop.time() - started < 3
        finally:
            request_release.set()
            if writer is not None:
                writer.close()
            if not server.done():
                server.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await server
