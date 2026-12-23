import dataclasses
import functools
import math
import os
import pathlib
import sys
import uuid
from collections.abc import Callable, Mapping
from typing import Any, NotRequired, TypedDict

lazy import psutil

_PROC_ROOT = pathlib.Path("/proc")


@functools.cache
def _boot_id(root: pathlib.Path) -> str:
    return (root / "sys/kernel/random/boot_id").read_text(encoding="ascii").strip()


def _linux_stat(pid: int) -> tuple[bytes, int]:
    try:
        stat = (_PROC_ROOT / str(pid) / "stat").read_bytes()
    except (FileNotFoundError, ProcessLookupError) as error:
        raise psutil.NoSuchProcess(pid) from error
    _, separator, tail = stat.rpartition(b")")
    fields = tail.split()
    if not separator or len(fields) < 20:
        raise ValueError("プロセスのstatに状態と起動時刻がありません")
    return fields[0], int(fields[19])


def _linux_start_id(ticks: int) -> str:
    return f"linux:{_boot_id(_PROC_ROOT)}:{ticks}"


def _linux_link(pid: int) -> tuple[int, int, str]:
    """親のPID、起動ticks、プロセス名を返す。  pyfltr: allow-comment"""
    head, _, tail = (_PROC_ROOT / str(pid) / "stat").read_bytes().rpartition(b")")
    fields = tail.split()
    return int(fields[1]), int(fields[19]), os.fsdecode(head.partition(b"(")[2])


def _linux_names(pid: int, name: str) -> set[str]:
    """`psutil`の`name()`・`exe()`・`cmdline()[0]`と同じ値から、小文字の実行ファイル名を集める。  pyfltr: allow-comment"""
    executable = os.readlink(_PROC_ROOT / str(pid) / "exe")
    if executable.endswith(" (deleted)") and not os.path.exists(executable):
        executable = executable.removesuffix(" (deleted)")
    names = {name.lower(), os.path.basename(executable).lower()}
    if command := os.fsdecode((_PROC_ROOT / str(pid) / "cmdline").read_bytes()):
        first, separator, rest = command.partition("\0")
        # 表示名を書き換えたプロセスは、引数を空白でつないだ1つの値を持つ。  pyfltr: allow-comment
        names.add(os.path.basename(first if separator and rest else first.partition(" ")[0]).lower())
    return names


def nearest_linux_ancestor(engine: Callable[[set[str]], str | None]) -> tuple[str, ProcessIdentity] | None:
    """`engine`が名前を認める最も近い祖先を、`/proc`だけで探す。  pyfltr: allow-comment

    hookはツール呼び出しのたびに会話のホストを探すため、`psutil`の読み込みと、祖先1つごとの多数の読み取りを省く。
    祖先の並びの規則（親は子より先に起動し、読む間に親子が変わらない）は`parent`と同じである。
    読めないか見つからない時は`None`を返し、呼び出し元が`psutil`で調べ直す。
    """
    pid = os.getpid()
    seen = {pid}
    try:
        ppid, ticks, _ = _linux_link(pid)
        while ppid > 0 and ppid not in seen:
            ancestor = _linux_link(ppid)
            if ancestor[1] > ticks or _linux_link(pid)[:2] != (ppid, ticks):
                return None
            if (found := engine(_linux_names(ppid, ancestor[2]))) is not None:
                started = float(ancestor[1]) / os.sysconf("SC_CLK_TCK") + _linux_boot_time()
                return found, ProcessIdentity(ppid, started, _linux_start_id(ancestor[1]))
            seen.add(ppid)
            pid, (ppid, ticks, _) = ppid, ancestor
    except OSError, ValueError, IndexError:
        pass
    return None


def _linux_boot_time() -> float:
    for line in (_PROC_ROOT / "stat").read_bytes().splitlines():
        if line.startswith(b"btime"):
            return float(line.split()[1])
    raise ValueError("/proc/statに起動時刻がありません")


