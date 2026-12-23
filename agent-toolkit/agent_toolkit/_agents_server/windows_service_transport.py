"""現在のアカウントだけに許可したWindows named pipeと相手世代の検証。"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import os
from ctypes import wintypes as w
from typing import Any

from agent_toolkit._agents_server.session_errors import ProcessIdentityMismatch
from agent_toolkit._common.rejection import Check

# Windows専用属性はLinuxの型情報にないため、OS境界内で動的に解決する。
_windows: Any = ctypes
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x100000


def _api() -> tuple[Any, Any]:
    kernel = _windows.WinDLL("kernel32", use_last_error=True)
    security = _windows.WinDLL("advapi32", use_last_error=True)
    signatures = {
        "OpenProcess": ([w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
        "WaitForSingleObject": ([w.HANDLE, w.DWORD], w.DWORD),
        "GetProcessTimes": ([w.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p], w.BOOL),
        "CloseHandle": ([w.HANDLE], w.BOOL),
        "LocalFree": ([ctypes.c_void_p], ctypes.c_void_p),
        "GetNamedPipeServerProcessId": ([w.HANDLE, ctypes.POINTER(w.ULONG)], w.BOOL),
    }
    for name, (args, result) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes, function.restype = args, result
    for name, args in {
        "OpenProcessToken": [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)],
        "GetTokenInformation": [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD)],
        "ConvertSidToStringSidW": [ctypes.c_void_p, ctypes.POINTER(w.LPWSTR)],
    }.items():
        function = getattr(security, name)
        function.argtypes, function.restype = args, w.BOOL
    return kernel, security


def _check(result: Any) -> Any:
    if not result:
        raise _windows.WinError(_windows.get_last_error())
    return result


@contextlib.contextmanager
def _process(pid: int, *, require_running: bool = False):
    kernel, _ = _api()
    access = _PROCESS_QUERY_LIMITED_INFORMATION
    if require_running:
        access |= _SYNCHRONIZE
    handle = kernel.OpenProcess(access, False, pid)
    if not handle:
        code = _windows.get_last_error()
        error = _windows.WinError(code)
        # 終了済みPIDのOpenProcessはERROR_INVALID_PARAMETERを返す。古い世代を
        # 再利用しない判定へ渡し、アクセス拒否など他のAPI失敗はそのまま保持する。
        if pid > 0 and code == 87:
            raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH), pid) from error
        raise error
    try:
        if require_running:
            status = kernel.WaitForSingleObject(handle, 0)
            _check(status != 0xFFFFFFFF)  # WAIT_FAILED
            if status == 0:  # WAIT_OBJECT_0: プロセスが終了した。
                raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH), pid)
        yield handle
    finally:
        _check(kernel.CloseHandle(handle))


def _identity(handle: int, pid: int) -> str:
    kernel, _ = _api()
    created, exited, system, user = (ctypes.c_uint64(0) for _ in range(4))
    _check(
        kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(system), ctypes.byref(user))
    )
    return f"{pid}:{created.value}"


def process_identity(pid: int) -> str:
    with _process(pid, require_running=True) as handle:
        return _identity(handle, pid)


class _UnicodeString(ctypes.Structure):
    _fields_ = [("Length", w.USHORT), ("MaximumLength", w.USHORT), ("Buffer", ctypes.c_void_p)]


class _SystemProcessInformation(ctypes.Structure):
    _fields_ = [
        ("NextEntryOffset", w.ULONG),
        ("NumberOfThreads", w.ULONG),
        ("WorkingSetPrivateSize", ctypes.c_int64),
        ("HardFaultCount", w.ULONG),
        ("NumberOfThreadsHighWatermark", w.ULONG),
        ("CycleTime", ctypes.c_uint64),
        ("CreateTime", ctypes.c_int64),
        ("UserTime", ctypes.c_int64),
        ("KernelTime", ctypes.c_int64),
        ("ImageName", _UnicodeString),
        ("BasePriority", ctypes.c_long),
        ("UniqueProcessId", ctypes.c_void_p),
    ]


_SYSTEM_PROCESS_INFORMATION = 5
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_STATUS_BUFFER_TOO_SMALL = 0xC0000023


def _find_create_time(snapshot: Any, pid: int) -> int | None:
    offset = 0
    while True:
        entry = _SystemProcessInformation.from_buffer(snapshot, offset)
        if entry.UniqueProcessId == pid:
            return entry.CreateTime
        if not entry.NextEntryOffset:
            return None
        offset += entry.NextEntryOffset


def _listed_create_time(pid: int) -> int | None:
    """開く権限の要らないシステムのプロセス一覧から、指定PIDの作成時刻（FILETIME）を返す。"""
    query = _windows.WinDLL("ntdll").NtQuerySystemInformation
    query.argtypes = [ctypes.c_int, ctypes.c_void_p, w.ULONG, ctypes.POINTER(w.ULONG)]
    query.restype = ctypes.c_long
    size = 1 << 20
    while True:
        snapshot = ctypes.create_string_buffer(size)
        needed = w.ULONG(0)
        status = query(_SYSTEM_PROCESS_INFORMATION, snapshot, size, ctypes.byref(needed))
        if status & 0xFFFFFFFF in (_STATUS_INFO_LENGTH_MISMATCH, _STATUS_BUFFER_TOO_SMALL):
            size = max(needed.value + (1 << 16), size * 2)
            continue
        if status < 0:
            raise OSError(f"プロセス一覧の取得に失敗しました: NTSTATUS=0x{status & 0xFFFFFFFF:08X}")
        return _find_create_time(snapshot, pid)


def listed_process_alive(identity: str) -> bool:
    pid, created = (int(part) for part in identity.split(":", 1))
    return _listed_create_time(pid) == created


def _sid(handle: int) -> str:
    kernel, security = _api()
    token = w.HANDLE(None)
    _check(security.OpenProcessToken(handle, 8, ctypes.byref(token)))
    try:
        size = w.DWORD(0)
        security.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if _windows.get_last_error() != 122:
            raise _windows.WinError(_windows.get_last_error())
        data = ctypes.create_string_buffer(size.value)
        _check(security.GetTokenInformation(token, 1, data, size, ctypes.byref(size)))
        sid = ctypes.cast(data, ctypes.POINTER(ctypes.c_void_p))[0]
        value = w.LPWSTR()
        _check(security.ConvertSidToStringSidW(sid, ctypes.byref(value)))
        try:
            result = value.value
            if result is None:
                raise OSError("token SIDを文字列へ変換できません")
            return result
        finally:
            kernel.LocalFree(ctypes.cast(value, ctypes.c_void_p))
    finally:
        _check(kernel.CloseHandle(token))


def authenticate(peer: Any, expected_process: str) -> None:
    kernel, _ = _api()
    pid = w.ULONG(0)
    _check(kernel.GetNamedPipeServerProcessId(peer.fileno(), ctypes.byref(pid)))
    with _process(pid.value) as remote, _process(os.getpid()) as local:
        if _sid(remote) != _sid(local):
            raise PermissionError(Check.OWNER.explain("管理サービスの接続相手のSIDが一致しません"))
        if _identity(remote, pid.value) != expected_process:
            raise ProcessIdentityMismatch("管理サービスの接続相手の起動世代が一致しません")
