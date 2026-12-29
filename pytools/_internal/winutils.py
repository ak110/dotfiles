"""Windows専用標準モジュール（winreg・msvcrt・ctypes.windllなど）はLinux上の型チェッカ（pyright・ty・mypy）が属性アクセ
スを`reportAttributeAccessIssue`などとして誤検出するため、`importlib.import_module()`経由で`typing.Any`型として取り扱
う方針とする。 pyfltr: allow-comment(外部制約)
"""

import contextlib
import logging
import ntpath
import os
import typing
from pathlib import Path, PureWindowsPath

import filelock
import platformdirs

from pytools._internal import log_format

logger = logging.getLogger(__name__)


def import_winreg() -> typing.Any:
    import importlib  # noqa: PLC0415

    return importlib.import_module("winreg")


def import_msvcrt() -> typing.Any:
    import importlib  # noqa: PLC0415

    return importlib.import_module("msvcrt")


def _read_env_var(root: str, key_path: str, name: str) -> tuple[str | None, int]:
    wr = import_winreg()
    with wr.OpenKey(getattr(wr, root), key_path, 0, wr.KEY_READ) as key:
        try:
            value, reg_type = wr.QueryValueEx(key, name)
        except FileNotFoundError:
            return None, wr.REG_SZ
    return value, reg_type


def read_user_env_var(name: str) -> tuple[str | None, int]:
    return _read_env_var("HKEY_CURRENT_USER", "Environment", name)


_SYSTEM_ENV_KEY = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"


def read_system_env_var(name: str) -> tuple[str | None, int]:
    return _read_env_var("HKEY_LOCAL_MACHINE", _SYSTEM_ENV_KEY, name)


def read_git_install_path() -> str | None:
    wr = import_winreg()
    for hive in (wr.HKEY_LOCAL_MACHINE, wr.HKEY_CURRENT_USER):
        try:
            with wr.OpenKey(hive, r"SOFTWARE\GitForWindows", 0, wr.KEY_READ) as key:
                return str(wr.QueryValueEx(key, "InstallPath")[0])
        except FileNotFoundError:
            continue
    return None


def write_user_env_var(name: str, value: str, reg_type: int) -> None:
    wr = import_winreg()
    with wr.OpenKey(wr.HKEY_CURRENT_USER, "Environment", 0, wr.KEY_SET_VALUE) as key:
        wr.SetValueEx(key, name, 0, reg_type, value)


def delete_user_env_var(name: str) -> bool:
    wr = import_winreg()
    with wr.OpenKey(wr.HKEY_CURRENT_USER, "Environment", 0, wr.KEY_SET_VALUE) as key:
        try:
            wr.DeleteValue(key, name)
        except FileNotFoundError:
            return False
    return True


def broadcast_environment_change() -> None:
    try:
        import ctypes  # noqa: PLC0415

        hwnd_broadcast = 0xFFFF
        wm_settingchange = 0x001A
        smto_abortifhung = 0x0002
        result = ctypes.c_size_t()
        windll = getattr(ctypes, "windll")  # noqa: B009
        send = windll.user32.SendMessageTimeoutW
        send.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        send.restype = ctypes.c_ssize_t
        send(
            hwnd_broadcast,
            wm_settingchange,
            0,
            "Environment",
            smto_abortifhung,
            5000,
            ctypes.byref(result),
        )
    except Exception as e:  # noqa: BLE001 -- 通知失敗は致命ではない
        logger.info(
            "環境変数変更のブロードキャストに失敗: %s。変更を反映するため新しい端末を開き直す", e, extra=log_format.SHOW
        )


def _load_kernel32(ctypes_module: typing.Any) -> typing.Any:
    return ctypes_module.WinDLL("kernel32", use_last_error=True)


@contextlib.contextmanager
def exclusive_file_lock(path: Path) -> typing.Generator[bool]:
    import ctypes  # noqa: PLC0415

    kernel32 = _load_kernel32(ctypes)
    handle = _open_file(kernel32, str(path), access=0xC0000000, share=0, create=True)
    if handle is None:
        windows_ctypes = typing.cast(typing.Any, ctypes)
        error = windows_ctypes.get_last_error()
        if error != 32:
            raise OSError(f"{path}を取得できない (Windowsエラー {error})")
        yield False
        return
    try:
        yield True
    finally:
        _close_handle(kernel32, handle)


