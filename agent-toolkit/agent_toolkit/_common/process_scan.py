"""プロセスの親子関係を辿り、子孫・祖先と識別を観測する（停止は`process_tree`が行う）。  pyfltr: allow-comment"""

import contextlib
import ctypes
import ctypes.wintypes
import functools
import logging
import os
import sys
from collections.abc import Callable, Generator

lazy import psutil

lazy from agent_toolkit._common import process_identity

_LOG = logging.getLogger(__name__)


def key(process: psutil.Process) -> tuple[int, str | float] | None:
    try:
        return process_identity.key(process)
    except psutil.Error, OSError:
        return None


def windows_creation_time(handle: int) -> float:
    """プロセスのhandleから作成時刻を返す。終了したプロセスもhandleを保持していれば読める。  pyfltr: allow-comment

    psutilの`create_time`と丸めをそろえ、1601→1970の差を整数で引いてから秒へ変換する。
    """
    if sys.platform != "win32":
        raise OSError("handleからの作成時刻はWindowsだけで読める")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetProcessTimes.restype = ctypes.wintypes.BOOL
    kernel.GetProcessTimes.argtypes = [ctypes.wintypes.HANDLE, *([ctypes.POINTER(ctypes.wintypes.FILETIME)] * 4)]
    created, exited, kernel_time, user_time = (ctypes.wintypes.FILETIME() for _ in range(4))
    if not kernel.GetProcessTimes(
        handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel_time), ctypes.byref(user_time)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
    return float(ticks - 116444736000000000) / 10000000


