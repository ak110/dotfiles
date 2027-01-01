"""デフォルトの時間上限: `run`は、呼び出し側が`timeout`を渡さず`timeout_scope`の期限もない場合、大域オプションを除いた最
初のサブコマンドの区分から上限を決める。
外部の応答が止まっても有限の時間で終わり、共有ロックを保持したまま後続を止めないためである。
- データを転送するリモートとの通信（`fetch`、`pull`、`push`、`clone`、`submodule`、`remote update`）: 300秒
- データを転送しないリモートとの通信（`ls-remote`、`remote update`以外の`remote`）: 60秒
- ローカルの照会（`rev-parse`、`status`、`config`、`log`、`cat-file`、`diff`など）: 30秒
- 作業ツリーを書き換える操作と、どの区分にも当たらないサブコマンド: 120秒
値は2026年11月10日の計測（`ls-remote`約1.2秒、1週間分の`fetch`約8秒、全履歴54MiBの`clone`約258秒、2,076ファイルの取り
出し約4.6秒、`status`約0.2秒）の数十倍とし、遅い回線や大きなリポジトリでも打ち切らず、ユーザーが停止と判断して手作業
で止めるより先に終わる長さにした。
時間上限の付く呼び出しは常に子孫まで止める起動を使う。
gitが起動したsshなどがパイプを保持したまま残ると、親だけを止める起動は時間切れの後も戻らないためである。
pyfltr: allow-comment(判断の理由)
"""

import contextlib
import contextvars
import math
import os
import pathlib
import re
import subprocess
import sys
import time
import typing
from collections.abc import Callable, Collection, Generator, Mapping, Sequence

from agent_toolkit._common.git_options import GLOBAL_OPTIONS_WITH_VALUE
from agent_toolkit._git.environment import repository_environment
lazy import agent_toolkit._git.ssh as ssh
lazy from agent_toolkit._common import network_failures, network_retry, process_tree

# stale_lockはコマンドを使うため、遅延インポートで実行時の循環を避ける。 pyfltr: allow-comment(判断の理由)
lazy from agent_toolkit._git import stale_lock

type _Cwd = str | pathlib.Path | None
type _Stream = int | typing.IO[typing.Any] | None
_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("git_deadline", default=None)
_INDEX_UPDATE: contextvars.ContextVar[Callable[[], contextlib.AbstractContextManager[typing.BinaryIO]] | None] = (
    contextvars.ContextVar("git_index_update", default=None)
)


@contextlib.contextmanager
def index_update_scope(update: Callable[[], contextlib.AbstractContextManager[typing.BinaryIO]]) -> Generator[None]:
    token = _INDEX_UPDATE.set(update)
    try:
        yield
    finally:
        _INDEX_UPDATE.reset(token)


TRANSFER_TIMEOUT_SECONDS = 300.0

REMOTE_QUERY_TIMEOUT_SECONDS = 60.0

LOCAL_QUERY_TIMEOUT_SECONDS = 30.0

MUTATION_TIMEOUT_SECONDS = 120.0

_TRANSFER_SUBCOMMANDS = frozenset({"fetch", "pull", "push", "clone", "submodule"})
_REMOTE_QUERY_SUBCOMMANDS = frozenset({"ls-remote", "remote"})
_LOCAL_QUERY_SUBCOMMANDS = frozenset(
    {
        "rev-parse",
        "status",
        "config",
        "log",
        "cat-file",
        "diff",
        "diff-index",
        "diff-tree",
        "diff-files",
        "show",
        "show-ref",
        "ls-files",
        "ls-tree",
        "rev-list",
        "merge-base",
        "for-each-ref",
        "symbolic-ref",
        "describe",
        "name-rev",
        "check-ignore",
        "check-attr",
        "var",
        "version",
    }
)

_CWD_ATTRIBUTE = "git_cwd"


@contextlib.contextmanager
def timeout_scope(seconds: float) -> Generator[None]:
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Gitの期限は正の有限秒数で指定する")
    current = _DEADLINE.get()
    token = _DEADLINE.set(min(time.monotonic() + seconds, current) if current is not None else time.monotonic() + seconds)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


@contextlib.contextmanager
def independent_timeout_scope(seconds: float) -> Generator[None]:
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Gitの期限は正の有限秒数で指定する")
    token = _DEADLINE.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def remaining_timeout() -> float | None:
    deadline = _DEADLINE.get()
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def command_line(args: Sequence[str]) -> list[str]:
    return ["git", *args]


