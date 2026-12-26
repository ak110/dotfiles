from __future__ import annotations

import contextlib
import errno
import fnmatch
import logging
import os
import shutil
import stat
import uuid
from collections.abc import Callable, Generator
from pathlib import Path

from agent_toolkit._common.atomic_file import replace_file

from pytools._internal import common

logger = logging.getLogger(__name__)

_LINK_LOOP = 1921


class Failures:
    def __init__(self) -> None:
        self.count = 0
        self.details: list[tuple[Path, str]] = []

    def add(self, path: Path, reason: object) -> None:
        self.count += 1
        self.details.append((path, str(reason)))
        logger.warning(
            "処理できなかった項目を残しました: %s（%s）。ほかの項目の処理は続けます。原因を取り除いてから再実行してください。",
            path,
            reason,
        )

    @contextlib.contextmanager
    def keep_going(self, path: Path) -> Generator[None]:
        try:
            yield
        except (OSError, UnicodeError) as error:
            self.add(path, error)


def scan(
    root: Path, failures: Failures, *, recursive: bool = True, ignore: Callable[[Path], bool] = lambda _path: False
) -> list[Path]:
    found: list[Path] = []
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                names = [entry.name for entry in entries]
        except OSError as error:
            if not ignore(directory / "_"):
                failures.add(directory, error)
            continue
        for path in map(directory.joinpath, names):
            try:
                mode = path.lstat().st_mode
            except OSError as error:
                if not ignore(path):
                    failures.add(path, error)
                continue
            found.append(path)
            if recursive and stat.S_ISDIR(mode):
                pending.append(path)
    return found


def scan_files(
    root: Path, failures: Failures, pattern: str, *, recursive: bool = False, shell_glob: bool = False
) -> list[Path]:
    relative = Path(pattern)
    if relative.anchor:
        raise ValueError("相対パターンを指定してください")
    if not relative.parts or pattern.endswith(os.sep) or (os.altsep and pattern.endswith(os.altsep)):
        return []
    parts = ("**", *relative.parts) if recursive else relative.parts
    pending = [(root, {0})]
    files: list[Path] = []
    while pending:
        directory, positions = pending.pop()
        for index in range(len(parts) - 1):
            if index in positions and parts[index] == "**":
                positions.add(index + 1)
            if index in positions and parts[index] == "..":
                pending.append((directory / "..", {index + 1}))
        for path in scan(directory, failures, recursive=False):
            matches = {
                i
                for i in positions
                if fnmatch.fnmatch(path.name, parts[i])
                and (not shell_glob or not path.name.startswith(".") or parts[i].startswith("."))
            }
            if not matches:
                continue
            with failures.keep_going(path):
                mode = _mode(path)
                if stat.S_ISREG(mode) and len(parts) - 1 in matches:
                    files.append(path)
                elif stat.S_ISDIR(mode):
                    children = {i + 1 for i in matches if parts[i] != "**" and i + 1 < len(parts)}
                    if shell_glob or not path.is_symlink():
                        children.update(i for i in matches if parts[i] == "**")
                    if children:
                        pending.append((path, children))
    return files


def _mode(path: Path) -> int:
    try:
        return path.stat().st_mode
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP) or getattr(error, "winerror", None) == _LINK_LOOP:
            return 0
        raise


def is_file(path: Path) -> bool:
    return stat.S_ISREG(_mode(path))


def is_dir(path: Path) -> bool:
    return stat.S_ISDIR(_mode(path))


def is_missing(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError, NotADirectoryError:
        return True
    return False


def _write(target: Path, writer: Callable[[Path], object]) -> None:
    destination = common.link_destination(target)
    temporary = destination.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        writer(temporary)
        replace_file(str(temporary), destination)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.chmod(stat.S_IWRITE)
            temporary.unlink()
        raise


def copy_file(source: Path, target: Path) -> None:
    _write(target, lambda temporary: shutil.copy2(source, temporary))


def write_bytes(target: Path, content: bytes) -> None:
    _write(target, lambda temporary: temporary.write_bytes(content))


def is_occupied(source: Path, target: Path) -> bool:
    if is_missing(target):
        return False
    return not (
        source.name.casefold() == target.name.casefold() and source.parent.samefile(target.parent) and source.samefile(target)
    )


def move(source: Path, target: Path, *, overwrite: bool = False) -> None:
    if not overwrite and is_occupied(source, target):
        raise FileExistsError(errno.EEXIST, "移動先に同名の項目がある", str(target))
    try:
        if overwrite:
            source.replace(target)
        else:
            source.rename(target)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        if common.is_link_like(source) or not is_file(source):
            shutil.move(source, target)
            return
        copy_file(source, target)
        source.unlink()
