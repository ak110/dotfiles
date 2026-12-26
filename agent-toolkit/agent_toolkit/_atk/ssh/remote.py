import asyncio
import base64
import contextlib
import dataclasses
import json
import logging
import pathlib
import re
import secrets
import subprocess
import sys
import threading
import time
import typing

from agent_toolkit._common import network_failures, windows_job
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt
from agent_toolkit._common.process_tree import CommandTimeoutError

_LOG = logging.getLogger(__name__)


STDERR_EXCERPT_MAX_CHARS = 500
SSH_SESSION_OPTIONS = (
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "ServerAliveInterval=10",
    "-o",
    "ServerAliveCountMax=3",
)


_SSH_TERMINATE_TIMEOUT_SEC = 1.0

TERMINATE_GRACE_TIMEOUT_SEC = 2.0

_PYTHON_MINOR = "3.15"

_PREPARE_TIMEOUT_SEC = 60.0
# `uv python list`はPATH上の応答しないPythonで止まる。
# `uv run`は最初に見つけたPythonで起動できる。 pyfltr: allow-comment(外部制約)
_RESOLVE_TIMEOUT_SEC = 10.0

_HELPER_UV_CACHE = ".cache/agent-toolkit/remote-helper-uv"

_SSH_CONNECTION_FAILED = 255
_HELPER_STARTED = "atk-remote-helper-started"
_HELPER_FINISHED = "atk-remote-helper-finished"

_remote_pythons: dict[str, str] = {}


_SSH_TIMEOUT = re.compile(
    rb"timeout, server [^\r\n]+ not responding|(?:connection(?: to [^\r\n]+ port [0-9]+:?)?|operation) timed out"
)
_SSH_INTERRUPTED = re.compile(
    rb"control master terminated unexpectedly|shared connection to [^\r\n]+ closed"
    rb"|(?m:^client_loop: send disconnect: broken pipe\r?$)"
)
_REMOTE_HELPER_STATUS = {"permission": 403, "timeout": 503, "transport": 503, "temporary": 503, "unknown": 500}
_SSH_PERMISSION_MARKERS = (b"permission denied", b"host key verification failed", b"authentication failed")
_SSH_CONFIGURATION_MARKERS = (b"bad configuration option", b"terminating, 1 bad configuration options")
_HELPER_CRASH_MARKER = b"traceback (most recent call last)"


type ReadFailureKind = typing.Literal["unknown", "permission", "timeout", "transport", "temporary", "missing"]


class ReadFailure(typing.TypedDict):
    error: typing.NotRequired[str]
    read_failure: int
    read_failure_kind: ReadFailureKind


def _ssh_read_failure_kind(returncode: int, stderr: bytes) -> ReadFailureKind:
    """標準エラーが空や未知の文言の255は、接続の中断を含めて原因を断定できないため一時障害として扱う。
    pyfltr: allow-comment(判断の理由)
    """
    if returncode != _SSH_CONNECTION_FAILED:
        return "unknown"
    diagnostic = stderr.lower()
    if any(marker in diagnostic for marker in _SSH_PERMISSION_MARKERS):
        return "permission"
    if _HELPER_CRASH_MARKER in diagnostic or any(marker in diagnostic for marker in _SSH_CONFIGURATION_MARKERS):
        return "unknown"
    if _SSH_TIMEOUT.search(diagnostic):
        return "timeout"
    if _SSH_INTERRUPTED.search(diagnostic) or network_failures.is_transient_process_failure(returncode, stderr):
        return "transport"
    return "temporary"


class RemoteHelperError(Exception):
    def __init__(self, returncode: int, stderr: bytes, *, operation_exited: bool = False) -> None:
        super().__init__(f"リモートヘルパーの実行が終了コード{returncode}で失敗しました: {stderr_excerpt(stderr)}")
        self.returncode = returncode
        self.failure_kind: ReadFailureKind = "unknown" if operation_exited else _ssh_read_failure_kind(returncode, stderr)
        self.status = _REMOTE_HELPER_STATUS[self.failure_kind]

    @property
    def transient_ssh_failure(self) -> bool:
        return self.status == 503


class _RemoteReadError(RuntimeError):
    def __init__(self, diagnostic: str | None) -> None:
        super().__init__("リモートヘルパーが記録を取得できません。")
        self.diagnostic = diagnostic


class _UnspecifiedTemporaryRead(ConnectionError):
    pass


