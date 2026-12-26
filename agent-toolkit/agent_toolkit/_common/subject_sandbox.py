"""被験のBashを動かすLinuxの名前空間を、試行の間だけ持つ。

書き込める場所は、作業領域、uvとmiseのキャッシュの写し、試行だけの`/tmp`・`/var/tmp`・`/dev/shm`に限る。
マウント表を確かめてから使わせ、試行の終わりに中のプロセスごと消す。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import ctypes
import dataclasses
import json
import os
import pathlib
import re
import shlex
import signal
import socket
import struct
import subprocess
import sys
from collections.abc import Generator, Mapping, Sequence
from typing import Any

from agent_toolkit._common import storage_locations

_MS_RDONLY, _MS_NOSUID, _MS_NODEV, _MS_NOEXEC = 0x1, 0x2, 0x4, 0x8
_MS_BIND, _MS_REC, _MS_PRIVATE = 0x1000, 0x4000, 0x40000
_MNT_DETACH = 0x2
_SYS_MOUNT_SETATTR = 442
_AT_FDCWD = -100
_AT_RECURSIVE = 0x8000
_MOUNT_ATTR_RDONLY = 0x1
_SIOCSIFFLAGS = 0x8914
_IFF_UP_RUNNING = 0x41
_PRIVATE_TEMPORARY = ("/tmp", "/var/tmp", "/dev/shm")  # noqa: S108 -- 名前空間の中だけの空の領域を重ねる先
_PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[2]
# `-I`は`PYTHONPATH`も読まないため、配布ルートを引数で渡して`sys.path`の先頭へ入れてから起動する。
# pyfltr: allow-comment(外部制約)
_BOOTSTRAP = (
    "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
    "runpy.run_module(sys.argv.pop(1), run_name='__main__', alter_sys=True)"
)


_ALLOW_WRITES = "--allow-writes"


class SandboxError(RuntimeError):
    pass


@dataclasses.dataclass(frozen=True)
class Sandbox:
    pid: int | None = None
    unavailable: str = ""

    def wrap(self, command: str, cwd: str) -> str:
        """作業ディレクトリをパスで開き直す。継承したままでは、外の書き込めるマウントを指し続ける。
        pyfltr: allow-comment(外部制約)
        """
        entry = ["nsenter", "--target", str(self.pid), "--user", "--preserve-credentials", "--mount", "--pid", "--net", "--ipc"]
        script = f"cd -- {shlex.quote(cwd)} || exit\n{command}"
        return shlex.join([*entry, "--", "env", "TMPDIR=/tmp", "bash", "-c", script])

    def allow_writes(self, directory: pathlib.Path) -> None:
        """会話の開始後に決まる場所を、動いている名前空間の中で書けるようにする。
        権限は別のプログラムを起動すると失われるため、`nsenter`は使えない。
        スレッドのある呼び出し元は名前空間に入れず、`os.fork`も安全に使えないため、新しいプロセスに入らせる。
        pyfltr: allow-comment(外部制約)
        """
        if sys.platform != "linux":
            return
        command = module_command("agent_toolkit._common.subject_sandbox", _ALLOW_WRITES, str(self.pid), str(directory))
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if result.returncode:
            raise SandboxError(f"被験の一時領域を書けるようにできない: {directory}: {result.stderr.strip()}")


def _allow_writes(pid: str, directory: str) -> int:
    try:
        with open(f"/proc/{pid}/ns/user", "rb") as user, open(f"/proc/{pid}/ns/mnt", "rb") as mount:
            os.setns(user.fileno(), os.CLONE_NEWUSER)
            os.setns(mount.fileno(), os.CLONE_NEWNS)
        _make_writable(directory)
    except OSError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def _make_writable(directory: str) -> None:
    if not os.statvfs(directory).f_flag & os.ST_RDONLY:
        return
    mounts = _Mounts()
    mounts.mount(directory, directory, flags=_MS_BIND)
    mounts.set_read_only(directory, enabled=False)


def module_command(module: str, *arguments: str) -> list[str]:
    """作業領域の模造モジュールを読まないよう`-I`で起動する。
    共有依存環境のPythonは`agent_toolkit`を持たないため、このモジュールを含む配布ルートを明示して読み込む。
    pyfltr: allow-comment(判断の理由)
    """
    return [sys.executable, "-I", "-c", _BOOTSTRAP, str(_PACKAGE_ROOT), module, *arguments]


def _tool_caches(environment: Mapping[str, str]) -> list[pathlib.Path]:
    cache = storage_locations.user_directory("XDG_CACHE_HOME", ".cache", environment)
    uv = pathlib.Path(environment.get("UV_CACHE_DIR") or cache / "uv")
    mise = pathlib.Path(storage_locations.mise_directories(environment)["MISE_CACHE_DIR"])
    return [uv, cache / "agent-toolkit" / "launch-uv-cache", mise]


@contextlib.contextmanager
def open_sandbox(workspace: pathlib.Path, environment: Mapping[str, str]) -> Generator[Sandbox]:
    """名前空間を作れないホストでは`unavailable`に理由を入れて返す。作れたのに書き込みの制限を確かめられない時は例外にする。
    pyfltr: allow-comment(判断の理由)
    """
    if sys.platform != "linux":
        yield Sandbox(unavailable="Linuxの名前空間が要る")
        return
    arguments = [str(path) for path in (workspace, *_tool_caches(environment))]
    with subprocess.Popen(
        module_command("agent_toolkit._common.subject_sandbox", *arguments),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    ) as holder:
        assert holder.stdout is not None
        line = holder.stdout.readline()
        result: dict[str, Any] = json.loads(line) if line else {"error": "名前空間を持つプロセスが準備の途中で終わった"}
        if "error" in result:
            raise SandboxError(f"被験のBashの書き込みを作業領域に限れたことを確かめられない: {result['error']}")
        if "unavailable" in result:
            print(f"被験のBashは全部断られる（名前空間を作れない: {result['unavailable']}）", file=sys.stderr)
        yield Sandbox(**result)


def _check(result: int, target: str) -> None:
    if result:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), target)


class _Mounts:
    def __init__(self) -> None:
        self._libc = ctypes.CDLL(None, use_errno=True)

    def mount(self, source: str, target: str, kind: str = "", flags: int = 0, data: str = "") -> None:
        arguments = (os.fsencode(source), os.fsencode(target), kind.encode(), ctypes.c_ulong(flags), os.fsencode(data))
        _check(self._libc.mount(*arguments), target)

    def unmount(self, target: str) -> None:
        _check(self._libc.umount2(os.fsencode(target), _MNT_DETACH), target)

    def set_read_only(self, target: str, *, enabled: bool) -> None:
        """`/`では下の全マウントへ、作業領域ではそのマウントだけへ適用する。 pyfltr: allow-comment(外部制約)"""
        attributes = struct.pack("QQQQ", _MOUNT_ATTR_RDONLY * enabled, _MOUNT_ATTR_RDONLY * (not enabled), 0, 0)
        flags = _AT_RECURSIVE if enabled else 0
        size = ctypes.c_size_t(len(attributes))
        _check(self._libc.syscall(_SYS_MOUNT_SETATTR, _AT_FDCWD, os.fsencode(target), flags, attributes, size), target)


def _listening_sockets() -> set[str]:
    """パスで待ち受けるソケットは、読み取り専用のマウントとネットワークの分離のどちらを通しても接続できる。
    pyfltr: allow-comment(外部制約)
    """
    lines = pathlib.Path("/proc/net/unix").read_text(encoding="utf-8", errors="surrogateescape").splitlines()
    return {path for line in lines if len(fields := line.split(None, 7)) == 8 and (path := fields[7]).startswith("/")}


def _writable_mounts() -> set[str]:
    points: set[str] = set()
    for line in pathlib.Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape").splitlines():
        point, options = line.split()[4:6]
        if "rw" in options.split(","):
            points.add(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), point))
    return points


def _isolate_mounts(workspace: str, caches: Sequence[str], sockets: set[str]) -> None:
    mounts = _Mounts()
    mounts.mount("none", "/", flags=_MS_REC | _MS_PRIVATE)
    # `/tmp`の下の作業領域は空の領域に隠れるため、重ねる前に開いておく。 pyfltr: allow-comment(外部制約)
    source = os.open(workspace, os.O_PATH)
    mounts.set_read_only("/", enabled=True)
    for path in sockets:
        with contextlib.suppress(FileNotFoundError, PermissionError):
            mounts.mount(os.devnull, path, flags=_MS_BIND)
    for path in _PRIVATE_TEMPORARY:
        mounts.mount("tmpfs", path, "tmpfs", data="mode=1777")
    mounts.mount("tmpfs", "/run", "tmpfs")
    for index, cache in enumerate(caches):
        upper, work = f"/run/{index}/upper", f"/run/{index}/work"
        os.makedirs(upper)
        os.makedirs(work)
        mounts.mount("overlay", cache, "overlay", data=f"lowerdir={cache},upperdir={upper},workdir={work}")
    mounts.unmount("/run")
    mounts.mount("tmpfs", "/run", "tmpfs", _MS_RDONLY)
    mounts.mount("proc", "/proc", "proc", _MS_NOSUID | _MS_NODEV | _MS_NOEXEC)
    os.makedirs(workspace, exist_ok=True)
    mounts.mount(f"/proc/self/fd/{source}", workspace, flags=_MS_BIND)
    mounts.set_read_only(workspace, enabled=False)
    os.close(source)


def _enable_loopback() -> None:
    import fcntl  # noqa: PLC0415 -- Windowsでは読めない

    with socket.socket() as connection:
        fcntl.ioctl(connection, _SIOCSIFFLAGS, struct.pack("16sH22x", b"lo", _IFF_UP_RUNNING))


def _report(**result: object) -> None:
    print(json.dumps(result, ensure_ascii=False), flush=True)


def _hold(workspace: str, caches: Sequence[str], sockets: set[str]) -> None:
    pid = int(os.readlink("/proc/self"))
    try:
        _isolate_mounts(workspace, caches, sockets)
        _enable_loopback()
    except OSError as error:
        _report(unavailable=str(error))
        return
    if extra := _writable_mounts() - {workspace, *caches, *_PRIVATE_TEMPORARY, "/proc"}:
        _report(error=f"書き込めるマウントが残る: {', '.join(sorted(extra))}")
        return
    # 親を失った中のプロセスはここへ付け替わるので、終了を自動で回収させる。 pyfltr: allow-comment(外部制約)
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    _report(pid=pid)
    sys.stdin.read()


def main(arguments: Sequence[str]) -> int:
    if sys.platform != "linux":
        return 2
    if arguments[0] == _ALLOW_WRITES:
        return _allow_writes(*arguments[1:])
    workspace, *caches = [os.path.realpath(path) for path in arguments]
    uid, gid = os.getuid(), os.getgid()
    try:
        for cache in caches:
            os.makedirs(cache, exist_ok=True)
        sockets = _listening_sockets()
        os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNS | os.CLONE_NEWPID | os.CLONE_NEWNET | os.CLONE_NEWIPC)
        for name, text in (("setgroups", "deny"), ("uid_map", f"{uid} {uid} 1"), ("gid_map", f"{gid} {gid} 1")):
            pathlib.Path("/proc/self", name).write_text(text, encoding="ascii")
        child = os.fork()
    except OSError as error:
        _report(unavailable=str(error))
        return 0
    if child == 0:
        _hold(workspace, caches, sockets)
        return 0
    return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
