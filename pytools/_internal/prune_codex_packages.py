"""選択中・使用中の公式Codexパッケージを保ち、導入済みの古いパッケージを整理する。 pyfltr: allow-comment(判断の理由)"""

import collections.abc
import contextlib
import ctypes
import dataclasses
import errno
import json
import logging
import os
import pathlib
import re
import shutil
import sys

import psutil

from pytools._internal import codex_processes, codex_runtime, post_apply_outcome

logger = logging.getLogger(__name__)
_PACKAGES = ("standalone", "app-server-daemon")
_RELEASE_NAME = re.compile(
    r"(?:\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?|local-[0-9a-f]+)-"
    r"(?:x86_64|aarch64)-(?:unknown-linux-(?:musl|gnu)|apple-darwin|pc-windows-msvc)"
)
_NEXT_ACTION = "原因を解消し、`prune-codex-packages`を再実行する"


@dataclasses.dataclass
class PruneResult:
    """削除・保持理由・延期・失敗を呼び出し元へ渡す。 pyfltr: allow-comment(判断の理由)"""

    removed: list[pathlib.Path] = dataclasses.field(default_factory=list)
    retained: dict[pathlib.Path, list[str]] = dataclasses.field(default_factory=dict)
    deferred: list[str] = dataclasses.field(default_factory=list)
    failures: list[str] = dataclasses.field(default_factory=list)


class _DeferredError(RuntimeError):
    """更新との排他競合またはWindowsの実行中判定により次回へ延期する。 pyfltr: allow-comment(判断の理由)"""


def codex_home() -> pathlib.Path:
    """公式インストーラーと同じ実効CODEX_HOMEを返す。 pyfltr: allow-comment(判断の理由)"""
    return codex_runtime.codex_home()


def prune(*, home: pathlib.Path | None = None, windows: bool | None = None, dry_run: bool = False) -> PruneResult:
    """両パッケージを公式排他の内側で整理し、運用不良をfailureとして返す。 pyfltr: allow-comment(判断の理由)"""
    result = PruneResult()
    packages = (home if home is not None else codex_home()).absolute() / "packages"
    windows = sys.platform == "win32" if windows is None else windows
    for name in _PACKAGES:
        root = packages / name
        try:
            try:
                root.stat()
            except FileNotFoundError:
                if root.is_symlink():
                    raise ValueError("パッケージのリンク先が不在") from None
                continue
            if any(path.is_symlink() or path.is_junction() for path in (packages, root, root / "releases")):
                raise ValueError("パッケージ配置が外部へのリンク")
            # CODEX_HOME自体がリンクの場合も、列挙と選択先を同じ実体パスで比較する。 pyfltr: allow-comment(判断の理由)
            root = root.resolve(strict=True)
            with _install_lock(root, windows=windows):
                _prune_package(root, result, windows=windows, dry_run=dry_run)
        except _DeferredError as error:
            result.deferred.append(f"{root}: {error}。{_NEXT_ACTION}")
        except (ValueError, OSError, psutil.Error) as error:
            result.failures.append(f"{root}の整理に失敗: {type(error).__name__}: {error}")
    return result


def run() -> post_apply_outcome.PostApplyOutcome:
    result = prune()
    for path in result.removed:
        logger.info("Codex旧パッケージを削除: %s", path)
    for message in result.deferred:
        logger.warning("Codexパッケージ整理を延期: %s", message)
    return post_apply_outcome.PostApplyOutcome(
        changed=bool(result.removed),
        failure=" / ".join(result.failures) if result.failures else None,
        next_action=_NEXT_ACTION if result.failures else None,
    )