def read_failure_status(error: Exception) -> int:
    if isinstance(error, RemoteHelperError):
        return error.status
    if isinstance(error, FileNotFoundError):
        return 404
    if isinstance(error, PermissionError):
        return 403
    if isinstance(error, (TimeoutError, ConnectionError, subprocess.TimeoutExpired)):
        return 503
    return 500


def read_failure_payload(error: Exception) -> ReadFailure:
    kind: ReadFailureKind
    status = read_failure_status(error)
    if status == 503:
        if isinstance(error, RemoteHelperError):
            kind = error.failure_kind
        elif isinstance(error, _UnspecifiedTemporaryRead):
            kind = "temporary"
        else:
            kind = "timeout" if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)) else "transport"
    else:
        kinds: dict[int, ReadFailureKind] = {403: "permission", 404: "missing", 500: "unknown"}
        kind = kinds[status]
    return {"read_failure": status, "read_failure_kind": kind}


def read_failure_diagnostic(error: Exception) -> str:
    if isinstance(error, _RemoteReadError) and error.diagnostic:
        return diagnostic_excerpt(error.diagnostic, collapse_whitespace=True, tail_chars=STDERR_EXCERPT_MAX_CHARS)
    prefix = f"{type(error).__name__}: "
    reason = diagnostic_excerpt(str(error), collapse_whitespace=True, tail_chars=STDERR_EXCERPT_MAX_CHARS - len(prefix))
    return prefix + reason


def is_remote_defect(error: Exception) -> bool:
    return isinstance(error, _RemoteReadError) and bool(error.diagnostic)


def raise_read_failure(status: int, kind: object = None, *, diagnostic: object = None) -> typing.NoReturn:
    if status == 404:
        raise FileNotFoundError("記録が見つかりません。")
    if status == 503:
        if kind == "transport":
            raise ConnectionError("記録を転送する接続が中断しました。")
        if kind == "timeout":
            raise TimeoutError("記録を時間内に取得できません。")
        raise _UnspecifiedTemporaryRead("記録を一時的に取得できません。")
    if status == 403 and kind == "permission":
        raise PermissionError("記録を読み取れません。")
    raise _RemoteReadError(diagnostic if isinstance(diagnostic, str) else None)


def stderr_excerpt(stderr: bytes) -> str:
    text = diagnostic_excerpt(
        stderr.decode("utf-8", errors="replace").strip(),
        collapse_whitespace=True,
        tail_chars=STDERR_EXCERPT_MAX_CHARS,
        omission="...",
    )
    return text or "標準エラー出力はありません"


class ServeStopping(Exception):  # noqa: N818  # 停止要求による打ち切りを表すため`Error`を付けない
    pass


def raise_if_stopping(stop: threading.Event | None) -> None:
    if stop is not None and stop.is_set():
        raise ServeStopping


SSH_CREATIONFLAGS = windows_job.CREATE_NO_WINDOW if sys.platform == "win32" else 0
"""コンソールなしの`atk serve`の`ssh`ごとに、Windowsが端末のタブを開くのを防ぐ。 pyfltr: allow-comment(外部制約)"""


