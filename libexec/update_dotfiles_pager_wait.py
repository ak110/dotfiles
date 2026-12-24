"""gitはpagerの終了を待つ直前に標準出力と標準エラーを閉じるため、一覧の出力を終えたことを示す。
組込コマンドと外部コマンドは別名より優先されるため、設定の一致だけでは別名として実行された根拠にならない。
pyfltr: allow-comment(外部制約)
"""

import os
import pathlib
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable

import psutil
from agent_toolkit._git import command, stale_lock

_PROC = pathlib.Path("/proc")
_ALIAS_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
_CONFIG_ENVIRONMENT = re.compile(
    r"HOME|XDG_CONFIG_HOME|GIT_DIR|GIT_COMMON_DIR|GIT_CONFIG|GIT_CONFIG_(GLOBAL|SYSTEM|NOSYSTEM|PARAMETERS|COUNT|KEY_\d+|VALUE_\d+)"
)


def _is_git(argv0: str) -> bool:
    return os.path.basename(argv0) == "git"


def _waiting_for_child(pid: int) -> bool:
    stat = (_PROC / str(pid) / "stat").read_text(encoding="ascii")
    state = stat.rsplit(")", 1)[1].split()[0]
    wchan = (_PROC / str(pid) / "wchan").read_text(encoding="ascii").strip()
    return state == "S" and wchan == "do_wait"


def _closed_output(pid: int) -> bool:
    descriptors = set(os.listdir(_PROC / str(pid) / "fd"))
    return "1" not in descriptors and "2" not in descriptors


def _is_pager(process: psutil.Process) -> bool:
    argv = process.cmdline()
    if not argv or _is_git(argv[0]):
        return False
    return os.readlink(_PROC / str(process.pid) / "fd" / "0").startswith("pipe:")


def _finished_listing(process: psutil.Process) -> bool:
    argv = process.cmdline()
    if len(argv) != 2 or not _is_git(argv[0]) or argv[1] != "branch":
        return False
    children = process.children()
    return len(children) == 1 and _is_pager(children[0]) and _closed_output(process.pid) and _waiting_for_child(process.pid)


def _absolute(path: str) -> bool:
    return all(os.path.isabs(directory) for directory in path.split(os.pathsep))


def _external_command_exists(name: str, directories: Iterable[str]) -> bool:
    for directory in directories:
        try:
            os.lstat(os.path.join(directory, f"git-{name}"))
        except FileNotFoundError, NotADirectoryError:
            continue
        return True
    return False


def _git_output(arguments: list[str], cwd: str, env: dict[str, str]) -> str | None:
    result = command.run(arguments, cwd, env=env, capture_output=True, text=True, recover_stale_lock=False)
    return result.stdout if result.returncode == 0 else None


def _resolves_to_branch(process: psutil.Process, name: str, base_env: Callable[[], dict[str, str]]) -> bool:
    own_env = {key: value for key, value in base_env().items() if not key.startswith("GIT_")}
    parent_env = process.environ()
    search = parent_env.get("PATH", "").split(os.pathsep)
    if "GIT_EXEC_PATH" in parent_env or not _absolute(own_env.get("PATH", "")) or not _absolute(parent_env.get("PATH", "")):
        return False
    own_git = shutil.which("git", path=own_env["PATH"])
    if own_git is None or os.path.realpath(own_git) != os.path.realpath(_PROC / str(process.pid) / "exe"):
        return False
    cwd = process.cwd()
    builtins = _git_output(["--list-cmds=builtins"], cwd, own_env)
    exec_path = _git_output(["--exec-path"], cwd, own_env)
    if builtins is None or exec_path is None or name in builtins.split():
        return False
    if _external_command_exists(name, (exec_path.strip(), *search)):
        return False
    config_env = {key: value for key, value in own_env.items() if key not in {"HOME", "XDG_CONFIG_HOME"}}
    config_env.update((key, value) for key, value in parent_env.items() if _CONFIG_ENVIRONMENT.fullmatch(key))
    value = _git_output(["-C", cwd, "config", "--get", f"alias.{name}"], cwd, config_env)
    return value is not None and value.strip() == "branch"


def _alias_wrapper(process: psutil.Process, child_pid: int, base_env: Callable[[], dict[str, str]]) -> bool:
    argv = process.cmdline()
    if len(argv) != 2 or not _is_git(argv[0]) or not _ALIAS_NAME.fullmatch(argv[1]):
        return False
    if [child.pid for child in process.children()] != [child_pid] or not _waiting_for_child(process.pid):
        return False
    return _resolves_to_branch(process, argv[1], base_env)


def finished_branch_listings(
    processes: Iterable[stale_lock.ProcessInfo], *, base_env: Callable[[], dict[str, str]]
) -> frozenset[int]:
    if not sys.platform.startswith("linux"):
        return frozenset()
    found = {process.pid for process in processes}
    exempt: set[int] = set()
    for pid in found:
        try:
            process = psutil.Process(pid)
            if not _finished_listing(process):
                continue
            exempt.add(pid)
            parent = process.ppid()
            if parent in found and _alias_wrapper(psutil.Process(parent), pid, base_env):
                exempt.add(parent)
        except psutil.Error, OSError, ValueError, IndexError, subprocess.SubprocessError:
            continue
    return frozenset(exempt)