def _close_handle(kernel32: typing.Any, handle: int) -> None:
    import ctypes  # noqa: PLC0415

    close = kernel32.CloseHandle
    close.argtypes = [ctypes.c_void_p]
    close.restype = ctypes.c_int
    close(handle)


def _open_file(kernel32: typing.Any, path: str, *, access: int, share: int, create: bool = False) -> int | None:
    import ctypes  # noqa: PLC0415

    open_existing = 3
    open_always = 4
    file_flag_backup_semantics = 0x02000000
    file_flag_open_reparse_point = 0x00200000
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p
    handle = create_file(
        path,
        access,
        share,
        None,
        open_always if create else open_existing,
        0x80 if create else file_flag_backup_semantics | file_flag_open_reparse_point,
        None,
    )
    return None if handle == ctypes.c_void_p(-1).value else handle


def set_link_times(path: str, timestamp: float) -> None:
    import ctypes  # noqa: PLC0415

    windows_ctypes = typing.cast(typing.Any, ctypes)

    class _FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

    filetime_value = int((timestamp + 11_644_473_600) * 10_000_000)
    filetime = _FileTime(filetime_value & 0xFFFFFFFF, filetime_value >> 32)
    file_write_attributes = 0x00000100
    file_share_read = 0x00000001
    file_share_write = 0x00000002
    file_share_delete = 0x00000004

    kernel32 = _load_kernel32(ctypes)
    handle = _open_file(
        kernel32, path, access=file_write_attributes, share=file_share_read | file_share_write | file_share_delete
    )
    if handle is None:
        raise windows_ctypes.WinError(windows_ctypes.get_last_error())

    set_file_time = kernel32.SetFileTime
    set_file_time.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    set_file_time.restype = ctypes.c_int
    try:
        if not set_file_time(handle, None, ctypes.byref(filetime), ctypes.byref(filetime)):
            raise windows_ctypes.WinError(windows_ctypes.get_last_error())
    finally:
        _close_handle(kernel32, handle)


def path_key(entry: str) -> str:
    expanded = ntpath.expandvars(entry)
    if not expanded:
        return ""
    return str(PureWindowsPath(expanded)).lower()


def user_path_lock() -> filelock.FileLock:
    path = Path(platformdirs.user_state_dir("dotfiles", appauthor=False)) / "locks" / "user-path.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    return filelock.FileLock(path, timeout=60, preserve_lock_file=True)


def append_user_path(entry: str) -> bool:
    with user_path_lock():
        return _append_user_path(entry)


def _append_user_path(entry: str) -> bool:
    wr = import_winreg()
    current, reg_type = read_user_env_var("Path")
    if current is None:
        current = ""
        reg_type = wr.REG_EXPAND_SZ
    system_value, _ = read_system_env_var("Path")
    entries = [e for e in current.split(";") if e]
    registered = {path_key(e) for e in [*entries, *(system_value or "").split(";")] if e}
    if path_key(entry) in registered:
        return False
    entries.append(entry)
    new_value = ";".join(entries)
    if "%" in new_value and reg_type == wr.REG_SZ:
        reg_type = wr.REG_EXPAND_SZ
    write_user_env_var("Path", new_value, reg_type)
    return True


def describe_tree_users(root: Path, *, limit: int = 10) -> str:
    """Restart Managerはディレクトリのハンドルを報告しないため、共有なしで開き直して共有違反になる項目も数える。
    ハードリンクは、`root`の外のパスで開いたプロセスも使用者に含まれるが、それだけでは`root`の改名を妨げな
    いため分けて示す。 pyfltr: allow-comment(外部制約)
    """
    unlisted: list[str] = []
    own = [root]
    linked: list[Path] = []
    for directory, directories, files in os.walk(root, onerror=lambda error: unlisted.append(str(error))):
        own.extend(Path(directory, name) for name in sorted(directories))
        for path in (Path(directory, name) for name in sorted(files)):
            (linked if _has_other_links(path) else own).append(path)
    described = f"配下だけにある項目: {_describe_users(root, own, limit)}"
    if linked:
        described += (
            "。配下の外とハードリンクを共有するファイル（外のパスで開いているだけなら改名を妨げない）: "
            f"{_describe_users(root, linked, limit)}"
        )
    if unlisted:
        described += f"。列挙できないディレクトリ: {_count_and_head(unlisted, limit)}"
    return described


