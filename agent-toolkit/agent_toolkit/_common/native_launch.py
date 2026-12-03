"""単独起動の更新スクリプトに、プラグイン管理の依存を持ち込まず起動引数を渡す。pyfltr: allow-comment"""

import os
import sys
from pathlib import Path
lazy import ctypes
lazy import uuid


def launch_uv_cache() -> Path:
    if os.name == "nt":
        override = Path(os.environ.get("WIN_PD_OVERRIDE_LOCAL_APPDATA", "").strip())
        base = override if override.is_absolute() else _windows_local_appdata()
        return base / "agent-toolkit" / "Cache" / "launch-uv-cache"
    base = Path(os.environ.get("XDG_CACHE_HOME", ""))
    if not base.is_absolute():
        base = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    return base / "agent-toolkit" / "launch-uv-cache"


def _windows_local_appdata() -> Path:
    """フォルダーが移動されていても、従来と同じWindows既知フォルダーを使う。 pyfltr: allow-comment"""
    if sys.platform != "win32":
        raise OSError("Windows専用のキャッシュパスです")
    folder_id = (ctypes.c_uint32 * 4).from_buffer_copy(uuid.UUID("f1b32785-6fba-4fcf-9d55-7b8e7f157091").bytes_le)
    get_path = ctypes.WinDLL("shell32").SHGetKnownFolderPath
    get_path.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    get_path.restype = ctypes.c_long
    free = ctypes.WinDLL("ole32").CoTaskMemFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = None
    path = ctypes.c_void_p()
    kf_flag_dont_verify = 0x4000
    try:
        result = get_path(ctypes.byref(folder_id), kf_flag_dont_verify, None, ctypes.byref(path))
        if result != 0 or not path.value:
            raise OSError(f"SHGetKnownFolderPathでLocal AppDataを取得できません (HRESULT=0x{result & 0xFFFFFFFF:08x})")
        return Path(ctypes.wstring_at(path.value))
    finally:
        free(path)


def native_launcher() -> Path | None:
    name = "atk-launcher.exe" if os.name == "nt" else "atk-launcher"
    path = Path.home() / ".local" / "bin" / name
    return path if path.is_file() and os.access(path, os.X_OK) else None


def launch_uv_arguments(cache: Path | None) -> list[str]:
    """Codexが照合する配布物に書き込まず、通常のuvキャッシュの整理ともロックを分ける。 pyfltr: allow-comment"""
    return [
        "uv",
        "run",
        *(["--no-cache"] if cache is None else ["--cache-dir", str(cache)]),
        "--no-config",
        "--no-project",
        "--python",
        "3.15",
        "python",
    ]


def launch_tool_command(root: Path, *arguments: str) -> list[str]:
    resolved = root.resolve()
    if (launcher := native_launcher()) is not None:
        return [str(launcher), str(resolved), *arguments]
    return [*launch_uv_arguments(launch_uv_cache()), str(resolved / "scripts" / "launch.py"), *arguments]
