"""PIDの列挙・後からのハンドル取得では、列挙から保持までに終了した親の子を所有へ戻せない。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from ctypes import wintypes
from os import PathLike
from typing import IO, Any

lazy import psutil

lazy from agent_toolkit._common import process_identity

CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
# 端末から切り離して背景で動かす子の生成フラグ。
# DETACHED_PROCESSはコンソール自体を持たせないため、その子が起動するコンソールアプリ（venvのpython.exeが中継する本体を
# 含む）へWindowsが新しい可視コンソールを割り当てる。 pyfltr: allow-comment(外部制約)
_HIDDEN_DETACHED_CREATIONFLAGS = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW


def start_owned_process(
    args: Sequence[str],
    *,
    job: WindowsJob | None,
    cwd: str | PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    stdin: int | IO[bytes] | None = None,
    stdout: int | IO[bytes] | None = None,
    stderr: int | IO[bytes] | None = None,
    pass_fds: Sequence[int] = (),
) -> subprocess.Popen[bytes]:
    process = subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        pass_fds=pass_fds,
        start_new_session=job is None,
        creationflags=CREATE_SUSPENDED if job is not None else 0,
    )
    if job is None:
        return process
    try:
        owned: Any = process
        job.assign_suspended(int(owned._handle), process.pid)
    except BaseException:
        try:
            try:
                job.terminate()
            except BaseException:
                job.close()
                raise
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
        raise
    return process


_containing_job: WindowsJob | None = None


def contain_children() -> None:
    """停止状態で始めた子は、Jobへ入れる前に起動元が強制終了されると、動かないまま残る。
    自分がJobに入っていれば、子は作られた時からそのJobに入る（2026-12-27からsthenoで6件残った）。
    pyfltr: allow-comment(外部制約)
    """
    global _containing_job
    if _containing_job is None:
        job = WindowsJob()
        job.assign_current()
        _containing_job = job


_INHERITED_JOB = (
    "起動元のWindows Jobが離脱を許可していないため、そのJobに所属したまま起動した。"
    "起動元（端末・IDE・サービス）が終わると、このプロセスも止まることがある。"
)


def _leave_job[T](start: Callable[[int], T], *, windows: bool) -> tuple[T, bool]:
    if not windows:
        return start(0), True
    try:
        return start(_HIDDEN_DETACHED_CREATIONFLAGS | CREATE_BREAKAWAY_FROM_JOB), True
    except PermissionError:
        return start(_HIDDEN_DETACHED_CREATIONFLAGS), False


def start_detached_process(
    args: Sequence[str],
    *,
    windows: bool,
    cwd: str | PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[subprocess.Popen[bytes], bool]:
    return _leave_job(
        lambda flags: subprocess.Popen(
            args,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=not windows,
            creationflags=flags,
        ),
        windows=windows,
    )


_INTERMEDIARY = """
import subprocess, sys
flags = int(sys.argv[1])
try:
    process = subprocess.Popen(
        sys.argv[2:], stdin=subprocess.DEVNULL, stdout=0, stderr=2, start_new_session=not flags, creationflags=flags
    )
except OSError as error:
    sys.exit(print(-(error.errno or 5)))