async def run_ssh(cmd: list[str], timeout: float) -> tuple[int, bytes, bytes]:
    from agent_toolkit._atk.ssh import ssh_mux  # noqa: PLC0415

    proc = await ssh_mux.create_process(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=SSH_CREATIONFLAGS,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        await _terminate(proc)
        raise CommandTimeoutError(cmd, timeout) from None
    except asyncio.CancelledError:
        await _terminate(proc)
        raise
    assert proc.returncode is not None
    return proc.returncode, stdout, stderr


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.shield(asyncio.wait_for(proc.wait(), timeout=_SSH_TERMINATE_TIMEOUT_SEC))
    except TimeoutError, asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(proc.wait())


_HELPER_LOCATION = base64.b64encode(pathlib.Path(__file__).with_name("helper_location.py").read_bytes()).decode("ascii")


def remote_bootstrap(helper_name: str) -> str:
    """接続先の作業ツリーは更新とレーンの取り込みで常駐の稼働中に変わるため、`helper_location.py`が公開中の配布物のヘル
    パーを選び、なければ作業ツリーのものを選ぶ。
    接続先のバージョンに頼らずに選べるよう、`helper_location.py`の本文を接続元から送る。
    稼働中の配布物は、片付けの判定（`pytools/_internal/claude_plugin_references.py`）が作業ディレクトリで見分ける。
    クオートはPOSIXシェル/cmd.exe共通のダブルクォートのみを使うため本文にダブルクォートを含めず、`$`・`%`・`<`・`>`・
    `|`・`&`・`^`はPOSIXシェル/cmd.exe双方で意味を持つため本文に含めない。
    Windowsはロケールを指定しない場合にUTF-8とは限らないため、ヘルパー本体の読み込みと標準入出力はエンコーデ
    ィングを明示する。
    cp932では2バイト目に`0x5C`を含む文字があり、JSON文字列をUTF-8として受信するとそのバイトが不正な逆斜線エスケープと
    して解釈されるためである。
    ヘルパー本体は`exec`で読み込むため、`python -c`が用意する実行名前空間をそのまま使う。
    この名前空間には`__file__`がなく、ヘルパーが自身の設置場所を`__file__`から解決できないため、`exec`の前にヘルパー
    本体の絶対パスを`__file__`へ束縛し、通常のスクリプト実行と同じ属性を与える。 pyfltr: allow-comment(外部制約)
    """
    return (
        "import base64, os, sys; "
        "sys.stdout.reconfigure(encoding='utf-8', newline=chr(10)); "
        "sys.stdin.reconfigure(encoding='utf-8'); "
        f"exec(base64.b64decode('{_HELPER_LOCATION}')); "
        f"p = helper_path(os.path.expanduser('~'), '{helper_name}'); "
        "__file__ = str(p); "
        "exec(compile(p.read_text(encoding='utf-8'), str(p), 'exec'))"
    )


SESSIONS_BOOTSTRAP = remote_bootstrap("atk_serve_sessions_remote_helper.py")


def _time_left(deadline: float, command: list[str]) -> float:
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise CommandTimeoutError(command, 0)
    return remaining


async def _resolved_pythons(host: str, *, ssh_options: tuple[str, ...], deadline: float) -> typing.AsyncGenerator[str]:
    """uvは`3.15`の指定を、管理Pythonのマイナーバージョンを指すジャンクション（`cpython-3.15-windows-x86_64-none`）を
    経由して解決する。
    ジャンクションは非昇格のuvが作り、WindowsのSSHのセッションは昇格したトークンで動くため、RedirectionGuardがジャンクションをたどら
    せず、`os error 448`で起動できない。 pyfltr: allow-comment(外部制約)
    """
    command = ["ssh", *ssh_options, host, "uv", "python", "list", "--only-installed", "--cache-dir", _HELPER_UV_CACHE]
    command += ["--no-python-downloads", "--output-format", "json", _PYTHON_MINOR]
    remaining = _time_left(deadline, command)
    try:
        returncode, stdout, stderr = await run_ssh(command, timeout=min(_RESOLVE_TIMEOUT_SEC, remaining))
    except subprocess.TimeoutExpired:
        if remaining <= _RESOLVE_TIMEOUT_SEC:
            raise
        yield _PYTHON_MINOR
        returncode, stdout, stderr = await run_ssh(command, timeout=_time_left(deadline, command))
    if returncode == _SSH_CONNECTION_FAILED:
        raise RemoteHelperError(returncode, stderr)
    try:
        entries = json.loads(stdout) if returncode == 0 else []
    except ValueError:
        entries = []
    pattern = re.compile(re.escape(_PYTHON_MINOR) + r"\.(\d+)")
    patches = [
        int(match.group(1))
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, dict)
        and entry.get("implementation") == "cpython"
        and (match := pattern.fullmatch(str(entry.get("version", ""))))
    ]
    yield f"{_PYTHON_MINOR}.{max(patches)}" if patches else _PYTHON_MINOR


