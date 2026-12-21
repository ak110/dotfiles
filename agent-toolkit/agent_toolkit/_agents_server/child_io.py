"""このプロセスが起動した子の数と、終了した子の読み書きの回数を数える。

Linuxは、親が子を回収した時に子の生涯の累積（子が回収した子孫を含む）を親の`/proc/self/io`へ加える。
回収の後では区別できないため、生存中の子の累積を控え、終わった時に最後の値をコマンド名と起動した関数ごとに渡す。
最後の標本から終了までの分と、標本の間に起動して終わった子の分は含まない。  pyfltr: allow-comment
"""

from __future__ import annotations

import collections
import dataclasses
import os
import pathlib
import subprocess
import sys
from collections.abc import Generator
from types import FrameType

_SPAWN_EVENTS = frozenset({"subprocess.Popen", "os.fork", "os.forkpty", "os.posix_spawn", "os.spawn", "os.system"})
_EVENTS_WITH_ARGV = frozenset({"subprocess.Popen", "os.posix_spawn"})
# `Popen`はPythonのビルドと引数によって内部で`os.posix_spawn`を呼び、1つの子で監査イベントが2回出る。  pyfltr: allow-comment
_POPEN_POSIX_SPAWN = getattr(getattr(subprocess.Popen, "_posix_spawn", None), "__code__", None)
PACKAGE = "agent_toolkit"
_LAUNCH_HELPERS = frozenset({PACKAGE + "._common.process_tree"})
"""起動を代行するだけの部品。内訳には、これを呼んだ処理を示す。  pyfltr: allow-comment"""
_spawns = [0]
# 起動の監査イベントはpidを持たないため、引数で子と対応付けるまで、起動した関数とともに控える。  pyfltr: allow-comment
_launches: collections.deque[tuple[list[bytes], str]] = collections.deque(maxlen=64)
_started_sites: collections.deque[str] = collections.deque(maxlen=4096)
_installed = [False]


def frame_site(frame: FrameType | None, *, skip: frozenset[str] = frozenset()) -> str:
    """最も内側の`agent_toolkit`の関数を`<モジュール>:<修飾名>`で返す。無ければ最も内側の関数を返す。  pyfltr: allow-comment"""
    innermost = frame
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if (module == PACKAGE or module.startswith(PACKAGE + ".")) and module not in skip:
            return f"{module.removeprefix(PACKAGE + '.')}:{frame.f_code.co_qualname}"
        frame = frame.f_back
    if innermost is None:
        return "unknown"
    return f"{innermost.f_globals.get('__name__', '?')}:{innermost.f_code.co_qualname}"


def _argv(value: object) -> list[bytes]:
    if not isinstance(value, list | tuple):
        return []
    return [os.fsencode(item) for item in value if isinstance(item, str | bytes | os.PathLike)]


def _count_spawn(event: str, arguments: tuple[object, ...]) -> None:
    if event in _SPAWN_EVENTS:
        caller = sys._getframe(1)  # pylint: disable=protected-access
        if event == "os.posix_spawn" and caller.f_code is _POPEN_POSIX_SPAWN:
            return
        site = frame_site(caller, skip=_LAUNCH_HELPERS)
        _launches.append((_argv(arguments[1]) if event in _EVENTS_WITH_ARGV else [], site))
        _started_sites.append(site)
        _spawns[0] += 1


def take_started_sites() -> list[str]:
    return [_started_sites.popleft() for _ in range(len(_started_sites))]


def _launch_site(cmdline: bytes) -> str:
    # shebangの起動ではカーネルがインタープリターを先頭へ足すため、末尾の一致で対応付ける。  pyfltr: allow-comment
    argv = cmdline.rstrip(b"\0").split(b"\0")
    for launch in list(_launches):
        rest = launch[0][1:]
        if launch[0] and (argv == launch[0] or (rest and argv[-len(rest) :] == rest)):
            _launches.remove(launch)
            return launch[1]
    return ""


def children_started() -> int:
    """このプロセスが起動した子の累積数。初回の呼び出しで数え始め、以後の起動を数える。

    短命の子は監視の巡回の間に起動・回収されて生存中の子にも回収した子のCPU（tick単位）にも現れないため、
    起動の監査イベントで数える。  pyfltr: allow-comment
    """
    if not _installed[0]:
        sys.addaudithook(_count_spawn)
        _installed[0] = True
    return _spawns[0]


@dataclasses.dataclass
class _Child:
    name: str
    read: int
    write: int
    site: str = ""
    settled: bool = False

    def label(self) -> str:
        return f"{self.name}<{self.site or 'unknown'}>"


def _read_once(path: pathlib.Path) -> bytes:
    # procfsの小さい記録は1回で全て返る。終端を確かめる2回目の読みを毎秒足さない。  pyfltr: allow-comment
    descriptor = os.open(path, os.O_RDONLY)
    try:
        return os.read(descriptor, 4096)
    finally:
        os.close(descriptor)


def _counts(raw: bytes) -> tuple[int, int]:
    values = dict(line.split(b": ", 1) for line in raw.splitlines() if b": " in line)
    return int(values[b"syscr"]), int(values[b"syscw"])


class ChildSampler:
    """子の列挙は起動があった時だけ行い、普段は子ごとに`io`を1回読むだけにする。  pyfltr: allow-comment"""

    def __init__(self, proc: pathlib.Path = pathlib.Path("/proc")) -> None:
        self._proc = proc
        self._children: dict[str, _Child] = {}
        self._started = -1

    def _discover(self) -> None:
        for path in (self._proc / "self/task").glob("*/children"):
            try:
                pids = path.read_bytes().split()
            except OSError:
                continue
            for pid in pids:
                self._children.setdefault(pid.decode(), _Child("", 0, 0))

    def poll(self) -> Generator[tuple[str, int, int]]:
        started = children_started()
        if started != self._started:
            self._started = started
            self._discover()
        for pid, child in list(self._children.items()):
            try:
                child.read, child.write = _counts(_read_once(self._proc / pid / "io"))
                if not child.settled:
                    # 起動の直後はexecの前の名前なので、次の標本でもう一度読んで確定する。  pyfltr: allow-comment
                    child.settled = bool(child.name)
                    child.name = (self._proc / pid / "comm").read_text(encoding="utf-8", errors="replace").strip()
                    child.site = child.site or _launch_site((self._proc / pid / "cmdline").read_bytes())
            except OSError, KeyError:
                del self._children[pid]
                if child.name:
                    yield child.label(), child.read, child.write