def _has_other_links(path: Path) -> bool:
    try:
        return path.lstat().st_nlink > 1
    except OSError:
        return False


def _describe_users(root: Path, paths: list[Path], limit: int) -> str:
    try:
        users = _restart_manager_users([path for path in paths if path.is_file()])
        users_text = "、".join(users) if users else "なし"
    except Exception as error:  # noqa: BLE001
        users_text = f"取得に失敗: {error!r}"
    described = f"開いているプロセス: {users_text}、他から開かれている項目（{len(paths)}件中）: "
    error_sharing_violation = 32
    try:
        errors = {path: _exclusive_open_error(path) for path in paths}
    except Exception as error:  # noqa: BLE001
        return f"{described}確認に失敗: {error!r}"
    busy = [str(path.relative_to(root)) for path, code in errors.items() if code == error_sharing_violation]
    unknown = [
        f"{path.relative_to(root)}はエラー{code}"
        for path, code in errors.items()
        if code not in (None, error_sharing_violation)
    ]
    described += _count_and_head(busy, limit) if busy else "なし"
    return f"{described}、確認できない項目: {_count_and_head(unknown, limit)}" if unknown else described


def _count_and_head(items: list[str], limit: int) -> str:
    return f"{len(items)}件（{'、'.join(items[:limit])}{' ほか' if len(items) > limit else ''}）"


def _restart_manager_users(files: list[Path]) -> list[str]:
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    if not files:
        return []
    windows_ctypes = typing.cast(typing.Any, ctypes)

    class _UniqueProcess(ctypes.Structure):
        _fields_ = [("dwProcessId", wintypes.DWORD), ("ProcessStartTime", wintypes.FILETIME)]

    class _ProcessInfo(ctypes.Structure):
        _fields_ = [
            ("Process", _UniqueProcess),
            ("strAppName", wintypes.WCHAR * 256),
            ("strServiceShortName", wintypes.WCHAR * 64),
            ("ApplicationType", ctypes.c_int),
            ("AppStatus", wintypes.ULONG),
            ("TSSessionId", wintypes.DWORD),
            ("bRestartable", wintypes.BOOL),
        ]

    error_more_data = 234
    restart_manager = windows_ctypes.WinDLL("rstrtmgr")
    session = wintypes.DWORD()
    key = ctypes.create_unicode_buffer(33)
    if result := restart_manager.RmStartSession(ctypes.byref(session), 0, key):
        raise windows_ctypes.WinError(result)
    try:
        names = (wintypes.LPCWSTR * len(files))(*(str(path) for path in files))
        if result := restart_manager.RmRegisterResources(session, len(files), names, 0, None, 0, None):
            raise windows_ctypes.WinError(result)
        needed = wintypes.UINT()
        count = wintypes.UINT(0)
        reasons = wintypes.DWORD()
        result = restart_manager.RmGetList(session, ctypes.byref(needed), ctypes.byref(count), None, ctypes.byref(reasons))
        if result == 0:
            return []
        if result != error_more_data:
            raise windows_ctypes.WinError(result)
        infos = (_ProcessInfo * needed.value)()
        count = wintypes.UINT(needed.value)
        result = restart_manager.RmGetList(session, ctypes.byref(needed), ctypes.byref(count), infos, ctypes.byref(reasons))
        if result:
            raise windows_ctypes.WinError(result)
        return [
            f"{info.strAppName}（PID {info.Process.dwProcessId}"
            + (f"、サービス {info.strServiceShortName}" if info.strServiceShortName else "")
            + "）"
            for info in infos[: count.value]
        ]
    finally:
        restart_manager.RmEndSession(session)


def _exclusive_open_error(path: Path) -> int | None:
    import ctypes  # noqa: PLC0415

    windows_ctypes = typing.cast(typing.Any, ctypes)
    file_read_data = 0x00000001
    delete = 0x00010000
    kernel32 = _load_kernel32(ctypes)
    handle = _open_file(kernel32, str(path), access=file_read_data | delete, share=0)
    if handle is None:
        return windows_ctypes.get_last_error()
    _close_handle(kernel32, handle)
    return None
