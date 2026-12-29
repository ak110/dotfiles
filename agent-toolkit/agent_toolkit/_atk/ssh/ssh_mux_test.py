import asyncio
import base64
import contextlib
import io
import json
import subprocess
import sys
import threading
import typing

import psutil
import pytest

from agent_toolkit._atk.ssh import remote, ssh_mux, ssh_mux_server, ssh_transport
from agent_toolkit._common import process_tree
from agent_toolkit._testing import process_state

_BOOTSTRAP = remote.MUX_SERVER_BOOTSTRAP
_PYTHON = f'"{sys.executable}" -I -c'


def _python(code: str) -> str:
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
    connection = ssh_mux._lookup(token)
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
    stream = _Stream(b"garbage\n" + requests)
    ssh_mux_server.serve(stream, stream)
    frames = stream.frames
    assert frames[0] == {"t": "ready", "c": 0, "v": 1}
    assert b"".join(base64.b64decode(f["d"]) for f in frames if f["t"] == "out").strip() == b"7"
    assert frames[-1] == {"t": "exit", "c": 1, "code": 0}


class _Stream:
    def __init__(self, requests: bytes) -> None:
        self._source = io.BytesIO(requests)
        self.frames: list[dict[str, typing.Any]] = []
        self._exited = threading.Event()

    def readline(self) -> bytes:
        line = self._source.readline()
        if not line:
            self._exited.wait()
        return line

    def write(self, data: bytes) -> None:
        frame = json.loads(data)
        self.frames.append(frame)
        if frame["t"] == "exit" and frame["c"] == 1:
            self._exited.set()

    def flush(self) -> None:
        pass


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
        assert (await resident.stdout.readline()).strip() == b"FIRST"
        resident.stdin.close()
        assert await resident.wait() == 0