def default_timeout(args: Sequence[str]) -> float:
    if (index := _command_index(args)) is not None:
        word = args[index]
        words = iter(args[index + 1 :])
        if word in _TRANSFER_SUBCOMMANDS:
            return TRANSFER_TIMEOUT_SECONDS
        if word == "remote" and next((rest for rest in words if not rest.startswith("-")), None) == "update":
            return TRANSFER_TIMEOUT_SECONDS
        if word in _REMOTE_QUERY_SUBCOMMANDS:
            return REMOTE_QUERY_TIMEOUT_SECONDS
        if word in _LOCAL_QUERY_SUBCOMMANDS:
            return LOCAL_QUERY_TIMEOUT_SECONDS
    return MUTATION_TIMEOUT_SECONDS


def _command_index(args: Sequence[str]) -> int | None:
    words = iter(enumerate(args))
    for index, word in words:
        if word in GLOBAL_OPTIONS_WITH_VALUE:
            next(words, None)
        elif not word.startswith("-"):
            return index
    return None


def _selects_repository(options: Sequence[str]) -> bool:
    return any(option == "-C" or option.partition("=")[0] == "--git-dir" for option in options)


def timeout_cwd(error: subprocess.TimeoutExpired) -> str | None:
    return getattr(error, _CWD_ATTRIBUTE, None)


def _timeout_error(
    args: Sequence[str], seconds: float, cwd: _Cwd, *, stdout: str | bytes | None = None, stderr: str | bytes | None = None
) -> subprocess.TimeoutExpired:
    error = process_tree.CommandTimeoutError(command_line(args), seconds, output=stdout, stderr=stderr)
    setattr(error, _CWD_ATTRIBUTE, str(pathlib.Path.cwd() if cwd is None else cwd))
    return error


@typing.overload
def run(
    args: Sequence[str],
    cwd: _Cwd = None,
    *,
    check: bool = False,
    capture_output: bool = False,
    text: typing.Literal[True],
    timeout: float | None = None,
    input: str | None = None,  # noqa: A002
    env: Mapping[str, str] | None = None,
    stdout: _Stream = None,
    stderr: _Stream = None,
    recover_stale_lock: bool = True,
) -> subprocess.CompletedProcess[str]: ...


@typing.overload
def run(
    args: Sequence[str],
    cwd: _Cwd = None,
    *,
    check: bool = False,
    capture_output: bool = False,
    text: typing.Literal[False] = False,
    timeout: float | None = None,
    input: bytes | None = None,  # noqa: A002
    env: Mapping[str, str] | None = None,
    stdout: _Stream = None,
    stderr: _Stream = None,
    recover_stale_lock: bool = True,
) -> subprocess.CompletedProcess[bytes]: ...


