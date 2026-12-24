import ctypes
import ctypes.util
import os
import pathlib
import sys

INSTALL_DIR = pathlib.Path.home() / ".local" / "lib" / "libarchive"
DLL_NAME = "libarchive-13.dll"


def prepare_dll_search(install_dir: pathlib.Path | None = None) -> None:
    """libarchive-cの`ffi.py`は`LIBARCHIVE`を最優先で参照し、なければ`find_library("archive")`を使う。
    本体DLLは複数の依存DLLを持つため、同じディレクトリを`os.add_dll_directory`でDLL loaderへ渡す。
    pyfltr: allow-comment(外部制約)
    """
    if sys.platform != "win32":
        return
    directory = INSTALL_DIR if install_dir is None else install_dir
    dll = directory / DLL_NAME
    if dll.exists():
        os.environ.setdefault("LIBARCHIVE", str(dll))
        os.add_dll_directory(str(directory))


def library_path() -> str | None:
    return os.environ.get("LIBARCHIVE") or ctypes.util.find_library("archive")


def _load_library(path: str) -> None:
    ctypes.CDLL(path)


def is_loadable(install_dir: pathlib.Path | None = None) -> bool:
    prepare_dll_search(install_dir)
    path = library_path()
    if not path:
        return False
    try:
        _load_library(path)
    except OSError:
        return False
    return True
