"""実行中のMCPが更新元のPythonとmiseに依存しないように、起動用の版を分ける。  pyfltr: allow-comment"""

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import filelock
import psutil
from agent_toolkit._common import private_directory, process_tree

from pytools._internal import common
from pytools.desktop_commander_mcp import _launch

# 入口の本体の先頭に終了を差し込み、サーバーを起動せずに依存の解決と読み込みだけを確かめる。  pyfltr: allow-comment
_LOAD_DEPENDENCIES = """\
import { registerHooks } from "node:module";
import { pathToFileURL } from "node:url";
let entry = true;
registerHooks({
  load(url, context, next) {
    const result = next(url, context);
    if (entry) {
      entry = false;
      result.source = "process.exit(0);" + String(result.source).replace(/^#!.*/, "");
    }
    return result;
  },
});
await import(pathToFileURL(process.argv[1]));
"""


def runtime_root() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "dotfiles" / "mcp"


def update_lock() -> filelock.FileLock:
    root = runtime_root()
    root.mkdir(parents=True, exist_ok=True)
    return filelock.FileLock(str(root / "register.lock"), timeout=120, preserve_lock_file=True)


def _modules(entry: Path) -> Path:
    for parent in reversed(entry.parents):
        if parent.name == "node_modules":
            return parent
    raise OSError(f"npmの導入先を特定できない: {entry}")


def _copy_python(base: Path, target: Path, source: Path) -> None:
    # uvのWindows版CPythonの実行ファイル、DLL、標準ライブラリだけを使う。  pyfltr: allow-comment
    for pattern in ("python*.exe", "*.dll", "*.pyd", "*.zip"):
        for path in base.glob(pattern):
            shutil.copy2(path, target)
    for name in ("Lib", "DLLs"):
        if (base / name).is_dir():
            shutil.copytree(base / name, target / name, ignore=shutil.ignore_patterns("site-packages", "__pycache__"))
    package = target / "Lib" / "site-packages" / "pytools"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    shutil.copytree(source, package / source.name, ignore=shutil.ignore_patterns("__pycache__", "*_test.py"))


def _verify(directory: Path, paths: tuple[Path, ...]) -> None:
    _run(directory, "pythonw.exe", "-I", "-c", "from pytools.desktop_commander_mcp import _launch, server")
    for path in paths:
        _verify_entry(directory, path)


def _verify_entry(directory: Path, path: Path) -> None:
    _run(directory, "node.exe", "--input-type=module", "-e", _LOAD_DEPENDENCIES, str(directory / path))


def _run(directory: Path, executable: str, *arguments: str) -> None:
    # 複製の直後は、ウイルス対策ソフトの走査でNodeの読み込みに時間がかかる。  pyfltr: allow-comment
    try:
        result = process_tree.run_with_timeout(
            [str(directory / executable), *arguments],
            cwd=directory,
            timeout=120,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.SubprocessError as error:
        raise OSError(f"MCPの起動環境を確認できない: {error}") from error
    if result.returncode != 0:
        raise OSError(f"MCPの起動環境を確認できない: {arguments[-1]}: {common.format_cli_error(result)}")


def prepare(node: Path, gateway: Path, commander: Path) -> tuple[Path, Path, Path, Path]:
    # miseは依存をjunctionの先の隣に置くため、入口も実体のパスで起動する。  pyfltr: allow-comment
    gateway, commander = gateway.resolve(), commander.resolve()
    base = Path(sys.base_prefix)
    source = Path(_launch.__file__).parent
    key = hashlib.sha256(str((sys.version, base, node, gateway, commander)).encode())
    for path in sorted(source.glob("*.py")):
        if not path.name.endswith("_test.py"):
            key.update(path.name.encode())
            key.update(path.read_bytes())
    root = runtime_root()
    destination = root / key.hexdigest()[:20]
    entries = (gateway, commander)
    paths = tuple(Path(str(i)) / "node_modules" / entry.relative_to(_modules(entry)) for i, entry in enumerate(entries))
    if not destination.exists():
        root.mkdir(parents=True, exist_ok=True)
        with private_directory.temporary(root, ".mcp-") as temporary:
            stage = temporary / "runtime"
            stage.mkdir()
            _copy_python(base, stage, source)
            shutil.copy2(node, stage / "node.exe")
            for i, entry in enumerate(entries):
                shutil.copytree(_modules(entry), stage / str(i) / "node_modules")
            for required in ("pythonw.exe", "Lib/os.py", *paths):
                if not (stage / required).is_file():
                    raise OSError(f"MCPの起動に必要なファイルがない: {required}")
            _verify(stage, paths)
            stage.rename(destination)
    else:
        _verify(destination, paths)
    return destination / "pythonw.exe", destination / "node.exe", destination / paths[0], destination / paths[1]


def uses_shared_tools() -> bool:
    """初回の切替前は旧bridgeの次のツール要求もmiseの旧版を使う。  pyfltr: allow-comment"""
    if sys.platform != "win32":
        return False
    root = runtime_root()
    for proc in psutil.process_iter(["name", "exe"]):
        if str(proc.info["name"]).lower() not in ("pythonw.exe", "node.exe"):
            continue
        try:
            args = proc.cmdline()
        except psutil.NoSuchProcess, psutil.AccessDenied:
            continue
        if Path(proc.info["exe"] or "").is_relative_to(root):
            continue
        if any("pytools.desktop_commander_mcp" in arg or "supergateway" in arg or "run_bridge.pyw" in arg for arg in args):
            return True
    return False


def collect(pythonw: Path | None) -> None:
    root = runtime_root()
    live = {pythonw.parent} if pythonw else set()
    for proc in psutil.process_iter(["exe"]):
        if proc.info["exe"]:
            live.add(Path(proc.info["exe"]).parent)
    for path in root.iterdir():
        if path in live or not re.fullmatch("[0-9a-f]{20}", path.name) or path.is_junction() or path.is_symlink():
            continue
        if (path / "Lib/site-packages/pytools/desktop_commander_mcp/_launch.py").is_file():
            with private_directory.temporary(root, ".mcp-") as temporary:
                path.rename(temporary / "unused")
