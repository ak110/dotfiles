import hashlib
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
from pathlib import Path, PureWindowsPath

import filelock
import psutil
import pytilpack.pathlib
from agent_toolkit._common import private_directory, process_tree, windows_job

from pytools._internal import common
from pytools.desktop_commander_mcp import _launch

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


def _verify(directory: Path, paths: tuple[Path, ...], node: Path | None = None) -> None:
    _run(directory, "pythonw.exe", "-I", "-c", "from pytools.desktop_commander_mcp import _launch, server")
    # 改名直前のstage内のnode.exeを起動するとWindowsで終了直後に一時的に掴まれ改名が拒否されるため、
    # 複製元のnodeで確認する。 pyfltr: allow-comment(外部制約)
    verifier = directory / "node.exe" if node is None else node
    for path in paths:
        _verify_entry(verifier, path)


def _verify_entry(node: Path, path: Path) -> None:
    _run(node.parent, node.name, "--input-type=module", "-e", _LOAD_DEPENDENCIES, str(path))


def _run(directory: Path, executable: str, *arguments: str) -> None:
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


def _package(entry: Path) -> Path:
    modules = _modules(entry)
    key = hashlib.sha256(str((entry, modules.stat().st_ino, entry.stat().st_ino)).encode())
    key.update(hashlib.sha256(entry.read_bytes()).digest())
    for directory in entry.parents:
        if directory == modules:
            break
        manifest = directory / "package.json"
        if manifest.is_file():
            key.update(hashlib.sha256(manifest.read_bytes()).digest())
    return runtime_root() / f"npm-{key.hexdigest()[:20]}"


def prepare(node: Path, gateway: Path, commander: Path) -> tuple[Path, Path, Path, Path]:
    # miseは依存をジャンクションの先の隣に置くため、入口も実体のパスで起動する。 pyfltr: allow-comment(外部制約)
    entries = (gateway.resolve(), commander.resolve())
    base = Path(sys.base_prefix)
    source = Path(_launch.__file__).parent
    packages = tuple(_package(entry) for entry in entries)
    references = "\n".join(package.name for package in packages)
    node_info = node.stat()
    key = hashlib.sha256(str((sys.version, base, node, node_info.st_ino, node_info.st_mtime_ns, references)).encode())
    for path in sorted(source.rglob("*.py")):
        if not path.name.endswith("_test.py"):
            key.update(hashlib.sha256(str(path.relative_to(source)).encode()).digest())
            key.update(hashlib.sha256(path.read_bytes()).digest())
    root = runtime_root()
    destination = root / key.hexdigest()[:20]
    root.mkdir(parents=True, exist_ok=True)
    with private_directory.temporary(root, ".mcp-stage-") as temporary:
        stage = destination
        if not stage.exists():
            stage = temporary / "runtime"
            stage.mkdir()
            _copy_python(base, stage, source)
            shutil.copy2(node, stage / "node.exe")
            (stage / "packages").write_text(references, encoding="ascii")
        elif (stage / "packages").read_text(encoding="ascii") != references:
            raise OSError(f"MCPの起動環境とパッケージが一致しない: {stage}")
        pending: dict[Path, Path] = {}
        launch: list[Path] = []
        checks: list[Path] = []
        for entry, package in zip(entries, packages, strict=True):
            modules = _modules(entry)
            relative = Path("node_modules") / entry.relative_to(modules)
            if not package.exists() and package not in pending:
                pending[package] = temporary / package.name
                common.copy_tree(modules, pending[package] / "node_modules")
            checks.append(pending.get(package, package) / relative)
            launch.append(package / relative)
        for required in (stage / "pythonw.exe", stage / "Lib/os.py", stage / "node.exe", *checks):
            if not required.is_file():
                raise OSError(f"MCPの起動に必要なファイルがない: {required}")
        _verify(stage, tuple(checks), node)
        for package, staged in pending.items():
            staged.rename(package)
        if stage != destination:
            stage.rename(destination)
    return destination / "pythonw.exe", destination / "node.exe", launch[0], launch[1]


def uses_shared_tools() -> bool:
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
        if PureWindowsPath(proc.info["exe"] or "").is_relative_to(PureWindowsPath(root)):
            continue
        if any("pytools.desktop_commander_mcp" in arg or "supergateway" in arg or "run_bridge.pyw" in arg for arg in args):
            return True
    return False


def collect(pythonw: Path | None) -> None:
    root = runtime_root()
    if not root.is_dir():
        return
    live = {common.windows_comparison_path(pythonw).parent} if pythonw else set()
    for proc in psutil.process_iter(["exe"]):
        if proc.info["exe"]:
            live.add(common.windows_comparison_path(Path(proc.info["exe"])).parent)
    retained: set[str] = set()
    for path in root.iterdir():
        if common.is_link_like(path):
            continue
        if re.fullmatch(r"\.mcp-stage-[a-z0-9_]{8}", path.name):
            _retire(path)
            continue
        if not re.fullmatch("[0-9a-f]{20}", path.name):
            continue
        if common.windows_comparison_path(path) not in live:
            if not (path / "Lib/site-packages/pytools/desktop_commander_mcp/_launch.py").is_file():
                continue
            if _retire(path):
                continue
        if (path / "0/node_modules").is_dir():
            continue
        names = (path / "packages").read_text(encoding="ascii").splitlines()
        if len(names) != 2 or not all(re.fullmatch("npm-[0-9a-f]{20}", name) for name in names):
            raise OSError(f"MCPの起動環境の参照が不正: {path}")
        retained.update(names)
    for path in root.iterdir():
        if (
            re.fullmatch("npm-[0-9a-f]{20}", path.name)
            and path.name not in retained
            and not common.is_link_like(path)
            and (path / "node_modules").is_dir()
        ):
            _retire(path)
    if any(root.glob(".unused-*")):
        process, _ = windows_job.start_detached_process(
            [sys.executable, "-I", "-m", "pytools._internal.desktop_commander_runtime"],
            windows=os.name == "nt",
            cwd=root,
        )
        threading.Thread(target=process.wait, daemon=True).start()


def _retire(path: Path) -> bool:
    try:
        path.rename(path.with_name(f".unused-{secrets.token_hex(10)}"))
    except OSError:
        return False
    return True


def _purge() -> None:
    root = runtime_root()
    with filelock.FileLock(str(root / "purge.lock"), preserve_lock_file=True):
        for path in root.glob(".unused-*"):
            if re.fullmatch(r"\.unused-[0-9a-f]{20}", path.name) and not common.is_link_like(path):
                pytilpack.pathlib.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    _purge()
