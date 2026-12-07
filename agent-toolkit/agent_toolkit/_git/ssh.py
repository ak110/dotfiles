import hashlib
import os
import pathlib
import shlex
import stat
from collections.abc import Mapping

from agent_toolkit._common import private_directory, storage_locations
from agent_toolkit._common.atomic_file import atomic_write

_DEFAULT = ("ssh", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3")
PLAIN_COMMAND = shlex.join(_DEFAULT)


def command(environment: Mapping[str, str]) -> str:
    if os.name != "posix":
        return PLAIN_COMMAND
    runtime = _private_runtime(environment)
    if runtime is None:
        return PLAIN_COMMAND
    directory = runtime / "atk-git"
    home = pathlib.Path(storage_locations.environment_directory("HOME", environment) or storage_locations.process_home())
    scope = hashlib.sha256(os.fsencode(home)).hexdigest()[:8]
    if len(os.fsencode(directory / f"{scope}.{'0' * 40}")) > 97:
        return PLAIN_COMMAND
    try:
        directory.mkdir(mode=private_directory.MODE, exist_ok=True)
        if not _private_directory(directory):
            return PLAIN_COMMAND
        config = directory / f"config.{scope}"
        if config.is_symlink():
            return PLAIN_COMMAND
        body = (
            f"Include {_quoted(home / '.ssh' / 'config')}\n"
            "Host *\n"
            "Include /etc/ssh/ssh_config\n"
            "Host *\n"
            "    ControlMaster auto\n"
            "    ControlPersist 600\n"
            f"    ControlPath {_quoted(directory / f'{scope}.%C')}\n"
        )
        if not config.is_file() or config.read_text(encoding="utf-8") != body:
            atomic_write(config, body)
        return shlex.join([*_DEFAULT, "-F", str(config)])
    except OSError, ValueError:
        return PLAIN_COMMAND


def _private_runtime(environment: Mapping[str, str]) -> pathlib.Path | None:
    for candidate in (environment.get("XDG_RUNTIME_DIR"), f"/run/user/{os.getuid()}"):
        if candidate and (path := pathlib.Path(candidate)).is_absolute() and _private_directory(path):
            return path
    return None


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
