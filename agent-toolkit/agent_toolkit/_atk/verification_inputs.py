from __future__ import annotations

import hashlib
import os
import pathlib
import shutil
import stat
import subprocess
import time

from agent_toolkit._common.inherited_venv import strip_inherited_venv
from agent_toolkit._git import command as _git_command

VERSION = 4

_SCAN_SECONDS = 10
_SCAN_ENTRIES = 250_000
# 検証の結果を変えず、検証自身が書き換えるツールのキャッシュ。  pyfltr: allow-comment
# 入力に含めると実行の前後で同定値がずれ、成功を再利用できない。  pyfltr: allow-comment
_CACHE_NAMES = frozenset(
    {"__pycache__", ".ruff_cache", ".hypothesis", ".pytest_cache", ".mypy_cache", ".textlintcache", ".launch-uv-cache"}
)
# POSIXとWindowsの仮想環境の配置。  pyfltr: allow-comment
_RECORD_PATTERNS = ("lib/python*/site-packages/*.dist-info/RECORD", "Lib/site-packages/*.dist-info/RECORD")
_LEGACY_CACHE_ROOTS = frozenset({".venv", "node_modules", "agent-toolkit-agy", "agent-toolkit-codex", "agent-basics-agy"})

type _Attributes = tuple[int, int, int, int, int, int]


class _ScanBudget:
    def __init__(self) -> None:
        self.deadline = time.monotonic() + _SCAN_SECONDS
        self.remaining = _SCAN_ENTRIES

    def take_entry(self) -> None:
        self.remaining -= 1
        self.check()

    def check(self) -> None:
        if self.remaining < 0 or time.monotonic() >= self.deadline:
            raise OSError("検証入力の走査上限を超えた")