def _uv_run_python(python: str, *, offline: bool) -> list[str]:
    """リモートが普段使うuvキャッシュを使うと、ヘルパーが動く間リモートの`uv cache prune`がロック待ちで保留され続けるた
    め、リモートヘルパーだけが使う専用キャッシュで起動する。
    uvは`--with`の依存を起動のたびに解決し、索引の応答のキャッシュの期限（PyPIは600秒）を過ぎると索引へ問い合わせ、索
    引へ到達できなければ依存が専用キャッシュにあっても起動に失敗する。
    WindowsのSSHのセッションは昇格したトークンで動くため、`-B`でチェックアウトへ`.pyc`を書かない。
    pyfltr: allow-comment(外部制約)
    """
    return [
        "uv",
        "run",
        "--cache-dir",
        _HELPER_UV_CACHE,
        *(["--offline"] if offline else []),
        "--no-project",
        "--no-python-downloads",
        "--python",
        python,
        "--with",
        '"watchdog>=6.0.0,!=7.0.0"',
        "--with",
        '"platformdirs>=4.0"',
        "--with",
        '"psutil>=7.2"',
        "--with",
        '"filelock>=3.30"',
        "--with",
        '"markdown-it-py[linkify]>=4.0.0"',
        "--with",
        '"pydantic>=2"',
        "--with",
        '"pyyaml"',
        "python",
        "-B",
    ]


MUX_SERVER_BOOTSTRAP = "import base64, sys; exec(compile(base64.b64decode(sys.stdin.buffer.readline()), 'atk-ssh-mux', 'exec'))"


def _remote_command_line(argv: typing.Sequence[str]) -> str:
    r"""Windowsの`subprocess.list2cmdline`は空白を含まないダブルクォート付き要素（`'"pydantic>=2"'`など）を外側の引用符な
    しの`\"pydantic>=2\"`へ変換し、MSYS2/OpenSSH系の`ssh.exe`経由でリモートPOSIXシェルの引用と`>`解釈が崩れる。
    pyfltr: allow-comment(外部制約)
    """
    return " ".join(argv)


def mux_server_argv(python: str) -> list[str]:
    return [
        _remote_command_line(
            [
                "uv",
                "run",
                "--cache-dir",
                _HELPER_UV_CACHE,
                "--offline",
                "--no-project",
                "--no-python-downloads",
                "--python",
                python,
                "python",
                "-B",
                "-c",
                f'"{MUX_SERVER_BOOTSTRAP}"',
            ]
        )
    ]


async def mux_pythons(host: str, deadline: float) -> typing.AsyncGenerator[str]:
    remembered = _remote_pythons.get(host)
    if remembered is not None:
        yield remembered
    async with contextlib.aclosing(_resolved_pythons(host, ssh_options=SSH_SESSION_OPTIONS, deadline=deadline)) as pythons:
        async for python in pythons:
            if python != remembered:
                yield python


def remember_python(host: str, python: str) -> None:
    _remote_pythons[host] = python


def remote_command_argv(bootstrap: str, op: str, args: list[str], *, python: str, offline: bool) -> list[str]:
    return [_remote_command_line([*_uv_run_python(python, offline=offline), "-c", f'"{bootstrap}"', op, *args])]


@dataclasses.dataclass(frozen=True)
class _Attempt:
    python: str
    offline: bool


async def _attempts(host: str, ssh_options: tuple[str, ...], deadline: float) -> typing.AsyncGenerator[_Attempt]:
    tried: set[_Attempt] = set()
    remembered = _remote_pythons.get(host)
    if remembered is not None:
        tried.add(_Attempt(remembered, offline=True))
        yield _Attempt(remembered, offline=True)
    async with contextlib.aclosing(_resolved_pythons(host, ssh_options=ssh_options, deadline=deadline)) as pythons:
        async for python in pythons:
            for attempt in (_Attempt(python, offline=True), _Attempt(python, offline=False)):
                if attempt not in tried:
                    tried.add(attempt)
                    yield attempt


def _check_remote_result(request: str, returncode: int, stderr: bytes) -> bool:
    prefix = re.escape(request.encode("ascii"))
    started_line = re.compile(rb"^" + _HELPER_STARTED.encode() + rb" " + prefix + rb"\r?$\n?", re.MULTILINE)
    finished_line = re.compile(rb"^" + _HELPER_FINISHED.encode() + rb" " + prefix + rb" ([0-9]+)\r?$\n?", re.MULTILINE)
    started = started_line.search(stderr)
    finished = finished_line.search(stderr)
    diagnostic = finished_line.sub(b"", started_line.sub(b"", stderr))
    if started and (not finished or started.start() > finished.start()):
        raise RemoteHelperError(returncode or 1, b"Remote operation result unknown\n" + diagnostic)
    if finished and started and int(finished[1]) == returncode:
        if returncode != 0:
            raise RemoteHelperError(returncode, diagnostic, operation_exited=True)
        return True
    if returncode == 0 or finished:
        raise RemoteHelperError(returncode or 1, diagnostic + b"\nUnmatched remote operation result")
    return False