def start_id(process: psutil.Process) -> str | None:
    """Linuxではboot IDと起動ticksを返す。他OSではpsutilの世代識別を使う。"""
    if sys.platform.startswith("linux"):
        if not process.is_running():
            raise psutil.NoSuchProcess(process.pid)
        _, ticks = _linux_stat(process.pid)
        identifier = _linux_start_id(ticks)
        if not process.is_running():
            raise psutil.NoSuchProcess(process.pid)
        return identifier
    if sys.platform == "darwin":
        # psutil自身もmacOSのPID世代判定にこの単調時刻を用いる。非公開APIへの依存はここに閉じる。
        if not process.is_running():
            raise psutil.NoSuchProcess(process.pid)
        created = process._proc.create_time(monotonic=True)
        if not process.is_running():
            raise psutil.NoSuchProcess(process.pid)
        return f"darwin:{created!r}"
    return None


def matches(process: psutil.Process, created: float, saved_start_id: str | None = None, *, conservative: bool = False) -> bool:
    """保存した世代と同じプロセスかを返す。旧記録の不確定な不一致は、保持判定に限り生存として扱う。

    Linux/macOSの旧形式には時計補正とPID再利用を区別する情報がない。
    conservativeは資源の保持にだけ使い、シグナル送信の認可には使わない。
    """
    if saved_start_id is not None:
        if not isinstance(saved_start_id, str) or not saved_start_id:
            raise ValueError("プロセスのstart_idが不正")
        return start_id(process) == saved_start_id
    if process.create_time() == created:
        return True
    return conservative and sys.platform != "win32"


def terminated(process: psutil.Process) -> bool:
    """POSIXのゾンビと消滅中のプロセスを終了済みとして返す。 pyfltr: allow-comment

    Windowsのpsutilはこの2つの状態を返さないため、`status()`を呼ばずに偽を返す。
    Windowsの`status()`は1件ごとに全プロセスの一覧を引き（1回約7.6ms）、全プロセスを回す走査の所要を支配する。
    """
    if sys.platform == "win32":
        return False
    return process.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)


def key(process: psutil.Process) -> tuple[int, str | float]:
    return process.pid, start_id(process) or process.create_time()


def start_order(process: psutil.Process) -> float:
    token = start_id(process)
    return float(token.rsplit(":", 1)[1]) if token is not None else process.create_time()


def parent(process: psutil.Process) -> psutil.Process | None:
    try:
        observed = key(process)
        ppid = process.ppid()
        if ppid <= 0 or ppid == process.pid:
            return None
        candidate = psutil.Process(ppid)
        if start_order(candidate) > start_order(process):
            return None

        if key(psutil.Process(process.pid)) != observed or process.ppid() != ppid:
            return None
        return candidate
    except psutil.NoSuchProcess:
        return None


def parents(process: psutil.Process) -> list[psutil.Process]:
    found: list[psutil.Process] = []
    seen = {process.pid}
    while (ancestor := parent(process)) is not None and ancestor.pid not in seen:
        found.append(ancestor)
        seen.add(ancestor.pid)
        process = ancestor
    return found


class ProcessPayload(TypedDict):
    pid: int
    create_time: float
    start_id: NotRequired[str]