print(process.pid)
"""


class IndependentProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self._process: psutil.Process | None = None
        with contextlib.suppress(psutil.NoSuchProcess):
            self._process = psutil.Process(pid)

    def poll(self) -> int | None:
        if self._process is not None:
            with contextlib.suppress(psutil.NoSuchProcess):
                if self._process.is_running() and not process_identity.terminated(self._process):
                    return None
        return -1


def start_independent_process(
    args: Sequence[str],
    *,
    windows: bool,
    stdout: int | IO[bytes],
    stderr: int | IO[bytes],
    cwd: str | PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> IndependentProcess:
    """OSのセッション・プロセスグループ・スコープ・Jobを分けても親子の関係は残り、`process_tree.stop_tree`が届く。
    そこで、すぐ終わる仲介に始めさせ、親子の関係もなくす。 pyfltr: allow-comment(判断の理由)
    """
    process, left = _leave_job(
        lambda flags: _start_through_intermediary(args, flags, stdout=stdout, stderr=stderr, cwd=cwd, env=env),
        windows=windows,
    )
    if not left and stderr is not None and not isinstance(stderr, int):
        stderr.write(f"{_INHERITED_JOB} pid={process.pid} launcher={os.getpid()}\n".encode())
    return process


def _start_through_intermediary(
    args: Sequence[str],
    flags: int,
    *,
    stdout: int | IO[bytes],
    stderr: int | IO[bytes],
    cwd: str | PathLike[str] | None,
    env: Mapping[str, str] | None,
) -> IndependentProcess:
    with subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", _INTERMEDIARY, str(flags), *args],
        cwd=cwd,
        env=env,
        stdin=stdout,
        stdout=subprocess.PIPE,
        stderr=stderr,
        start_new_session=not flags,
        creationflags=flags,
    ) as intermediary:
        assert intermediary.stdout is not None
        report = intermediary.stdout.read().strip()
    if not report:
        raise OSError(f"プロセスを始める仲介が、終了コード{intermediary.returncode}で終わった: {args[0]}")
    if (pid := int(report)) < 0:
        raise OSError(-pid, os.strerror(-pid), args[0])
    return IndependentProcess(pid)


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64),
        ("job_time", ctypes.c_int64),
        ("flags", ctypes.c_uint32),
        ("minimum_working_set", ctypes.c_size_t),
        ("maximum_working_set", ctypes.c_size_t),
        ("active_process_limit", ctypes.c_uint32),
        ("affinity", ctypes.c_size_t),
        ("priority", ctypes.c_uint32),
        ("scheduling", ctypes.c_uint32),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits),
        ("io", ctypes.c_uint64 * 6),
        ("process_memory", ctypes.c_size_t),
        ("job_memory", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t),
        ("peak_job_memory", ctypes.c_size_t),
    ]


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("times", ctypes.c_int64 * 4),
        ("faults", ctypes.c_uint32),
        ("total", ctypes.c_uint32),
        ("active", ctypes.c_uint32),
        ("terminated", ctypes.c_uint32),
    ]


class _ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_uint32),
        ("usage", ctypes.c_uint32),
        ("thread_id", ctypes.c_uint32),
        ("owner_pid", ctypes.c_uint32),
        ("base_priority", ctypes.c_int32),
        ("delta_priority", ctypes.c_int32),
        ("flags", ctypes.c_uint32),
    ]


class WindowsJob:
    def __init__(self, *, kill_on_close: bool = True, allow_breakaway: bool = True) -> None:
        self._ctypes: Any = ctypes
        self._kernel = self._ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
            "SetInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32], wintypes.BOOL),
            "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
            "GetCurrentProcess": ([], wintypes.HANDLE),
            "GetProcessId": ([wintypes.HANDLE], ctypes.c_uint32),
            "CreateToolhelp32Snapshot": ([ctypes.c_uint32, ctypes.c_uint32], wintypes.HANDLE),
            "Thread32First": ([wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)], wintypes.BOOL),
            "Thread32Next": ([wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)], wintypes.BOOL),
            "OpenThread": ([ctypes.c_uint32, wintypes.BOOL, ctypes.c_uint32], wintypes.HANDLE),
            "GetProcessIdOfThread": ([wintypes.HANDLE], ctypes.c_uint32),
            "ResumeThread": ([wintypes.HANDLE], ctypes.c_uint32),
            "TerminateJobObject": ([wintypes.HANDLE, ctypes.c_uint32], wintypes.BOOL),
            "QueryInformationJobObject": (
                [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p],
                wintypes.BOOL,
            ),
            "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self._kernel, name)
            function.argtypes, function.restype = arguments, result
        self._handle = self._kernel.CreateJobObjectW(None, None)
        if not self._handle:
            raise self._error()
        try:
            limits = _ExtendedLimits()

            limits.basic.flags = (0x00002000 if kill_on_close else 0) | (0x00000800 if allow_breakaway else 0)
            if not self._kernel.SetInformationJobObject(self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                raise self._error()
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> WindowsJob:
        return self

    def __exit__(self, *_exception: object) -> None:
        self.close()

    def assign_current(self) -> None:
        if not self._kernel.AssignProcessToJobObject(self._handle, self._kernel.GetCurrentProcess()):
            raise self._error()

    def assign_suspended(self, process_handle: int, pid: int) -> None:
        if self._kernel.GetProcessId(process_handle) != pid:
            raise OSError("開始したプロセスのハンドルとPIDが一致しません")
        if not self._kernel.AssignProcessToJobObject(self._handle, process_handle):
            raise self._error()

        snapshot = self._kernel.CreateToolhelp32Snapshot(0x00000004, 0)
        if snapshot == ctypes.c_void_p(-1).value:
            raise self._error()
        try:
            entry = _ThreadEntry(ctypes.sizeof(_ThreadEntry))
            found = self._kernel.Thread32First(snapshot, ctypes.byref(entry))
            resumed = False
            while found:
                if entry.owner_pid == pid:
                    thread = self._kernel.OpenThread(0x0802, False, entry.thread_id)
                    if not thread:
                        raise self._error()
                    try:
                        if self._kernel.GetProcessIdOfThread(thread) != pid:
                            raise OSError("開始したプロセスとスレッドの所属PIDが一致しません")
                        if self._kernel.ResumeThread(thread) == 0xFFFFFFFF:
                            raise self._error()
                        resumed = True
                    finally:
                        if not self._kernel.CloseHandle(thread):
                            raise self._error()
                entry = _ThreadEntry(ctypes.sizeof(_ThreadEntry))
                found = self._kernel.Thread32Next(snapshot, ctypes.byref(entry))
            if self._ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES pyfltr: allow-comment(外部制約)
                raise self._error()
            if not resumed:
                raise OSError("開始したプロセスの停止中スレッドが見つかりません")
        finally:
            if not self._kernel.CloseHandle(snapshot):
                raise self._error()

    def terminate(self, *, timeout: float = 5.0) -> None:
        if not self._kernel.TerminateJobObject(self._handle, 1):
            raise self._error()
        deadline = time.monotonic() + timeout
        while True:
            info = _Accounting()
            if not self._kernel.QueryInformationJobObject(self._handle, 1, ctypes.byref(info), ctypes.sizeof(info), None):
                raise self._error()
            if info.active == 0:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Windows Jobに{info.active}件のプロセスが残っています")
            time.sleep(0.01)

    def close(self) -> None:
        if self._handle:
            if not self._kernel.CloseHandle(self._handle):
                raise self._error()
            self._handle = None

    def _error(self) -> OSError:
        return self._ctypes.WinError(self._ctypes.get_last_error())
