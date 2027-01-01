import contextlib
import hashlib
import os
import pathlib
import shlex
import stat
import time
from collections.abc import Mapping

from agent_toolkit._common import private_directory, storage_locations
from agent_toolkit._common.atomic_file import atomic_write

_DEFAULT = ("ssh", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3")
PLAIN_COMMAND = shlex.join(_DEFAULT)
_CONFIG_PREFIX = "config."
_PRUNE_MARKER = ".last-prune"
_CONFIG_STALE_SECONDS = 3600.0
_TOUCH_INTERVAL_SECONDS = 60.0
_PRUNE_INTERVAL_SECONDS = 3600.0
_PRUNE_BATCH_LIMIT = 5000


def command(environment: Mapping[str, str]) -> str:
    config = _shared_config(environment)
    if config is None:
        return PLAIN_COMMAND
    # ControlMasterの常駐プロセスが呼び出し元の作業ツリーをcwdとして保持し、レーン回収を止めないよう`/`へ移る。
    # pyfltr: allow-comment(判断の理由)
    return shlex.join(["sh", "-c", f'cd / && exec {_shared_invocation(config)} "$@"', "_"])


def reconnect_command(environment: Mapping[str, str]) -> str | None:
    """`-O stop`は新しい利用だけを断り、その接続で通信中の処理は終わるまで続ける。
    `ControlPath=none`は、ユーザーの設定が使い回す接続も避ける。 pyfltr: allow-comment(外部制約)
    """
    config = _shared_config(environment)
    if config is None:
        return None
    invocation = _shared_invocation(config)
    stop = f'{invocation} -O stop "$@" </dev/null >/dev/null 2>&1'
    return shlex.join(["sh", "-c", f'cd / || exit; {stop}; exec {invocation} -o ControlPath=none "$@"', "_"])


def _shared_invocation(config: pathlib.Path) -> str:
    return shlex.join([*_DEFAULT, "-F", str(config)])


def _shared_config(environment: Mapping[str, str]) -> pathlib.Path | None:
    if os.name != "posix":
        return None
    runtime = _private_runtime(environment)
    if runtime is None:
        return None
    directory = runtime / "atk-git"
    home = pathlib.Path(storage_locations.environment_directory("HOME", environment) or storage_locations.process_home())
    scope = hashlib.sha256(os.fsencode(home)).hexdigest()[:8]
    if len(os.fsencode(directory / f"{scope}.{'0' * 40}")) > 97:
        return None
    try:
        directory.mkdir(mode=private_directory.MODE, exist_ok=True)
        if not _private_directory(directory):
            return None
        config = directory / f"{_CONFIG_PREFIX}{scope}"
        if config.is_symlink():
            return None
        body = (
            f"Include {_quoted(home / '.ssh' / 'config')}\n"
            "Host *\n"
            "Include /etc/ssh/ssh_config\n"
            "Host *\n"
            "    ControlMaster auto\n"
            "    ControlPersist 600\n"
            f"    ControlPath {_quoted(directory / f'{scope}.%C')}\n"
        )
        now = time.time()
        if not config.is_file() or config.read_text(encoding="utf-8") != body:
            atomic_write(config, body)
        else:
            with contextlib.suppress(OSError):
                cutoff = now - _TOUCH_INTERVAL_SECONDS
                if config.lstat().st_mtime <= cutoff:
                    os.utime(config, (now, now))
        _prune_stale_configs(directory, config, now=now)
        return config
    except OSError, ValueError:
        return None


def _prune_stale_configs(
    directory: pathlib.Path,
    current_config: pathlib.Path,
    *,
    now: float | None = None,
    stale_seconds: float = _CONFIG_STALE_SECONDS,
    prune_interval: float = _PRUNE_INTERVAL_SECONDS,
    batch_limit: int = _PRUNE_BATCH_LIMIT,
) -> int:
    current_time = time.time() if now is None else now
    marker = directory / _PRUNE_MARKER
    with contextlib.suppress(OSError):
        cutoff = current_time - prune_interval
        if marker.lstat().st_mtime > cutoff:
            return 0
    active_scopes: set[str] = set()
    candidates: list[tuple[str, os.DirEntry[str]]] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if name == _PRUNE_MARKER or name == current_config.name:
                    continue
                if name.startswith(_CONFIG_PREFIX):
                    candidates.append((name.removeprefix(_CONFIG_PREFIX), entry))
                elif "." in name:
                    active_scopes.add(name.split(".", 1)[0])
    except OSError:
        return 0
    removed = 0
    truncated = False
    cutoff = current_time - stale_seconds
    for scope, entry in candidates:
        if scope in active_scopes:
            continue
        try:
            info = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                continue
            if info.st_mtime <= cutoff:
                if removed >= batch_limit:
                    truncated = True
                    break
                os.unlink(entry.path)
                removed += 1
        except OSError:
            continue
    if not truncated:
        with contextlib.suppress(OSError):
            fd = os.open(marker, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
            os.utime(marker, (current_time, current_time))
    return removed


def _private_runtime(environment: Mapping[str, str]) -> pathlib.Path | None:
    configured = environment.get("XDG_RUNTIME_DIR")
    if configured is not None:
        path = pathlib.Path(configured)
        return path if configured and path.is_absolute() and _private_directory(path) else None
    if any(os.environ.get(name) for name in storage_locations.TEST_ENVS) and (
        os.environ.get(storage_locations.ALLOW_USER_STORAGE_ENV) != "1"
    ):
        return None
    path = pathlib.Path(f"/run/user/{os.getuid()}")
    return path if _private_directory(path) else None


def _private_directory(path: pathlib.Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def _quoted(path: pathlib.Path) -> str:
    value = str(path)
    if "\n" in value or "\r" in value:
        raise ValueError("SSHの設定ファイルで使えないパス")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