def _prune_package(root: pathlib.Path, result: PruneResult, *, windows: bool, dry_run: bool) -> None:
    releases = root / "releases"
    entries = sorted(releases.iterdir())
    retained = _selected_releases(root)
    processes = codex_processes.codex_processes()
    identified = [process for process in processes if process.identified]
    # 常駐する管理daemonと更新ループで延期するとWindowsでは整理が実行されないため、これらのパッケージは使用中として保持する。
    # デスクトップアプリに同梱された実行体のように、整理先の外と確認できるものは延期の理由にしない。
    # pyfltr: allow-comment(判断の理由)
    if windows and any(process.role == "session" and not _runs_outside(process, releases) for process in identified):
        raise _DeferredError("Codex実行中。Codexを終了して次回に整理する")
    for process in identified:
        if not process.executable:
            raise ValueError(f"Codexの実行パスを取得できない (pid {process.pid})")
        # Linuxの/procは削除済み実行体に接尾辞を付ける。実行中のパッケージへ対応付ける。
        # pyfltr: allow-comment(判断の理由)
        executable = pathlib.Path(process.executable.removesuffix(" (deleted)"))
        try:
            relative = executable.resolve().relative_to(releases.resolve())
        except ValueError:
            continue
        if relative.parts:
            retained.setdefault(releases / relative.parts[0], []).append(f"使用中 pid {process.pid} ({process.role})")
    if not windows:
        _retain_running_bundled_executables(releases, retained, {process.pid for process in identified})
    result.retained.update(retained)
    for release in entries:
        if release in retained:
            continue
        if not _complete_release(release, package=root.name):
            result.retained[release] = ["完成済み公式パッケージと確認できない"]
            continue
        if windows and (used := _file_in_use(release)) is not None:
            result.retained[release] = [f"使用中のファイル: {used}"]
            continue
        if dry_run:
            result.removed.append(release)
            continue
        try:
            shutil.rmtree(release)
        except OSError as error:
            result.failures.append(f"{release}の削除に失敗: {error}")
        else:
            result.removed.append(release)


def _runs_outside(process: codex_processes.CodexProcess, releases: pathlib.Path) -> bool:
    return process.executable is not None and not pathlib.Path(process.executable).resolve().is_relative_to(releases.resolve())


def _file_in_use(release: pathlib.Path) -> pathlib.Path | None:
    """途中まで削除した版を作らないよう、消せない実行ファイルを消す前に探す。

    Windowsは、実行中の実行ファイルを書き込みで開くことを拒否する。所在を読めないプロセスが使うものも分かる。
    実行中の実行ファイルを含むディレクトリの改名は成功するため、改名では見分けられない（2026-12-23にWindows 11で確認）。
    pyfltr: allow-comment(判断の理由)
    """
    for path in release.rglob("*"):
        if path.suffix.lower() not in {".exe", ".dll", ".node"} or not path.is_file():
            continue
        try:
            with path.open("r+b"):
                pass
        except PermissionError:
            return path
    return None


def _retain_running_bundled_executables(
    releases: pathlib.Path, retained: dict[pathlib.Path, list[str]], already_checked: set[int]
) -> None:
    resolved_releases = releases.resolve()
    for pid in psutil.pids():
        if pid in already_checked:
            continue
        try:
            executable = psutil.Process(pid).exe()
        except psutil.NoSuchProcess, psutil.AccessDenied:
            continue
        if not executable:
            continue
        try:
            relative = pathlib.Path(executable.removesuffix(" (deleted)")).relative_to(resolved_releases)
        except ValueError:
            continue
        if len(relative.parts) > 1:
            retained.setdefault(releases / relative.parts[0], []).append(f"同梱実行体を使用中 pid {pid}")


def _selected_releases(root: pathlib.Path) -> dict[pathlib.Path, list[str]]:
    releases = (root / "releases").resolve(strict=True)
    retained: dict[pathlib.Path, list[str]] = {}
    for name in ("current", ".migration-current"):
        path = root / name
        try:
            path.lstat()
        except FileNotFoundError:
            if name == "current":
                raise ValueError("currentが不在。公式導入をupdate-dotfilesで修復する") from None
            continue
        target = path.resolve(strict=True)
        if target.parent != releases or not target.is_dir():
            raise ValueError(f"{name}の選択先がreleases直下のディレクトリではない")
        if not _complete_release(target, package=root.name):
            raise ValueError(f"{name}の選択先が不完全。update-dotfilesで公式導入を修復する")
        retained.setdefault(target, []).append(name)
    # 公式の整理（app-server-daemonのrelease_pruning.rsとinstall.shのprune_standalone_releases）は、
    # 稼働中のプロセスの有無によらず、selection-historyの2行目に記録した直前のパッケージを残す。
    # 1行目が選択中のパッケージを指さない古い記録では直前の選択が不明なので、公式と同じく整理しない。
    # pyfltr: allow-comment(判断の理由)
    try:
        recorded = (root / "selection-history").read_text(encoding="utf-8").splitlines()[:2]
    except FileNotFoundError:
        recorded = []
    for value in filter(None, recorded):
        if pathlib.PurePath(value).name != value or "\\" in value or value in {".", ".."}:
            raise ValueError("selection-historyの記録が不正")
        if (releases / value).is_symlink() or (releases / value).is_junction():
            raise ValueError("selection-historyの記録がリンク")
    if recorded and recorded[0] != (root / "current").resolve(strict=True).name:
        for release in releases.iterdir():
            retained.setdefault(release, []).append("selection-historyが選択中のパッケージの記録ではないため整理しない")
    elif len(recorded) == 2 and recorded[1] and (releases / recorded[1]).is_dir():
        retained.setdefault(releases / recorded[1], []).append("selection-history")
    marker = root / "auto-update-version"
    try:
        value = marker.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return retained
    if not value or pathlib.PurePath(value).name != value or "\\" in value or value in {".", ".."}:
        raise ValueError("auto-update-versionの選択先が不正")
    target = releases / value
    if not target.is_dir() or target.is_symlink():
        raise ValueError("auto-update-versionの選択先が不在またはリンク")
    if not _complete_release(target, package=root.name):
        raise ValueError("auto-update-versionの選択先が不完全。update-dotfilesで公式導入を修復する")
    retained.setdefault(target, []).append("auto-update-version")
    return retained