@contextlib.contextmanager
def retain_windows_process(process: psutil.Process) -> Generator[bool]:
    """同じ世代と確認した親のkernel handleを、子孫列挙が終わるまで保持する。

    Windowsは終了後もPPIDを保持し、最後のhandleを閉じるとPIDを再利用する。
    handle取得後の同一性検証と保持を組み合わせ、終了した別世代の子を所有へ加えない。
    """
    if sys.platform != "win32":
        yield False
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.wintypes.HANDLE
    kernel.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
    kernel.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    kernel.GetProcessTimes.restype = ctypes.wintypes.BOOL
    kernel.GetProcessTimes.argtypes = [ctypes.wintypes.HANDLE, *([ctypes.POINTER(ctypes.wintypes.FILETIME)] * 4)]
    handle = kernel.OpenProcess(0x1000, False, process.pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        error = ctypes.get_last_error()
        _LOG.warning(
            "Windows親世代保持診断: reason=open-process error=%s observed=%s current=%s",
            error,
            key(process),
            identity(process.pid),
        )
        if error == 87:  # ERROR_INVALID_PARAMETER: 既に消滅している。
            yield False
            return
        raise ctypes.WinError(error)
    try:
        try:
            handle_created_at = windows_creation_time(handle)
        except OSError as error:
            _LOG.warning("Windows親世代保持診断: reason=process-times error=%s observed=%s", error, key(process))
            raise
        # is_running()は終了済みの同世代もFalseにする。handle自身の作成時刻を観測済みの値と比べる。
        observed_created_at = process.create_time()
        same_generation = process_identity.matches(process, handle_created_at)
        if not same_generation:
            _LOG.warning(
                "Windows親世代保持診断: reason=creation-time observed=%s handle_created_at=%r current=%s",
                (process.pid, observed_created_at),
                handle_created_at,
                identity(process.pid),
            )
        yield same_generation
    finally:
        kernel.CloseHandle(handle)


def scan_descendants(parents: list[psutil.Process], *, retain: Callable[[psutil.Process], bool]) -> list[psutil.Process]:
    """`parents`の子孫を、全プロセスの親PID一覧から辿って返す。

    終了済みの親は、同じ世代のhandleを保持している場合だけ辿る。
    Windowsでは親の終了後も子の親PIDが残るため、保持した親から親を失った子孫も見つけられる。
    子の起動時刻が親より前の場合と、親PIDを別のプロセスが再利用している場合のその新しいプロセスの子は含めない。

    親PID一覧は1回の照会で得て、`Process`は子の候補だけに作る。
    Windowsの`Process.ppid()`は呼び出しごとに全プロセスのsnapshotを取るため、
    全PIDへ`ppid()`を呼ぶと1回の走査がプロセス数の2乗になる（592プロセスで約8秒）。
    Linuxの照会は辿る親とその子だけを読み、ホストの総プロセス数に比例しない（`_parent_pids`）。
    """
    if not parents:
        return []
    parent_pids = _parent_pids({parent.pid for parent in parents})

    def retain_parent(process: psutil.Process, stage: str) -> bool:
        retained = retain(process)
        if not retained and sys.platform == "win32":
            # 保持失敗時の親子関係を同じsnapshotから記録し、消滅と世代不一致を判別する。
            _LOG.warning(
                "Windows親世代保持診断: stage=%s observed=%s current=%s snapshot_present=%s snapshot_children=%s",
                stage,
                key(process),
                identity(process.pid),
                process.pid in parent_pids,
                [
                    {"pid": pid, "snapshot_ppid": ppid, "current": identity(pid)}
                    for pid, ppid in parent_pids.items()
                    if ppid == process.pid
                ],
            )
        return retained

    created: dict[int, float] = {}
    for parent in parents:
        with contextlib.suppress(psutil.Error, OSError):
            if retain_parent(parent, "known"):
                created[parent.pid] = process_identity.start_order(parent)
    found: list[psutil.Process] = []
    holders: dict[int, psutil.Process | None] = {}
    pending = set(created)
    while pending:
        candidates: list[tuple[psutil.Process, int]] = []
        for pid, ppid in parent_pids.items():
            if ppid in pending and pid not in created:
                with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                    candidates.append((psutil.Process(pid), ppid))
        if not candidates:
            break

        parent_pids = _parent_pids(pending | {process.pid for process, _ppid in candidates})
        next_pending: set[int] = set()
        for process, ppid in candidates:
            if parent_pids.get(process.pid) != ppid:
                continue
            try:
                child_created = process_identity.start_order(process)
                if child_created < created[ppid]:
                    continue
                if ppid not in holders:
                    holders[ppid] = psutil.Process(ppid) if ppid in parent_pids else None
                holder = holders[ppid]

                if holder is not None and created[ppid] != process_identity.start_order(holder) <= child_created:
                    continue
            except psutil.Error, OSError:
                continue
            created[process.pid] = child_created
            found.append(process)

            if retain_parent(process, "discovered"):
                next_pending.add(process.pid)
        pending = next_pending
    return found


def descendants_of(root: psutil.Process) -> list[psutil.Process]:
    """`root.children(recursive=True)`と同じ子孫を返す。Linuxでは子孫の/procだけを読む。

    psutilの`children`はLinuxでも全プロセスの`/proc/<pid>/stat`を読んで親PID一覧を作るため、
    1秒周期の監視や停止の猶予ループで呼ぶと、ホストの総プロセス数に比例した読取を繰り返す。
    """
    if not _children_readable():
        return root.children(recursive=True)
    found: list[psutil.Process] = []
    created = root.create_time()
    stack, seen = [root.pid], set[int]()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        try:
            child_pids = _proc_children(pid)
        except PermissionError:
            return root.children(recursive=True)
        for child_pid in child_pids:
            try:
                child = psutil.Process(child_pid)

                if created <= child.create_time():
                    found.append(child)
                    stack.append(child_pid)
            except psutil.NoSuchProcess:
                continue
    return found


def ancestors_of(process: psutil.Process) -> Generator[psutil.Process]:
    """`process.parents()`と同じ祖先を親から順に返し、呼び出し側が止めた所より上は調べない。

    Windowsの`Process.parent`は呼ぶたびに全プロセスの親PIDを列挙し、`parents`はそれを最上位の祖先まで繰り返す。
    上位の祖先は権限が異なることが多く、開始時刻の取得も遅い経路へ落ちる。
    Git hookからGitを探す1回で約2秒かかったため、親PIDの一覧は1回だけ取り、必要な段だけを辿る。
    PIDの再利用で別のプロセスを親と誤らないよう、`parent`と同じく親の開始時刻が子より後なら打ち切る。
    pyfltr: allow-comment
    """
    parent_pids: dict[int, int] = {}
    seen = {process.pid}
    current = process
    while True:
        if current.pid not in parent_pids:
            parent_pids.update(_parent_pids({current.pid}))
        ppid = parent_pids.get(current.pid)
        if ppid is None or ppid in seen:
            return
        try:
            parent = psutil.Process(ppid)
            if parent.create_time() > current.create_time():
                return
        except psutil.NoSuchProcess:
            return
        yield parent
        seen.add(ppid)
        current = parent


def _parent_pids(pids: set[int]) -> dict[int, int]:
    """`pids`と、その直接の子のPIDから親PIDへの対応を返す。他のプロセスを含む場合がある。

    Linuxは`/proc/<pid>/task/*/children`から`pids`の子だけを読み、ホストの総プロセス数に比例しない。
    読めないカーネル（`CONFIG_PROC_CHILDREN`なし）と読取権限のない場合は、全プロセスの一覧へ戻る。
    psutilの公開APIには、全プロセスの親PIDを1回で得る手段がない（`Process.children`も内部で`_ppid_map`を使う）。
    全件の一覧は、Linuxは`/proc/<pid>/stat`を1回ずつ、Windowsは1回のsnapshotで得る。非公開APIへの依存はここに閉じる。
    """
    if _children_readable():
        try:
            narrow: dict[int, int] = {}
            for pid in pids:
                if (ppid := _proc_ppid(pid)) is not None:
                    narrow[pid] = ppid
                narrow.update(dict.fromkeys(_proc_children(pid), pid))
            return narrow
        except PermissionError:
            pass
    ppid_map: Callable[[], dict[int, int]] | None = vars(psutil).get("_ppid_map")
    if ppid_map is not None:
        try:
            return ppid_map()
        except psutil.AccessDenied:
            # 他ユーザーの/proc/<pid>を読めない環境（hidepid=1）では一括取得が失敗するため、読めるプロセスだけで作る。
            pass
    # psutilのバージョンが変わって非公開関数がない場合も、公開APIだけで作る。
    result: dict[int, int] = {}
    for pid in psutil.pids():
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            result[pid] = psutil.Process(pid).ppid()
    return result


def _children_readable() -> bool:
    """Linuxで`/proc/<pid>/task/<tid>/children`を読めるかを返す。"""
    return sys.platform == "linux" and _kernel_lists_children()


@functools.cache
def _kernel_lists_children() -> bool:
    # カーネルの`CONFIG_PROC_CHILDREN`がないと、このファイルは存在しない。
    return os.path.exists(f"/proc/{os.getpid()}/task/{os.getpid()}/children")


def _proc_children(pid: int) -> list[int]:
    try:
        tasks = os.listdir(f"/proc/{pid}/task")
    except FileNotFoundError, ProcessLookupError:
        return []
    children: list[int] = []
    for tid in tasks:
        try:
            with open(f"/proc/{pid}/task/{tid}/children", encoding="ascii") as file:
                children.extend(int(value) for value in file.read().split())
        except FileNotFoundError, ProcessLookupError:
            continue
    return children


def _proc_ppid(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat", "rb") as file:
            stat = file.read()
    except FileNotFoundError, ProcessLookupError:
        return None

    return int(stat.rpartition(b")")[2].split()[1])


def identity(pid: int) -> dict[str, int | float | str]:
    result: dict[str, int | float | str] = {"pid": pid}
    try:
        process = psutil.Process(pid)
        result["created_at"] = process.create_time()
        result["ppid"] = process.ppid()
        result["status"] = process.status()
    except (psutil.Error, OSError) as error:
        result["unavailable"] = type(error).__name__
    return result
