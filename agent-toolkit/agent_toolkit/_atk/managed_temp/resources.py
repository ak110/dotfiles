"""所有が確定した作業領域で、再生成指定のある未使用環境だけを回収する。

呼出側が消費終了と領域の所有を確定する。記録・原稿・通常のプロジェクト環境は対象にしない。
"""

from __future__ import annotations

import contextlib
import enum
import errno
import logging
import os
import pathlib
import shutil
import stat
import subprocess
from collections.abc import Callable, Iterator
from typing import NotRequired, TypedDict

import psutil

from agent_toolkit._atk.managed_temp import paths, permissions
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._common import process_identity
from agent_toolkit._git import command as git_command

_DESCRIPTOR_SCAN = os.scandir in os.supports_fd and os.open in os.supports_dir_fd
_CACHE_SIGNATURE = "Signature: 8a477f597d28d172789f06886806bc55"


class Retained(TypedDict):
    path: str
    reason: str
    retryable: bool
    path_limited: NotRequired[bool]
    failed: NotRequired[bool]


class CleanupResult(TypedDict):
    next_action: NotRequired[str]
    removed: list[str]
    retained: list[Retained]


def log_retained(retained: list[Retained]) -> None:
    """通常の除外は集約し、再試行できる保持には対象と診断を残す。"""
    logger = logging.getLogger(__name__)
    retryable = [row for row in retained if row["retryable"]]
    excluded = [row for row in retained if not row["retryable"]]
    if retryable:
        logger.info("再生成物%d件の回収を保留した。次回の掃引で再試行する", len(retryable))
        logger.info("再生成物の保留理由: %s", retryable, extra={"post_apply_log_only": True})
    if excluded:
        logger.info("リンク・原本などの保護対象を回収から除外: %s件", len(excluded))
        logger.debug("再生成物の保護対象: %s", excluded)


def _input_stat(path: pathlib.Path, dir_fd: int | None, *, follow_symlinks: bool = True) -> os.stat_result | None:
    """判定材料の不在と、権限不足などで調べられない場合を区別する。"""
    try:
        return os.stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
    except FileNotFoundError, NotADirectoryError:
        return None


def _input_file(path: pathlib.Path, dir_fd: int | None) -> bool:
    return (metadata := _input_stat(path, dir_fd)) is not None and stat.S_ISREG(metadata.st_mode)


class _Regeneration(enum.Enum):
    ORDINARY = enum.auto()
    UNCONFIRMED = enum.auto()
    REGENERABLE = enum.auto()


def _regeneration_status(path: pathlib.Path, metadata: os.stat_result, parent_fd: int | None) -> _Regeneration:
    directory = (
        permissions.directory(path.name, dir_fd=parent_fd, expected=metadata, recover=False, display_path=path)
        if parent_fd is not None
        else contextlib.nullcontext()
    )
    with directory as child_fd:
        project = path.parent if parent_fd is None else pathlib.Path()
        child = path if child_fd is None else pathlib.Path()
        config = _input_stat(child / "pyvenv.cfg", child_fd, follow_symlinks=False)
        if path.name == ".venv" or (config is not None and (stat.S_ISREG(config.st_mode) or paths.is_link(config))):
            regenerable = (
                config is not None
                and stat.S_ISREG(config.st_mode)
                and not paths.is_link(config)
                and any(
                    _input_file(project / name, parent_fd)
                    for name in ("uv.lock", "requirements.txt", "requirements.lock", "poetry.lock")
                )
            )
        elif path.name == "node_modules":
            regenerable = _input_file(project / "package.json", parent_fd) and any(
                _input_file(project / name, parent_fd)
                for name in ("pnpm-lock.yaml", "package-lock.json", "yarn.lock", "bun.lock")
            )
        elif (
            path.name == "target"
            and _input_file(project / "Cargo.toml", parent_fd)
            and _input_file(project / "Cargo.lock", parent_fd)
        ):
            regenerable = True
        else:
            regenerable = is_tagged_cache(child, dir_fd=child_fd)
            if not regenerable and path.name != "target" and config is None:
                return _Regeneration.ORDINARY
        return _Regeneration.REGENERABLE if regenerable else _Regeneration.UNCONFIRMED


def is_tagged_cache(path: pathlib.Path, *, dir_fd: int | None = None) -> bool:
    tag = path / "CACHEDIR.TAG"
    metadata = _input_stat(tag, dir_fd, follow_symlinks=False)
    if metadata is None or not stat.S_ISREG(metadata.st_mode) or paths.is_link(metadata):
        return False
    opener = None if dir_fd is None else lambda name, flags: os.open(name, flags | os.O_NOFOLLOW, dir_fd=dir_fd)
    with open(tag, encoding="ascii", errors="replace", opener=opener) as stream:
        return stream.readline(len(_CACHE_SIGNATURE) + 2).rstrip("\r\n") == _CACHE_SIGNATURE