def run(
    args: Sequence[str],
    cwd: _Cwd = None,
    *,
    check: bool = False,
    capture_output: bool = False,
    text: bool = False,
    timeout: float | None = None,
    input: str | bytes | None = None,  # noqa: A002
    env: Mapping[str, str] | None = None,
    stdout: _Stream = None,
    stderr: _Stream = None,
    recover_stale_lock: bool = True,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    r"""`subprocess`のテキストモードはWindowsで`\\n`を`\\r\\n`へ変えるため、本関数は子プロセスをバイト列で起動して出力だ
    けを復号する。 pyfltr: allow-comment(外部制約)
    """
    raw_input = input.encode("utf-8") if isinstance(input, str) else input
    index = _command_index(args)
    command = args[index] if index is not None else ""
    if env is None and (cwd is not None or _selects_repository(args[:index])):
        environment = repository_environment()
        env = None if environment == os.environ else environment
    if index is not None and command in {"fetch", "ls-remote", "clone", "pull", "push"} and raw_input is None:
        limit = default_timeout(args) if timeout is None else timeout
        if (outer := _DEADLINE.get()) is not None:
            limit = min(limit, max(0, outer - time.monotonic()))
        if limit <= 0:
            raise _timeout_error(args, limit, cwd)
        try:
            with timeout_scope(limit):
                result = _network_operation(
                    args, index, cwd, capture_output, limit, env, stdout, stderr, text, recover_stale_lock
                )
                deadline = _DEADLINE.get()
                if deadline is not None and time.monotonic() >= deadline:
                    raise _timeout_error(args, limit, cwd, stdout=result.stdout, stderr=result.stderr)
        except subprocess.TimeoutExpired as error:
            raise _timeout_error(args, limit, cwd, stdout=error.output, stderr=error.stderr) from None
    else:
        result = _attempt(args, cwd, capture_output, timeout, raw_input, env, stdout, stderr, text)
        if recover_stale_lock and result.returncode and isinstance(result.stderr, bytes) and b".lock" in result.stderr:
            result = _recover_and_retry(result, args, cwd, capture_output, timeout, raw_input, env, stdout, stderr, text)
    if text:
        result = subprocess.CompletedProcess(result.args, result.returncode, _decode(result.stdout), _decode(result.stderr))
    if check:
        result.check_returncode()
    return result


def _network_operation(
    args: Sequence[str],
    index: int,
    cwd: _Cwd,
    capture_output: bool,
    timeout: float,
    env: Mapping[str, str] | None,
    stdout: _Stream,
    stderr: _Stream,
    text: bool,
    recover_stale_lock: bool,
) -> subprocess.CompletedProcess[bytes]:
    command = args[index]
    push_arguments = args[index + 1 :]
    pinned_push = (
        command == "push"
        and len(push_arguments) == 3
        and push_arguments[0] == "--"
        and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64}):refs/heads/.+", push_arguments[-1]) is not None
    )
    deadline = time.monotonic() + timeout
    if (outer := _DEADLINE.get()) is not None:
        deadline = min(deadline, outer)

    def probe(*words: str) -> subprocess.CompletedProcess[bytes]:
        return _attempt([*args[:index], *words], cwd, True, deadline - time.monotonic(), None, env, None, None, False)

    def snapshot() -> bytes | None:
        if command == "pull":
            head = probe("rev-parse", "--verify", "HEAD")
            paths = probe(
                "rev-parse",
                "--path-format=absolute",
                "--git-path",
                "MERGE_HEAD",
                "--git-path",
                "rebase-merge",
                "--git-path",
                "rebase-apply",
            )
            if head.returncode or paths.returncode or len(paths.stdout.splitlines()) != 3:
                return None
            return None if any(os.path.lexists(os.fsdecode(path)) for path in paths.stdout.splitlines()) else head.stdout
        if command != "push" or pinned_push:
            return b""
        if push_arguments:
            return None
        refs = probe("show-ref")
        configuration = probe("config", "--null", "--list")
        head = probe("symbolic-ref", "--quiet", "HEAD")
        if refs.returncode or configuration.returncode or head.returncode:
            return None
        return b"\0".join((refs.stdout, configuration.stdout, head.stdout))

    environment = os.environ if env is None else env
    git_env: Mapping[str, str] | None = env
    plain_env: Mapping[str, str] | None = env
    reconnect_env: Mapping[str, str] | None = None
    if (
        not any(name in environment for name in ("GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT"))
        and probe("config", "--get", "core.sshCommand").returncode == 1
    ):
        git_env = {
            **environment,
            "GIT_SSH_COMMAND": ssh.command(environment),
            "GIT_SSH_VARIANT": "ssh",
        }
        plain_env = {**environment, "GIT_SSH_COMMAND": ssh.PLAIN_COMMAND, "GIT_SSH_VARIANT": "ssh"}
        if (reconnect := ssh.reconnect_command(environment)) is not None:
            reconnect_env = {**environment, "GIT_SSH_COMMAND": reconnect, "GIT_SSH_VARIANT": "ssh"}
    before = snapshot()
    forward_stderr = not capture_output and stderr is None
    pipe = subprocess.PIPE if forward_stderr else stderr
    last: subprocess.CompletedProcess[bytes] | None = None

    def unchanged() -> bool:
        return before is not None and snapshot() == before

    def execute(remaining: float) -> subprocess.CompletedProcess[bytes]:
        nonlocal last
        if last is not None and snapshot() != before:
            last.check_returncode()
        attempt_env = plain_env if last is not None else git_env
        result = _attempt(args, cwd, capture_output, remaining, None, attempt_env, stdout, pipe, text)
        if last is None and reconnect_env is not None and _auth_rejected(result) and (command != "pull" or unchanged()):
            # 使い回す接続は前の鍵で認証したまま残るため、鍵を替えた後はその接続だけが拒まれる。 pyfltr: allow-comment(外部制約)
            attempt_env = reconnect_env
            result = _attempt(args, cwd, capture_output, deadline - time.monotonic(), None, attempt_env, stdout, pipe, text)
        if recover_stale_lock and result.returncode and isinstance(result.stderr, bytes) and b".lock" in result.stderr:
            result = _recover_and_retry(
                result, args, cwd, capture_output, deadline - time.monotonic(), None, attempt_env, stdout, pipe, text
            )
        last = result
        result.check_returncode()
        return result

    def retryable(error: Exception) -> bool:
        if not isinstance(error, subprocess.CalledProcessError):
            return False
        raced = command == "fetch" and _lost_ref_race(error.stderr, cwd)
        if not raced and not network_failures.is_transient_process_failure(error.returncode, error.stderr):
            return False
        try:
            return unchanged()
        except subprocess.TimeoutExpired:
            return False

    try:
        result = network_retry.retry_call(execute, deadline=deadline, retry_if=retryable)
    except subprocess.CalledProcessError:
        if last is None:
            raise
        result = last
    if forward_stderr and isinstance(result.stderr, bytes):
        if result.stderr:
            print(_decode(result.stderr), end="", file=sys.stderr)
        return subprocess.CompletedProcess(result.args, result.returncode, result.stdout)
    return result