def _complete_release(release: pathlib.Path, *, package: str) -> bool:

    if release.is_symlink() or release.is_junction() or not release.is_dir() or not _RELEASE_NAME.fullmatch(release.name):
        return False
    if release.name.startswith("local-") and package != "app-server-daemon":
        return False
    suffix = ".exe" if "windows" in release.name else ""
    manifest = release / "codex-package.json"
    if manifest.is_file():
        try:
            metadata = json.loads(manifest.read_text(encoding="utf-8"))
        except ValueError, UnicodeError:
            return False
        if not isinstance(metadata, dict):
            return False
        target, version = metadata.get("target"), metadata.get("version")
        if not isinstance(target, str) or not isinstance(version, str) or not version:
            return False
        if not release.name.endswith(f"-{target}") or metadata.get("entrypoint") != f"bin/codex{suffix}":
            return False
        if not release.name.startswith("local-") and release.name != f"{version}-{target}":
            return False
        required = (f"bin/codex{suffix}", f"bin/codex-code-mode-host{suffix}", f"codex-path/rg{suffix}")
        if not suffix and not release.name.startswith("local-"):
            required = (*required, "codex")
    else:
        if release.name.startswith("local-"):
            return False
        required = (f"codex{suffix}", f"codex-resources/rg{suffix}")
    if suffix:
        required = (*required, "codex-resources/codex-command-runner.exe", "codex-resources/codex-windows-sandbox-setup.exe")
    if "linux" in release.name:
        required = (*required, "codex-resources/bwrap")
    return all((release / path).is_file() and (suffix or os.access(release / path, os.X_OK)) for path in required)


@contextlib.contextmanager
def _install_lock(root: pathlib.Path, *, windows: bool) -> collections.abc.Generator[None]:
    """公式install.lockを共有不可オープンまたはflockで保持する。 pyfltr: allow-comment(判断の理由)"""
    path = root / "install.lock"
    directory_lock = root / "install.lock.d"
    if any(candidate.is_symlink() or candidate.is_junction() for candidate in (path, directory_lock)):
        raise ValueError("公式install.lockまたはinstall.lock.dがリンク")
    if directory_lock.exists():
        raise _DeferredError("公式install.lock.dが使用中")
    if windows:
        # 公式install.ps1のFileShare.Noneと同じ共有モードを指定する。
        # Linuxのctypes型情報にないWindows専用APIは、このOS分岐内で使用する。 pyfltr: allow-comment(判断の理由)
        kernel32 = ctypes.WinDLL(  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            "kernel32", use_last_error=True
        )
        create = kernel32.CreateFileW
        create.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        create.restype = ctypes.c_void_p
        handle = create(str(path), 0xC0000000, 0, None, 4, 0x80, None)
        if handle == ctypes.c_void_p(-1).value:
            error = ctypes.get_last_error()  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            if error == 32:  # CreateFileWのERROR_SHARING_VIOLATION。 pyfltr: allow-comment(判断の理由)
                raise _DeferredError("公式install.lockが使用中")
            raise OSError(f"公式install.lockを取得できない (Windows error {error})")
        close = kernel32.CloseHandle
        close.argtypes = [ctypes.c_void_p]
        close.restype = ctypes.c_int
        try:
            yield
        finally:
            close(handle)
    else:
        import fcntl  # noqa: PLC0415  # POSIX専用でありWindowsには存在しない。

        with path.open("a+b") as lock:
            lock_operation = fcntl.lockf if sys.platform == "darwin" and shutil.which("lockf") else fcntl.flock
            try:
                lock_operation(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                # fcntlのLOCK_NBはOSに応じてEACCESまたはEAGAINで競合を返す。 pyfltr: allow-comment(判断の理由)
                if error.errno in {errno.EACCES, errno.EAGAIN}:
                    raise _DeferredError("公式install.lockが使用中") from error
                raise
            yield
