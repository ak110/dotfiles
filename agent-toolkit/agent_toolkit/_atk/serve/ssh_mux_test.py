import asyncio
import base64
import contextlib
import io
import json
import subprocess
import sys
import threading
import time
import typing

import pytest

from agent_toolkit._atk.serve import remote, ssh_mux, ssh_mux_server, ssh_transport
from agent_toolkit._testing import process_state

_BOOTSTRAP = remote.mux_server_argv("3.15")[-1].strip('"')
_PYTHON = f'"{sys.executable}" -I -c'


def _python(code: str) -> str:
    """接続先の既定シェル（POSIXのsh、Windowsのcmd.exe）のどちらでも同じに解釈されるコマンド文字列を返す。

    pyfltr: allow-comment
    """
    return f'{_PYTHON} "{code}"'


class _Launches:
    def __init__(self, argv: list[str] | None = None) -> None:
        self.count = 0
        self._argv = argv or [sys.executable, "-I", "-B", "-c", _BOOTSTRAP]

    async def __call__(self, _host: str, _deadline: float) -> typing.AsyncGenerator[tuple[list[str], str | None]]:
        self.count += 1
        yield self._argv, None


@contextlib.asynccontextmanager
async def _transport(
    idle_timeout: float = 600.0, launches: ssh_mux.CommandCandidates | None = None
) -> typing.AsyncGenerator[ssh_mux.MuxTransport]:
    transport = ssh_mux.MuxTransport(asyncio.get_running_loop(), idle_timeout=idle_timeout, commands=launches or _Launches())
    try:
        yield transport
    finally:
        await asyncio.to_thread(transport.close)


async def _path(transport: ssh_mux.MuxTransport, host: str = "host") -> str:
    return await asyncio.to_thread(transport.path, host, 10)


def _ssh(token: str, *command: str, host: str = "host") -> list[str]:
    return ["ssh", *ssh_transport.client_options(token), *remote.SSH_SESSION_OPTIONS, host, *command]


def _connection(token: str) -> typing.Any:
    connection = ssh_mux._lookup(token)  # pylint: disable=protected-access
    assert connection is not None
    return connection


def test_frame_parsing_accepts_requests_and_rejects_malformed_lines() -> None:
    assert ssh_mux_server.parse_frame(b'{"t":"open","c":1,"cmd":"x","stdin":true}\n')["cmd"] == "x"
    assert ssh_mux_server.parse_frame(b'{"t":"in","c":2,"d":"aGk="}')["d"] == "aGk="
    for line in (b"not json", b"[]", b'{"t":"open","c":1}', b'{"t":"in","c":1}', b'{"t":"eof","c":"1"}', b'{"c":1}'):
        with pytest.raises(ValueError, match=r".*"):
            ssh_mux_server.parse_frame(line)
    assert json.loads(ssh_mux_server.encode_frame("exit", 3, code=0)) == {"t": "exit", "c": 3, "code": 0}
    assert ssh_mux_server.encode_frame("out", 1, d="QQ==").endswith(b"\n")
    assert [ssh_mux_server.exit_code(code) for code in (0, 3, -9, -15)] == [0, 3, 255, 255]


def test_server_runs_requests_and_ignores_unknown_channels() -> None:
    requests = b"".join(
        ssh_mux_server.encode_frame(kind, channel, **fields)
        for kind, channel, fields in (
            ("in", 9, {"d": "eA=="}),
            ("bogus", 1, {}),
            ("open", 1, {"cmd": _python("print(7)"), "stdin": False}),
        )
    )
    source = io.BytesIO(b"garbage\n" + requests)
    sink = _Sink()
    ssh_mux_server.serve(source, sink)
    frames = sink.wait_for_exit(1)
    assert frames[0] == {"t": "ready", "c": 0, "v": 1}
    assert b"".join(base64.b64decode(f["d"]) for f in frames if f["t"] == "out").strip() == b"7"
    assert frames[-1] == {"t": "exit", "c": 1, "code": 0}


class _Sink:
    def __init__(self) -> None:
        self._data = bytearray()
        self._changed = threading.Condition()

    def write(self, data: bytes) -> None:
        with self._changed:
            self._data.extend(data)
            self._changed.notify_all()

    def flush(self) -> None:
        pass

    def wait_for_exit(self, channel: int) -> list[dict[str, typing.Any]]:
        with self._changed:
            assert self._changed.wait_for(lambda: f'"t":"exit","c":{channel}'.encode() in self._data, timeout=10)
            return [json.loads(line) for line in bytes(self._data).splitlines()]


@pytest.mark.windows
@pytest.mark.asyncio
async def test_parallel_channels_share_one_connection_with_their_own_output_and_exit_codes() -> None:
    launches = _Launches()
    async with _transport(launches=launches) as transport:
        tokens = await asyncio.gather(*(_path(transport) for _ in range(3)))
        assert len(set(tokens)) == 1
        results = await asyncio.gather(
            *(
                remote.run_ssh(_ssh(tokens[0], _python(f"import sys, time; time.sleep(0.2); print({n}); sys.exit({n})")), 10)
                for n in range(4)
            )
        )
        assert [(code, out.strip(), err) for code, out, err in results] == [(n, str(n).encode(), b"") for n in range(4)]
        assert launches.count == 1


