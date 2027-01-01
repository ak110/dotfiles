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
    if sys.platform != "win32":
        raise OSError("ハンドルからの作成時刻はWindowsだけで読める")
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
    """Windowsは終了後もPPIDを保持し、最後のハンドルを閉じるとPIDを再利用する。 pyfltr: allow-comment(外部制約)"""
    if sys.platform != "win32":
        yield False
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.wintypes.HANDLE
    kernel.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
    kernel.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    kernel.GetProcessTimes.restype = ctypes.wintypes.BOOL
    kernel.GetProcessTimes.argtypes = [ctypes.wintypes.HANDLE, *([ctypes.POINTER(ctypes.wintypes.FILETIME)] * 4)]
    # PROCESS_QUERY_LIMITED_INFORMATION pyfltr: allow-comment(外部制約)
    handle = kernel.OpenProcess(0x1000, False, process.pid)
    if not handle:
        error = ctypes.get_last_error()
        # 87は、調べた後に終わったプロセスで返る。続けてよいかは、保持できなかったことを受け取る呼び出し元が決める。
        # pyfltr: allow-comment(外部制約)
        _LOG.log(
            logging.INFO if error == 87 else logging.WARNING,
            "Windows親世代保持診断: reason=open-process error=%s observed=%s current=%s",
            error,
            key(process),
            identity(process.pid),
        )
        if error == 87:
            yield False
            return
        raise ctypes.WinError(error)
    try:
        try:
            handle_created_at = windows_creation_time(handle)
        except OSError as error:
            _LOG.warning("Windows親世代保持診断: reason=process-times error=%s observed=%s", error, key(process))
            raise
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


def remaining_after_end(process: psutil.Process, listed: dict[int, int]) -> list[int] | None:
    """Windowsでは親が終わっても子の親PIDは残る。終了を確かめた後に一覧を取り直せば、終了の直前に作られた子も載る。
    順を逆にすると、一覧を取ってから終わるまでに作られた子を見落とす。
    先の一覧（`listed`）に載った子が終わっていても、残る孫はその子のPIDを親に持つため、同じ一覧で見つかる。
    pyfltr: allow-comment(外部制約)
    """
    if process.is_running():
        return None
    created = process_identity.start_order(process)
    owners = {process.pid}
    while found := {
        pid for pid, ppid in listed.items() if ppid in owners and pid not in owners and not _started_before(pid, created)
    }:
        owners |= found
    current = _parent_pids(owners)
    return sorted(pid for pid, ppid in current.items() if ppid in owners and not _started_before(pid, created))


def _started_before(pid: int, created: float) -> bool:
    try:
        return process_identity.start_order(psutil.Process(pid)) < created
    except psutil.Error, OSError:
        return False


def scan_descendants(
    parents: list[psutil.Process],
    *,
    retain: Callable[[psutil.Process], bool],
    unretained: Callable[[psutil.Process, bool], None],
) -> list[psutil.Process]:
    """Windowsの`Process.ppid()`は呼び出しごとに全プロセスのスナップショットを取るため、全PIDへ`ppid()`を呼ぶと1回の走査がプロセ
    ス数の2乗になる（592プロセスで約8秒）。 pyfltr: allow-comment(外部制約)
    """
    if not parents:
        return []
    parent_pids = _parent_pids({parent.pid for parent in parents})
    listed = dict(parent_pids)

    def retain_parent(process: psutil.Process, stage: str) -> bool:
        retained = retain(process)
        if not retained and sys.platform == "win32":
            remaining = remaining_after_end(process, listed)
            childless = remaining == []
            unretained(process, childless)
            _LOG.log(
                logging.INFO if childless else logging.WARNING,
                "Windows親世代保持診断: stage=%s observed=%s current=%s snapshot_present=%s snapshot_children=%s "
                "remaining_after_end=%s",
                stage,
                key(process),
                identity(process.pid),
                process.pid in parent_pids,
                [
                    {"pid": pid, "snapshot_ppid": ppid, "current": identity(pid)}
                    for pid, ppid in parent_pids.items()
                    if ppid == process.pid
                ],
                remaining,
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
        listed |= parent_pids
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
    """psutilの`children`はLinuxでも全プロセスの`/proc/<pid>/stat`を読んで親PID一覧を作るため、1秒周期の監視や停止の猶予
    ループで呼ぶと、ホストの総プロセス数に比例した読取を繰り返す。 pyfltr: allow-comment(判断の理由)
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
    """Windowsの`Process.parent`は呼ぶたびに全プロセスの親PIDを列挙し、`parents`はそれを最上位の祖先まで繰り返す。
    GitフックからGitを探す1回で約2秒かかったため、親PIDの一覧は1回だけ取り、必要な段だけを辿る。
    pyfltr: allow-comment(判断の理由)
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
    """psutilの公開APIには、全プロセスの親PIDを1回で得る手段がない（`Process.children`も内部で`_ppid_map`を使う）。
    pyfltr: allow-comment(外部制約)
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
            # pyfltr: allow-comment(外部制約)
            pass
    result: dict[int, int] = {}
    for pid in psutil.pids():
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            result[pid] = psutil.Process(pid).ppid()
    return result


def _children_readable() -> bool:
    return sys.platform == "linux" and _kernel_lists_children()


@functools.cache
def _kernel_lists_children() -> bool:
    # カーネルの`CONFIG_PROC_CHILDREN`がないと、このファイルは存在しない。 pyfltr: allow-comment(外部制約)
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