@dataclasses.dataclass(frozen=True, eq=False)
class ProcessIdentity:
    """互換用の壁時計時刻と、時計補正に依存しない世代識別を保持する。"""

    pid: int
    create_time: float
    start_id: str | None = None

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ProcessIdentity):
            return NotImplemented
        if self.pid != other.pid:
            return False
        if self.start_id is not None or other.start_id is not None:
            return self.start_id == other.start_id
        return self.create_time == other.create_time

    def __hash__(self) -> int:
        return hash(self.pid)

    def compatible_with(self, other: ProcessIdentity) -> bool:
        if self.start_id is not None and other.start_id is not None:
            return self == other
        return self.pid == other.pid and self.create_time == other.create_time

    @classmethod
    def capture(cls, process: psutil.Process) -> ProcessIdentity:
        token = start_id(process)
        return cls(process.pid, process.create_time(), token)

    @classmethod
    def from_payload(cls, value: dict[str, Any], *, stable: dict[str, Any] | None = None) -> ProcessIdentity:
        identity = cls(**value)
        if stable is not None and not isinstance(stable, dict):
            raise ValueError("追加のプロセス識別がobjectではない")
        if stable is not None and (stable.get("pid"), stable.get("create_time")) == (identity.pid, identity.create_time):
            return cls(**stable)
        return identity

    @classmethod
    def parse(cls, value: object, *, require_start_id: bool = False) -> ProcessIdentity:
        if not isinstance(value, dict) or value.keys() - {"pid", "create_time", "start_id"}:
            raise ValueError("保持者項目が不正")
        pid, created, token = value.get("pid"), value.get("create_time"), value.get("start_id")
        if not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid <= 2**32 - 1:
            raise ValueError("保持者のPIDが不正")
        if not isinstance(created, (int, float)) or isinstance(created, bool):
            raise ValueError("保持者の起動時刻が不正")
        try:
            created = float(created)
        except OverflowError as error:
            raise ValueError("保持者の起動時刻が範囲外") from error
        if not math.isfinite(created) or created <= 0:
            raise ValueError("保持者の起動時刻が不正")
        if token is None:
            if require_start_id:
                raise ValueError("保持者の不変な世代識別が無い")
        elif isinstance(token, str) and token.startswith("linux:"):
            parts = token.split(":")
            if len(parts) != 3 or str(uuid.UUID(parts[1])) != parts[1] or not parts[2].isascii() or not parts[2].isdecimal():
                raise ValueError("保持者のLinux世代識別が不正")
        elif isinstance(token, str) and token.startswith("darwin:"):
            started = float(token.removeprefix("darwin:"))
            if not math.isfinite(started) or started < 0:
                raise ValueError("保持者のmacOS世代識別が不正")
        else:
            raise ValueError("保持者の世代識別が不正")
        return cls(pid, created, token)

    @classmethod
    def of(cls, pid: int | None) -> ProcessIdentity | None:
        if pid is None:
            return None
        try:
            return cls.capture(psutil.Process(pid))
        except psutil.Error:
            return None

    def matches(self, process: psutil.Process, *, conservative: bool = False) -> bool:
        return process.pid == self.pid and matches(process, self.create_time, self.start_id, conservative=conservative)

    def exists(self) -> bool:
        try:
            if sys.platform.startswith("linux") and isinstance(self.start_id, str) and self.start_id.startswith("linux:"):
                # pyfltr: allow-comment 保持判定には同じstatの状態と世代を使う。操作対象の照合に使うmatchesは変えない。
                status, ticks = _linux_stat(self.pid)
                return status not in (b"Z", b"X", b"x") and _linux_start_id(ticks) == self.start_id
            process = psutil.Process(self.pid)
            return self.matches(process, conservative=True) and not terminated(process)
        except psutil.NoSuchProcess, psutil.ZombieProcess:
            return False
        except psutil.Error, OSError, ValueError:
            return True

    def payload(self, *, legacy: bool = False) -> ProcessPayload:
        result: ProcessPayload = {"pid": self.pid, "create_time": self.create_time}
        if not legacy and self.start_id is not None:
            result["start_id"] = self.start_id
        return result


def recorded_processes(payload: Mapping[str, object]) -> tuple[ProcessIdentity, ...]:
    entries = payload.get("processes")
    if not isinstance(entries, list) or not entries:
        return ()
    processes: list[ProcessIdentity] = []
    for entry in entries:
        pid = entry.get("pid") if isinstance(entry, dict) else None
        create_time = entry.get("create_time") if isinstance(entry, dict) else None
        if (
            not isinstance(pid, int)
            or isinstance(pid, bool)
            or not isinstance(create_time, (int, float))
            or isinstance(create_time, bool)
        ):
            return ()
        processes.append(ProcessIdentity(pid, float(create_time), entry.get("start_id")))
    return tuple(processes)