def _attributes(value: os.stat_result) -> _Attributes:
    return value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _stable_attributes(value: os.stat_result, second: int) -> _Attributes:
    if any(stamp % 1_000_000_000 == 0 and stamp // 1_000_000_000 >= second for stamp in (value.st_mtime_ns, value.st_ctime_ns)):
        raise OSError("検証入力の時刻を同定できない")
    return _attributes(value)


def _is_reference(value: os.stat_result) -> bool:
    return stat.S_ISLNK(value.st_mode) or bool(getattr(value, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _file_attributes(
    path: pathlib.Path, entry: os.stat_result, second: int, *, root: pathlib.Path | None = None
) -> tuple[_Attributes, ...]:
    if not _is_reference(entry):
        if not stat.S_ISREG(entry.st_mode):
            raise OSError("通常のファイルでない入力を同定できない")
        return (_stable_attributes(entry, second),)

    target = path.stat()
    if stat.S_ISDIR(target.st_mode) and root is not None:
        relative = path.resolve(strict=True).relative_to(root)
        if root.name not in _LEGACY_CACHE_ROOTS or not _CACHE_NAMES.intersection(relative.parts):
            return (_stable_attributes(entry, second), _stable_attributes(target, second))
    if not stat.S_ISREG(target.st_mode):
        raise OSError("参照先の検証入力を同定できない")
    return (_stable_attributes(entry, second), _stable_attributes(target, second))


# 仮想環境は導入済みの配布物の一覧と各RECORDで同定する。  pyfltr: allow-comment
# `uv run`は`pyproject.toml`の時刻が変わるとeditableの配布物を導入し直し、起動スクリプトを書き換える。  pyfltr: allow-comment
# ファイルの属性で同定すると検証の途中の再導入で前後の同定値がずれ、成功を再利用できない。  pyfltr: allow-comment
# RECORDは導入したファイルの内容のハッシュを持ち、`uv_cache.json`の行を除けば導入内容の変化だけを表す。  pyfltr: allow-comment
def _virtual_environment(root: pathlib.Path, budget: _ScanBudget) -> str:
    fingerprint = hashlib.blake2b(digest_size=16)
    fingerprint.update((root / "pyvenv.cfg").read_bytes() + b"\0")
    records = sorted({path.resolve(strict=True) for pattern in _RECORD_PATTERNS for path in root.glob(pattern)})
    for record in records:
        budget.take_entry()
        distribution = record.parent.name
        lines = [
            line
            for line in record.read_bytes().splitlines()
            if not line.startswith(os.fsencode(f"{distribution}/uv_cache.json,"))
        ]
        fingerprint.update(os.fsencode(record.relative_to(root.resolve(strict=True))) + b"\0")
        fingerprint.update(b"\n".join(lines) + b"\0")
    return "venv:" + fingerprint.hexdigest()


def _tree(root: pathlib.Path, second: int, budget: _ScanBudget) -> str:
    fingerprint = hashlib.blake2b(digest_size=16)
    pending = [root]
    while pending:
        budget.check()
        directory = pending.pop()
        before = directory.lstat()
        if not stat.S_ISDIR(before.st_mode) or _is_reference(before):
            raise OSError("検証入力のディレクトリが変わった")
        with os.scandir(directory) as entries:
            children = []
            for entry in entries:
                budget.take_entry()
                children.append(entry)
        for entry in sorted(children, key=lambda child: child.name):
            budget.check()
            path = pathlib.Path(entry.path)
            entry_stat = path.lstat() if os.name == "nt" else entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(entry_stat.st_mode) and not _is_reference(entry_stat):
                if root.name in _LEGACY_CACHE_ROOTS and entry.name in _CACHE_NAMES:
                    continue
                pending.append(path)
                identity = ("dir", entry_stat.st_dev, entry_stat.st_ino, entry_stat.st_mode)
            else:
                identity = ("file", _file_attributes(path, entry_stat, second, root=root))
            fingerprint.update(os.fsencode(path.relative_to(root)) + b"\0")
            fingerprint.update(repr(identity).encode("ascii") + b"\0")
        if _attributes(directory.lstat()) != _attributes(before):
            raise OSError("走査中に検証入力のディレクトリが変わった")
    root_attributes = root.lstat()
    fingerprint.update(repr((root_attributes.st_dev, root_attributes.st_ino, root_attributes.st_mode)).encode("ascii"))
    return fingerprint.hexdigest()


type Attributes = dict[str, list[list[int]] | str]


def verification_input_attributes(
    argv: list[str], cwd: pathlib.Path, *, input_files: tuple[pathlib.Path, ...] = ()
) -> Attributes | None:
    return identify(argv, cwd, input_files=input_files)[0]


def identify(
    argv: list[str], cwd: pathlib.Path, *, input_files: tuple[pathlib.Path, ...] = ()
) -> tuple[Attributes | None, str | None]:
    env = dict(os.environ)
    strip_inherited_venv(env)
    search = os.pathsep.join(str(cwd / part) for part in env.get("PATH", os.defpath).split(os.pathsep))
    command = str(cwd / argv[0]) if os.path.dirname(argv[0]) else argv[0]
    executable = shutil.which(command, path=search)
    if executable is None:
        return None, f"実行ファイルを解決できない: {argv[0]}"
    budget = _ScanBudget()
    try:
        ignored = _git_command.run(
            ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"],
            cwd,
            capture_output=True,
            timeout=_SCAN_SECONDS,
        )
        if ignored.returncode:
            return None, f"Gitの無視対象の一覧を取得できない（終了{ignored.returncode}）"
        second = time.time_ns() // 1_000_000_000
        result: Attributes = {}
        for name in ignored.stdout.split(b"\0"):
            if not name:
                continue
            budget.take_entry()
            path = cwd / os.fsdecode(name)
            if path.name in _CACHE_NAMES:
                continue
            entry = path.lstat()
            if stat.S_ISDIR(entry.st_mode) and not _is_reference(entry) and (path / "pyvenv.cfg").is_file():
                result[str(path)] = _virtual_environment(path, budget)
            elif stat.S_ISDIR(entry.st_mode) and not _is_reference(entry):
                result[str(path)] = _tree(path, second, budget)
            else:
                result[str(path)] = [list(value) for value in _file_attributes(path, entry, second)]
        path = cwd / executable
        result[str(path)] = [list(value) for value in _file_attributes(path, path.lstat(), second)]
        for path in input_files:
            budget.take_entry()
            if not path.is_absolute():
                return None, f"範囲検証の入力ファイルが絶対パスでない: {path}"
            result[str(path)] = [list(value) for value in _file_attributes(path, path.lstat(), second)]
        budget.check()
        return result, None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return None, f"{type(error).__name__}: {error}"