def process_references() -> list[pathlib.Path] | None:
    references = []
    try:
        username = psutil.Process().username()
    except psutil.Error, OSError:
        return None
    for process in psutil.process_iter():
        try:
            if process.username() != username or process_identity.terminated(process):
                continue
            command = process.cmdline()
            executable = ""
            try:
                executable = process.exe()
                references.append(pathlib.Path(executable))
            except psutil.AccessDenied:
                if not command:
                    return None
            try:
                references.append(pathlib.Path(process.cwd()))
            except psutil.AccessDenied:
                program = pathlib.Path(executable or (command[0] if command else "")).name.lower()
                if not command or program.startswith(("python", "pypy")) or program in {"uv", "uv.exe"}:
                    return None
            for argument in command:
                path = pathlib.Path(argument.split("=", 1)[-1])
                if path.is_absolute():
                    references.append(path)
        except psutil.NoSuchProcess:
            continue
        except psutil.Error, OSError:
            return None
    return references


def _marker_stamp(metadata: os.stat_result) -> tuple[int, ...]:
    return metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_mtime_ns, metadata.st_ctime_ns


def _empty_marker_stamp(marker: pathlib.Path, metadata: os.stat_result) -> tuple[int, ...] | None:
    if not stat.S_ISDIR(metadata.st_mode) or paths.is_link(metadata):
        return None
    with os.scandir(marker) as entries:
        if next(entries, None) is not None:
            return None
    stamp = _marker_stamp(metadata)
    if _marker_stamp(marker.lstat()) != stamp:
        raise OSError(f"確認中にGitの目印が変化した: {marker}")
    return stamp


def _git_protects_candidate(path: pathlib.Path, project: pathlib.Path) -> bool:
    """外側の Git への探索結果では、内側の壊れた目印を有効とみなさない。 pyfltr: allow-comment"""

    def run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return git_command.run(
            args,
            project,
            capture_output=True,
            text=True,
            check=check,
            timeout=10,
            recover_stale_lock=False,
        )

    anchor = run("rev-parse", "--is-inside-work-tree", "--show-prefix")
    if anchor.stdout != "true\n\n":
        raise OSError(f"Git作業ツリーの根を確認できない: {project}")
    relative = str(path.relative_to(project))
    if run("ls-files", "--", relative).stdout:
        return True
    ignored = run("check-ignore", "--quiet", "--", relative, check=False)
    if ignored.returncode == 1:
        return True
    ignored.check_returncode()
    return False


def _git_protected(path: pathlib.Path, root: pathlib.Path) -> tuple[bool, pathlib.Path, dict[pathlib.Path, tuple[int, ...]]]:
    project = path.parent
    usage_root = project
    empty_markers: dict[pathlib.Path, tuple[int, ...]] = {}
    while project.is_relative_to(root):
        marker = project / ".git"
        try:
            metadata = marker.lstat()
        except FileNotFoundError:
            metadata = None
        if metadata is not None and (stamp := _empty_marker_stamp(marker, metadata)) is not None:
            empty_markers[marker] = stamp
            usage_root = project
            metadata = None
        if metadata is not None:
            return _git_protects_candidate(path, project), project, empty_markers
        if project == root:
            break
        project = project.parent
    return False, usage_root, empty_markers


def path_length_limited(error: BaseException) -> bool:
    return os.name != "nt" and isinstance(error, OSError) and error.errno == errno.ENAMETOOLONG


def _transient_error(error: OSError | ManagedTempError | subprocess.SubprocessError) -> bool:
    """消滅・使用中の競合は手動の対処を求めずに次回の掃引へ回す。"""
    return isinstance(error, OSError) and (
        error.errno in {errno.ENOENT, errno.EBUSY, errno.EAGAIN, errno.ENOTEMPTY}
        or getattr(error, "winerror", None) in {32, 33}  # 共有違反・ロック違反
    )