async def _launch(
    host: str, ssh_options: tuple[str, ...], program: list[str], *, timeout: float, request: str | None = None
) -> tuple[str, bytes]:
    deadline = asyncio.get_running_loop().time() + timeout
    failure: RemoteHelperError | None = None
    try:
        async with contextlib.aclosing(_attempts(host, ssh_options, deadline)) as attempts:
            async for attempt in attempts:
                remote_line = _remote_command_line([*_uv_run_python(attempt.python, offline=attempt.offline), *program])
                command = ["ssh", *ssh_options, host, remote_line]
                returncode, stdout, stderr = await run_ssh(command, timeout=_time_left(deadline, command))
                completed = request is not None and _check_remote_result(request, returncode, stderr)
                if returncode == 0 or completed:
                    _remote_pythons[host] = attempt.python
                    return attempt.python, stdout
                failure = RemoteHelperError(returncode, stderr)
                if returncode == _SSH_CONNECTION_FAILED:
                    raise failure
    except subprocess.TimeoutExpired as error:
        raise CommandTimeoutError(error.cmd, timeout) from None
    assert failure is not None
    raise failure


async def run_remote_helper(
    bootstrap: str,
    host: str,
    op: str,
    args: list[str],
    *,
    ssh_options: tuple[str, ...],
    timeout: float,
    reuse_connection: bool = True,
) -> str:
    request = secrets.token_hex(16)
    code = (
        f"__name__ = 'atk_remote_request'; {bootstrap}; operation = main; "
        f"print('{_HELPER_STARTED} {request}', file=sys.stderr, flush=True); "
        "result = operation(); "
        f"print('{_HELPER_FINISHED} {request}', result, file=sys.stderr, flush=True); "
        "sys.exit(result)"
    )
    try:
        options, remaining, _ = (
            await _shared_ssh_options(host, ssh_options, timeout) if reuse_connection else (ssh_options, timeout, None)
        )
        _, stdout = await _launch(host, options, ["-c", f'"{code}"', op, *args], timeout=remaining, request=request)
    except subprocess.TimeoutExpired as error:
        raise CommandTimeoutError(error.cmd, timeout) from None
    return stdout.decode("utf-8")


# 接続先のヘルパーも本モジュールを読むため、接続元専用の依存は使う関数の中で読み込む。
# pyfltr: allow-comment(判断の理由)
async def run_remote_read(bootstrap: str, host: str, op: str, args: list[str], *, timeout: float) -> str:
    from agent_toolkit._common import network_retry  # noqa: PLC0415

    first_attempt = True

    async def read(remaining: float) -> str:
        nonlocal first_attempt
        options = {} if first_attempt else {"reuse_connection": False}
        first_attempt = False
        return await run_remote_helper(bootstrap, host, op, args, ssh_options=SSH_SESSION_OPTIONS, timeout=remaining, **options)

    return await network_retry.retry_call_async(
        read,
        deadline=time.monotonic() + timeout,
        max_retries=2,
        retry_if=lambda error: isinstance(error, RemoteHelperError) and error.transient_ssh_failure,
        logger=_LOG,
        loglevel=logging.INFO,
    )


async def _shared_ssh_options(host: str, options: tuple[str, ...], timeout: float) -> tuple[tuple[str, ...], float, str | None]:
    from agent_toolkit._atk.ssh import ssh_transport  # noqa: PLC0415
    from agent_toolkit._common import process_tree  # noqa: PLC0415

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    cancelled = threading.Event()

    def connect() -> str | None:
        with process_tree.cancel_scope(cancelled):
            return ssh_transport.control_path(host, timeout)

    try:
        socket = await asyncio.to_thread(connect)
    except asyncio.CancelledError:
        cancelled.set()
        raise
    except subprocess.CalledProcessError as error:
        raise RemoteHelperError(error.returncode, error.stderr or b"") from error
    shared_options = (*ssh_transport.client_options(socket), *options)
    return shared_options, _time_left(deadline, ["ssh", *shared_options, host]), socket