@pytest.mark.windows
@pytest.mark.asyncio
async def test_standard_input_reaches_the_command_from_sync_and_resident_callers() -> None:
    async with _transport() as transport:
        token = await _path(transport)
        echo = _python("import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())")
        payload = bytes(range(256)) * 600
        result = await asyncio.to_thread(ssh_mux.run, _ssh(token, echo), input=payload, timeout=10)
        assert (result.returncode, result.stdout) == (0, payload)
        resident = await ssh_mux.create_process(
            *_ssh(token, _python("import sys; [print(line.strip().upper(), flush=True) for line in sys.stdin]")),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert resident.stdin is not None and resident.stdout is not None
        resident.stdin.write(b"first\n")
        await resident.stdin.drain()
        assert (await asyncio.wait_for(resident.stdout.readline(), 10)).strip() == b"FIRST"
        resident.stdin.close()
        assert await asyncio.wait_for(resident.wait(), 10) == 0


@pytest.mark.windows
@pytest.mark.asyncio
async def test_kill_and_timeout_stop_the_remote_command() -> None:
    async with _transport() as transport:
        token = await _path(transport)
        sleeper = _python("import time; time.sleep(30)")
        started = time.monotonic()
        process = await ssh_mux.create_process(
            *_ssh(token, _python("import os, time; print(os.getpid(), flush=True); time.sleep(30)")),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdout is not None
        remote_pid = int(await asyncio.wait_for(process.stdout.readline(), 10))
        process.kill()
        assert await asyncio.wait_for(process.wait(), 1) == 255
        for _ in range(100):
            if process_state.stopped(remote_pid):
                break
            await asyncio.sleep(0.05)
        assert process_state.stopped(remote_pid)
        with pytest.raises(subprocess.TimeoutExpired):
            await asyncio.to_thread(ssh_mux.run, _ssh(token, sleeper), input=None, timeout=0.5)
        with pytest.raises(subprocess.TimeoutExpired):
            await remote.run_ssh(_ssh(token, sleeper), timeout=0.5)
        for _ in range(100):
            if not _connection(token)._channels:  # pylint: disable=protected-access
                break
            await asyncio.sleep(0.1)
        assert not _connection(token)._channels  # pylint: disable=protected-access
        assert time.monotonic() - started < 10


@pytest.mark.windows
@pytest.mark.asyncio
async def test_idle_connection_closes_but_is_kept_while_a_resident_channel_runs() -> None:
    launches = _Launches()
    async with _transport(idle_timeout=0.3, launches=launches) as transport:
        token = await _path(transport)
        resident = await ssh_mux.create_process(
            *_ssh(token, _python("import sys; sys.stdin.read()")),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.sleep(0.8)
        assert ssh_mux._lookup(token) is not None  # pylint: disable=protected-access
        assert await _path(transport) == token
        assert resident.stdin is not None
        resident.stdin.close()
        assert await asyncio.wait_for(resident.wait(), 10) == 0
        for _ in range(50):
            if ssh_mux._lookup(token) is None:  # pylint: disable=protected-access
                break
            await asyncio.sleep(0.1)
        assert ssh_mux._lookup(token) is None  # pylint: disable=protected-access
        renewed = await _path(transport)
        assert renewed != token
        assert launches.count == 2


@pytest.mark.windows
@pytest.mark.asyncio
async def test_disconnect_separates_unsent_from_unknown_and_only_a_new_path_reconnects() -> None:
    launches = _Launches()
    async with _transport(launches=launches) as transport:
        token = await _path(transport)
        running = await ssh_mux.create_process(
            *_ssh(token, _python("import time; time.sleep(30)")),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.sleep(0.3)
        _connection(token)._process.kill()  # pylint: disable=protected-access
        unknown = await asyncio.wait_for(running.communicate(), 10)
        assert running.returncode == 255
        assert b"Shared connection to host closed." in unknown[1]
        assert remote.RemoteHelperError(255, unknown[1]).failure_kind == "transport"

        unsent = await remote.run_ssh(_ssh(token, _python("print(1)")), timeout=10)
        assert unsent[0] == 255
        assert b"not sent" in unsent[2]
        assert b"Shared connection" not in unsent[2]
        unsent_sync = await asyncio.to_thread(ssh_mux.run, _ssh(token, _python("print(1)")), input=b"x", timeout=10)
        assert (unsent_sync.returncode, unsent_sync.stderr) == (255, unsent[2])
        assert launches.count == 1

        renewed = await _path(transport)
        assert renewed != token
        assert await remote.run_ssh(_ssh(renewed, _python("print(5)")), timeout=10) == (0, b"5" + _newline(), b"")
        assert launches.count == 2


def _newline() -> bytes:
    return b"\r\n" if sys.platform == "win32" else b"\n"


@pytest.mark.asyncio
async def test_connection_failure_reports_ssh_status_and_tries_the_next_python() -> None:
    refused = _Launches(
        [sys.executable, "-I", "-c", "import sys; sys.stderr.write('Permission denied (publickey).'); sys.exit(255)"]
    )
    async with _transport(launches=refused) as transport:
        with pytest.raises(subprocess.CalledProcessError) as error:
            await _path(transport)
        assert error.value.returncode == 255
        assert b"Permission denied" in error.value.stderr

    async def unreachable(host: str, _deadline: float) -> typing.AsyncGenerator[tuple[list[str], str | None]]:
        raise remote.RemoteHelperError(255, f"ssh: connect to host {host} port 22: Connection refused".encode())
        yield [], None

    async with _transport(launches=unreachable) as transport:
        with pytest.raises(subprocess.CalledProcessError) as error:
            await _path(transport)
        assert error.value.returncode == 255
        assert b"Connection refused" in error.value.stderr

    tried: list[str] = []

    async def candidates(_host: str, _deadline: float) -> typing.AsyncGenerator[tuple[list[str], str | None]]:
        for python, argv in (
            ("3.15", [sys.executable, "-I", "-c", "import sys; sys.exit(2)"]),
            ("3.15.1", [sys.executable, "-I", "-B", "-c", _BOOTSTRAP]),
        ):
            tried.append(python)
            yield argv, python

    remote._remote_pythons.pop("fallback", None)  # pylint: disable=protected-access
    transport = ssh_mux.MuxTransport(asyncio.get_running_loop(), idle_timeout=600, commands=candidates)
    try:
        assert (await asyncio.to_thread(transport.path, "fallback", 10)).startswith(ssh_mux.TOKEN_PREFIX)
    finally:
        await asyncio.to_thread(transport.close)
    assert tried == ["3.15", "3.15.1"]
    assert remote._remote_pythons.pop("fallback") == "3.15.1"  # pylint: disable=protected-access


@pytest.mark.asyncio
async def test_closed_transport_rejects_new_connections_and_ends_running_channels() -> None:
    transport = ssh_mux.MuxTransport(asyncio.get_running_loop(), idle_timeout=600, commands=_Launches())
    token = await _path(transport)
    running = await ssh_mux.create_process(
        *_ssh(token, _python("import time; time.sleep(30)")),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await asyncio.to_thread(transport.close)
    assert await asyncio.wait_for(running.wait(), 10) == 255
    with pytest.raises(OSError, match="受付を終了"):
        await _path(transport)


@pytest.mark.asyncio
async def test_close_waits_for_the_connection_given_up_by_the_caller_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    # pyfltr: allow-comment 接続先が応答しない間に呼び出し側の期限で打ち切った準備も、閉じる前に子とパイプを片付ける。
    processes: list[asyncio.subprocess.Process] = []
    original = asyncio.create_subprocess_exec

    async def start(*args: typing.Any, **kwargs: typing.Any) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    silent = _Launches([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
    transport = ssh_mux.MuxTransport(asyncio.get_running_loop(), idle_timeout=600, commands=silent)
    with pytest.raises(subprocess.TimeoutExpired):
        await asyncio.to_thread(transport.path, "host", 0.5)
    await asyncio.wait_for(asyncio.to_thread(transport.close), timeout=10)
    [process] = processes
    assert process.returncode is not None
    assert typing.cast(typing.Any, process)._transport.is_closing()  # noqa: SLF001  # pylint: disable=protected-access


def test_route_selects_only_commands_with_a_mux_token() -> None:
    token = f"{ssh_mux.TOKEN_PREFIX}7"
    assert ssh_mux.route(["ssh", "-o", "BatchMode=yes", "host", "true"]) is None
    assert ssh_mux.route(["ssh", "-S", "/run/user/1/atk-ssh-1/0", "host", "true"]) is None
    assert ssh_mux.route(_ssh(token, "atk", "config", "show")) == (token, "host", "atk config show")
    assert ssh_mux.route(["ssh", *ssh_transport.client_options(token), "--", "-host", "a b"]) == (token, "-host", "a b")
    with pytest.raises(ValueError, match="扱えない"):
        ssh_mux.route(["ssh", *ssh_transport.client_options(token), "-T", "host", "true"])
    with pytest.raises(ValueError, match="接続先かコマンド"):
        ssh_mux.route(["ssh", *ssh_transport.client_options(token), "host"])


def test_sync_entry_rejects_the_event_loop_thread() -> None:
    async def call() -> None:
        loop = asyncio.get_running_loop()

        async def never() -> None:
            await asyncio.sleep(10)

        with pytest.raises(RuntimeError, match="イベントループのスレッド"):
            ssh_mux._wait_from_thread(loop, never(), 1, ["ssh"])  # pylint: disable=protected-access

    asyncio.run(call())