def _candidate_directories(
    root: pathlib.Path, unreadable: Callable[[pathlib.Path, OSError], None]
) -> Iterator[tuple[pathlib.Path, int | None, list[os.DirEntry[str]], list[pathlib.Path]]]:
    pending = [root]
    while pending:
        parent = pending.pop()
        directory = (
            permissions.descriptor(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            if _DESCRIPTOR_SCAN
            else contextlib.nullcontext()
        )
        children: list[pathlib.Path] = []
        try:
            with directory as parent_fd:
                with os.scandir(parent if parent_fd is None else parent_fd) as entries:
                    listed = list(entries)
                yield parent, parent_fd, listed, children
        except OSError as error:
            unreadable(parent, error)
        pending.extend(reversed(children))


def cleanup_regenerable(
    root: pathlib.Path,
    *,
    references: Callable[[], list[pathlib.Path] | None],
    observe_parent: Callable[[pathlib.Path], Callable[[set[str]], None]] | None = None,
) -> CleanupResult:
    """所有・消費終了を確定した領域の環境を回収し、保持理由も同じ結果へ返す。

    登録worktreeは呼出側で所有を確定する。通常のプロジェクトをこの操作へ渡さない。
    リンクを辿らず、再生成物の配下へは走査を進めない。
    """
    result: CleanupResult = {"removed": [], "retained": []}
    if root.is_symlink() or root.is_junction() or not root.is_dir():
        result["retained"].append({"path": str(root), "reason": "所有領域の実体を確認できない", "retryable": True})
        return result

    def retain_error(path: str, operation: str, error: OSError | ManagedTempError | subprocess.SubprocessError) -> None:
        if path_length_limited(error):
            result["retained"].append(
                {"path": path, "reason": f"{operation}: {error}", "retryable": True, "path_limited": True}
            )
            return
        result["retained"].append(
            {"path": path, "reason": f"{operation}: {error}", "retryable": True, "failed": not _transient_error(error)}
        )

    def unreadable(path: pathlib.Path, error: OSError) -> None:
        retain_error(str(path), "走査不能", error)

    for parent, parent_fd, candidates, children in _candidate_directories(root, unreadable):
        finish = None
        removed_names: set[str] = set()
        for entry in candidates:
            name = entry.name
            if name == ".git":
                continue
            path = parent / name
            try:
                if parent_fd is None:
                    if not entry.is_dir():
                        continue
                    # WindowsのDirEntry.statではファイルIDが0になり、削除直前の照合に使えない。  # pyfltr: allow-comment
                    metadata = path.lstat()
                elif not entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                    continue
                else:
                    metadata = entry.stat(follow_symlinks=False)
                if paths.is_link(metadata):
                    result["retained"].append(
                        {"path": str(path), "reason": "リンク先の所有と再生成指定を確認しない", "retryable": False}
                    )
                    continue
                if not stat.S_ISDIR(metadata.st_mode):
                    continue
                regeneration = _regeneration_status(path, metadata, parent_fd)
                if regeneration is _Regeneration.ORDINARY:
                    children.append(path)
                    continue
                if regeneration is _Regeneration.UNCONFIRMED:
                    result["retained"].append({"path": str(path), "reason": "再生成の前提が未確認", "retryable": True})
                    continue
                protected, usage_root, empty_markers = _git_protected(path, root)
                reason = None
                retryable = False
                if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
                    reason = "異なる所有者の再生成物"
                elif protected:
                    reason = "Git原本または生成物としての無視指定がない"
                else:
                    # 正常な所有・Git保護と、消費終了や確認・修復後に再試行できる保持を区別する。
                    retryable = True

                    observed = references()
                    if observed is None:
                        reason = "実行中の使用参照を確認できない"
                    elif any(reference.is_relative_to(usage_root) for reference in observed):
                        reason = "実行中プロセスが使用している"
                    elif (
                        not path.resolve().is_relative_to(root.resolve())
                        or paths.is_link(path.lstat())
                        or path.stat() != metadata
                    ):
                        reason = "確認中に対象が変化した"
                if reason:
                    result["retained"].append({"path": str(path), "reason": reason, "retryable": retryable})
                    continue
                if observe_parent is not None and finish is None:
                    finish = observe_parent(parent)
                if any(_empty_marker_stamp(marker, marker.lstat()) != stamp for marker, stamp in empty_markers.items()):
                    result["retained"].append({"path": str(path), "reason": "確認中にGitの目印が変化した", "retryable": True})
                    continue
            except (OSError, ManagedTempError, subprocess.SubprocessError) as error:
                retain_error(str(path), "再生成物の確認失敗", error)
                continue
            try:
                shutil.rmtree(path)
                removed_names.add(name)
                result["removed"].append(str(path))
            except OSError as error:
                retain_error(str(path), "回収失敗", error)
        if finish is not None and removed_names:
            try:
                finish(removed_names)
            except OSError as error:
                retain_error(str(parent), "回収後の親の確認に失敗", error)
    return result