async def send_rpc_request[T](
    proc: asyncio.subprocess.Process,
    send_lock: asyncio.Lock,
    line: str,
    future: asyncio.Future[T],
    *,
    op: str,
    timeout: float,
) -> T:
    assert proc.stdin is not None
    async with send_lock:
        proc.stdin.write(line.encode("utf-8"))
        await proc.stdin.drain()
    try:
        return await asyncio.wait_for(future, timeout=timeout)
    except TimeoutError:
        raise TimeoutError(f"op={op}のRPCの応答が上限の{timeout:g}秒以内に届きませんでした") from None


def raise_if_cancelling() -> None:
    """常駐接続のタスクは、キャンセルされた場合も子プロセスの段階的な終了を完了させるため、後始末の待機で
    `CancelledError`を吸収する。
    停止処理はタスクをキャンセルして完了を待つため、吸収したまま再接続へ進むと新しい子プロセスの出力を待ち続けて停止
    処理が完了しない。 pyfltr: allow-comment(判断の理由)
    """
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


async def start_resident_helper(
    bootstrap: str,
    host: str,
    *,
    ssh_options: tuple[str, ...],
    stream_limit: int,
    logger: logging.Logger,
    label: str,
) -> tuple[asyncio.subprocess.Process, asyncio.Task[None]]:
    """ヘルパーは初回の一覧を1行のJSONで出力し、`asyncio`が標準で使う64KiBの上限を超えると`readline()`が例外を送出するた
    め、行の上限を`stream_limit`で与える。 pyfltr: allow-comment(外部制約)
    """
    from agent_toolkit._atk.ssh import ssh_transport  # noqa: PLC0415

    options, remaining, socket = await _shared_ssh_options(host, ssh_options, _PREPARE_TIMEOUT_SEC)
    python, _ = await _launch(host, options, ["-c", "pass"], timeout=remaining)

    from agent_toolkit._atk.ssh import ssh_mux  # noqa: PLC0415

    proc = await ssh_mux.create_process(
        "ssh",
        *options,
        host,
        *remote_command_argv(bootstrap, "serve", [], python=python, offline=True),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=stream_limit,
        creationflags=SSH_CREATIONFLAGS,
    )
    ssh_transport.track_resident(socket, proc)
    assert proc.stderr is not None
    return proc, asyncio.create_task(_drain_stderr(proc.stderr, logger=logger, label=label, host=host))


async def _drain_stderr(stream: asyncio.StreamReader, *, logger: logging.Logger, label: str, host: str) -> None:
    try:
        while True:
            line = await stream.readline()
            if not line:
                return
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                logger.warning("%s stderr host=%s: %s", label, host, text)
    except Exception as error:  # noqa: BLE001  # 標準エラー出力の読取の失敗は警告に残す
        logger.warning("%sの標準エラー出力読取に失敗 host=%s: %s", label, host, error)


async def stop_resident_helper(
    proc: asyncio.subprocess.Process | None,
    stderr_task: asyncio.Task[None] | None,
    *,
    grace_timeout: float = TERMINATE_GRACE_TIMEOUT_SEC,
) -> bool:
    """停止を確認できないまま再接続すると、残ったヘルパーと新しいヘルパーが同じ遠隔資源を使い、旧プロセスの参照も失う。
    pyfltr: allow-comment(判断の理由)
    """
    if stderr_task is not None:
        stderr_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stderr_task
    if proc is None or proc.returncode is not None:
        return True
    if proc.stdin is not None and not proc.stdin.is_closing():
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            proc.stdin.close()
    if await _wait_with_timeout(proc, grace_timeout):
        return True
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    if await _wait_with_timeout(proc, grace_timeout):
        return True
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    if await _wait_with_timeout(proc, grace_timeout):
        return True
    _LOG.warning(
        "常駐ヘルパーの終了を確認できないため再接続を止める pid=%s。次の再接続の前に同じプロセスの停止を再試行する。"
        "残り続ける場合はPIDのプロセスを確認して終了させる",
        proc.pid,
    )
    return False


async def stop_resident_helper_until_confirmed(
    proc: asyncio.subprocess.Process | None,
    stderr_task: asyncio.Task[None] | None,
    *,
    backoff: float,
) -> None:
    if await stop_resident_helper(proc, stderr_task):
        return
    while True:
        raise_if_cancelling()
        await asyncio.sleep(backoff)
        if await stop_resident_helper(proc, None):
            return


async def _wait_with_timeout(proc: asyncio.subprocess.Process, timeout: float) -> bool:
    if proc.returncode is not None:
        return True
    with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    return proc.returncode is not None