@pytest.mark.windows
@pytest.mark.asyncio
async def test_kill_and_timeout_stop_the_remote_command() -> None:
    async with _transport() as transport:
        token = await _path(transport)
        sleeper = _python("import time; time.sleep(30)")
        process = await ssh_mux.create_process(
            *_ssh(token, _python("import os, time; print(os.getpid(), flush=True); time.sleep(30)")),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdout is not None
        remote_pid = int(await process.stdout.readline())
        assert process.pid is not None
        targets = [psutil.Process(pid) for pid in {process.pid, remote_pid}]
        process.kill()
        assert process.returncode is None
        code = await process.wait()
        assert code not in (0, 255) if sys.platform == "win32" else code == 255
        # シェルを回収しても、同じグループの子がパイプを閉じてゾンビになるまでには間がある。 pyfltr: allow-comment(外部制約)
        while any(target.is_running() and not process_state.stopped(target.pid) for target in targets):
            await asyncio.sleep(0.01)
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            await asyncio.to_thread(ssh_mux.run, _ssh(token, sleeper), input=None, timeout=0.5)
        assert isinstance(raised.value, OSError)
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            await remote.run_ssh(_ssh(token, sleeper), timeout=0.5)
        assert isinstance(raised.value, OSError)
        while _connection(token)._channels:
            await asyncio.sleep(0.1)


@pytest.mark.windows
@pytest.mark.asyncio
async def test_idle_connection_closes_but_is_kept_while_a_resident_channel_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    launches = _Launches()
    loop = asyncio.get_running_loop()
    clock = loop.time
    offset = 0.0
    monkeypatch.setattr(loop, "time", lambda: clock() + offset)

    async def pass_idle_timeout() -> None:
        nonlocal offset
        elapsed = asyncio.create_task(asyncio.sleep(600))
        await asyncio.sleep(0)
        offset += 600
        await elapsed

    async with _transport(idle_timeout=600, launches=launches) as transport:
        token = await _path(transport)
        resident = await ssh_mux.create_process(
            *_ssh(token, _python("import sys; sys.stdin.read()")),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await pass_idle_timeout()
        assert ssh_mux._lookup(token) is not None
        assert await _path(transport) == token
        assert resident.stdin is not None
        resident.stdin.close()
        assert await resident.wait() == 0
        connection = _connection(token)
        await pass_idle_timeout()
        assert ssh_mux._lookup(token) is None
        renewed = await _path(transport)
        assert renewed != token
        assert launches.count == 2
        await _check_reclaimed(connection)


async def _check_reclaimed(connection: typing.Any) -> None:
    await connection._stop_task
    assert connection._reader.done() and connection._stderr_reader.done()
    assert connection._process._transport.is_closing()
    assert connection._process.returncode is not None
    assert connection._process.stdin.is_closing()
    assert connection._process.stdout.at_eof()
    assert connection._process.stderr.at_eof()


@pytest.mark.windows
@pytest.mark.asyncio
async def test_disconnect_separates_unsent_from_unknown_and_only_a_new_path_reconnects() -> None:
    launches = _Launches()
    async with _transport(launches=launches) as transport:
        token = await _path(transport)
        running = await ssh_mux.create_process(
            *_ssh(token, _python("import sys; print('ready', flush=True); sys.stdin.read()")),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert running.stdout is not None
        assert (await running.stdout.readline()).strip() == b"ready"
        connection = _connection(token)
        connection._process.kill()
        unknown = await running.communicate()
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
        await _check_reclaimed(connection)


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

    remote._remote_pythons.pop("fallback", None)
    transport = ssh_mux.MuxTransport(asyncio.get_running_loop(), idle_timeout=600, commands=candidates)
    try:
        assert (await asyncio.to_thread(transport.path, "fallback", 10)).startswith(ssh_mux.TOKEN_PREFIX)
    finally:
        await asyncio.to_thread(transport.close)
    assert tried == ["3.15", "3.15.1"]
    assert remote._remote_pythons.pop("fallback") == "3.15.1"


@pytest.mark.windows
@pytest.mark.asyncio
async def test_closed_transport_rejects_new_connections_and_ends_running_channels() -> None:
    async with _transport() as transport:
        token = await _path(transport)
        child = (
            "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print(os.getpid(), flush=True); time.sleep(30)"
        )
        parent = f"import subprocess, sys; subprocess.run([sys.executable, '-I', '-c', '{child}'])"
        running = await ssh_mux.create_process(
            *_ssh(token, _python(parent)),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert running.stdout is not None
        descendant = int(await running.stdout.readline())
        assert not process_state.stopped(descendant)
    code = await running.wait()
    assert code != 0 if sys.platform == "win32" else code == 255
    assert process_state.stopped(descendant)
    with pytest.raises(OSError, match="受付を終了"):
        await _path(transport)


@pytest.mark.windows
@pytest.mark.asyncio
async def test_close_reclaims_connection_still_waiting_for_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    original = asyncio.create_subprocess_exec
    processes: list[asyncio.subprocess.Process] = []

    async def start(*args: typing.Any, **kwargs: typing.Any) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        processes.append(process)
        return process

    async def hold_ready(stream: asyncio.StreamReader) -> bool:
        assert json.loads(await stream.readline())["t"] == "ready"
        started.set()
        await release.wait()
        return True

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(ssh_mux, "_wait_ready", hold_ready)
    async with _transport() as transport:
        opening = asyncio.create_task(asyncio.to_thread(transport.path, "host", 600))
        try:
            await started.wait()
            await asyncio.to_thread(transport.close)
            [process] = processes
            assert process.returncode is not None
            assert typing.cast(typing.Any, process)._transport.is_closing()  # noqa: SLF001
        finally:
            release.set()
            with pytest.raises(OSError, match="受付を終了"):
                await opening


@pytest.mark.asyncio
async def test_close_waits_for_the_connection_given_up_by_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    processes: list[asyncio.subprocess.Process] = []
    original = asyncio.create_subprocess_exec
    grace = ssh_mux._STOP_GRACE

    async def start(*args: typing.Any, **kwargs: typing.Any) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        terminate = process.terminate

        def terminate_with_full_grace() -> None:
            monkeypatch.setattr(ssh_mux, "_STOP_GRACE", grace)
            terminate()

        monkeypatch.setattr(process, "terminate", terminate_with_full_grace)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(ssh_mux, "_STOP_GRACE", 0.05)
    silent = _Launches([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
    transport = ssh_mux.MuxTransport(asyncio.get_running_loop(), idle_timeout=600, commands=silent)
    # `close`も取り消しを見るため、`path`の間だけ差し替える。 pyfltr: allow-comment(判断の理由)
    with monkeypatch.context() as cancelled, pytest.raises(process_tree.ProcessCancelled):
        cancelled.setattr(ssh_mux, "cancellation_requested", lambda: bool(processes))
        await asyncio.to_thread(transport.path, "host", 600)
    await asyncio.to_thread(transport.close)
    [process] = processes
    assert process.returncode is not None
    assert typing.cast(typing.Any, process)._transport.is_closing()  # noqa: SLF001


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
            ssh_mux._wait_from_thread(loop, never(), 1, ["ssh"])

    asyncio.run(call())