def _auth_rejected(result: subprocess.CompletedProcess[bytes]) -> bool:
    return (
        result.returncode != 0
        and isinstance(result.stderr, bytes)
        and network_failures.is_auth_failure(result.stderr.decode("utf-8", errors="replace"))
    )


def _lost_ref_race(stderr: bytes | None, cwd: _Cwd) -> bool:
    """refごとの結果の行（`! `で始まる）で見分ける。その行を出さない
    `--quiet`と`--atomic`は、訳されない`cannot lock ref`で見分ける。
    `! [rejected]`（fast-forwardできない更新とタグの上書き）は、取り直しても変わらない。 pyfltr: allow-comment(外部制約)
    """
    if not isinstance(stderr, bytes):
        return False
    refused = [line for line in map(bytes.strip, stderr.splitlines()) if line.startswith(b"! ")]
    if any(line.startswith(b"! [rejected]") for line in refused) or not (refused or b"cannot lock ref" in stderr):
        return False
    return not stale_lock.remaining_locks(stderr.decode("utf-8", errors="replace"), cwd)


def _attempt(
    args: Sequence[str],
    cwd: _Cwd,
    capture_output: bool,
    timeout: float | None,
    raw_input: bytes | None,
    env: Mapping[str, str] | None,
    stdout: _Stream,
    stderr: _Stream,
    text: bool,
) -> subprocess.CompletedProcess[bytes]:
    deadline = _DEADLINE.get()
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _timeout_error(args, 0, cwd)
        timeout = remaining if timeout is None else min(timeout, remaining)
    elif timeout is None:
        timeout = default_timeout(args)
    if timeout <= 0:
        raise _timeout_error(args, 0, cwd)
    try:
        with contextlib.ExitStack() as stack:
            options = {}
            if (update := _INDEX_UPDATE.get()) is not None and args[0] in {"add", "commit"}:
                options["stdin"] = stack.enter_context(update())
                env = repository_environment()
            return _launch(
                command_line(args),
                cwd=cwd,
                check=False,
                capture_output=capture_output,
                timeout=timeout,
                input=raw_input,
                env=env,
                stdout=stdout,
                stderr=stderr,
                **options,
            )
    except subprocess.TimeoutExpired as e:
        captured = (_decode(e.output), _decode(e.stderr)) if text else (e.output, e.stderr)
        raise _timeout_error(args, e.timeout, cwd, stdout=captured[0], stderr=captured[1]) from e


def _recover_and_retry(
    result: subprocess.CompletedProcess[bytes],
    args: Sequence[str],
    cwd: _Cwd,
    capture_output: bool,
    timeout: float | None,
    raw_input: bytes | None,
    env: Mapping[str, str] | None,
    stdout: _Stream,
    stderr: _Stream,
    text: bool,
) -> subprocess.CompletedProcess[bytes]:
    """Gitはロック作成に失敗した時点で変更を始めていないため、再実行は安全である。 pyfltr: allow-comment(外部制約)"""
    deadline = _DEADLINE.get()
    limits = [None if deadline is None else deadline - time.monotonic(), timeout]
    recovery = stale_lock.recover_after_failure(
        result.stderr.decode("utf-8", errors="replace"),
        cwd,
        wait_seconds=stale_lock.lock_wait_seconds(*limits),
    )
    if recovery.retry:
        return _attempt(args, cwd, capture_output, timeout, raw_input, env, stdout, stderr, text)
    if recovery.diagnosis is None:
        return result
    extra = f"\n{recovery.diagnosis.text()}\n".encode()
    return subprocess.CompletedProcess(result.args, result.returncode, result.stdout, result.stderr + extra)


def _launch(command: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[bytes]:
    return process_tree.run_with_timeout(command, **kwargs)


def _decode(data: bytes | str | None) -> str | None:
    if data is None:
        return None
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    return data.replace("\r\n", "\n").replace("\r", "\n")


def run_quiet(
    args: list[str],
    cwd: str | pathlib.Path,
    *,
    forward_error_output: bool = True,
) -> None:
    result = run(args, cwd, check=False, capture_output=True, text=True)
    if result.returncode == 0:
        return
    error = subprocess.CalledProcessError(
        result.returncode,
        command_line(args),
        output=result.stdout,
        stderr=result.stderr,
    )
    if forward_error_output:
        forward_output(error)
    raise error


def forward_output(error: subprocess.CalledProcessError) -> None:
    for text in (error.output, error.stderr):
        if text:
            print(text, file=sys.stderr, end="")


def output(args: list[str], cwd: str | pathlib.Path) -> str:
    result = run(args, cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def query(args: Sequence[str], cwd: _Cwd = None, *, absent: Collection[int] = (), timeout: float | None = None) -> str | None:
    result = run(args, cwd, capture_output=True, text=True, timeout=timeout)
    if result.returncode in absent:
        return None
    result.check_returncode()
    return result.stdout
