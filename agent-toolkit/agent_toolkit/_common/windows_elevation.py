import ctypes
from ctypes import wintypes as w
from typing import Any

_windows: Any = ctypes


def current_process_elevated() -> bool:
    kernel = _windows.WinDLL("kernel32", use_last_error=True)
    security = _windows.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.argtypes, kernel.GetCurrentProcess.restype = [], w.HANDLE
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [w.HANDLE], w.BOOL
    security.OpenProcessToken.argtypes, security.OpenProcessToken.restype = (
        [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)],
        w.BOOL,
    )
    security.GetTokenInformation.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD)]
    security.GetTokenInformation.restype = w.BOOL
    token = w.HANDLE()
    if not security.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise _windows.WinError(_windows.get_last_error())
    try:
        value = w.DWORD(0)
        used = w.DWORD(0)
        if not security.GetTokenInformation(token, 20, ctypes.byref(value), ctypes.sizeof(value), ctypes.byref(used)):
            raise _windows.WinError(_windows.get_last_error())
        return bool(value.value)
    finally:
        if not kernel.CloseHandle(token):
            raise _windows.WinError(_windows.get_last_error())
