from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import pathlib
import re
import stat
from collections.abc import Mapping

from agent_toolkit._common import (
    plugin_environment,
    runtime_environment,
    state_paths,
)
lazy from agent_toolkit._common.windows_elevation import current_process_elevated

SCOPE_ENV = "AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE"
NAMESPACE_NAME = re.compile(r"agents-server(?:-(?:standard|elevated))?(?:-isolated-[0-9a-f]{64})?")
DISTRIBUTION_SCOPE_PREFIX = "distribution:"
NORMAL_SCOPE = "normal"
_MARKER = ".agent-toolkit-plugin-root.json"
# post_apply_cache.pyの`_IGNORED`はpytools側で、agent_toolkitを読み込まず対象も違うため共有しない。
# pyfltr: allow-comment(判断の理由)
CONTENT_EXCLUDED = frozenset(
    {
        ".orphaned_at",
        ".dotfiles-retired-holders.json",
        ".venv",
        "__pycache__",
        ".git",
        ".pytest_cache",
        ".ruff_cache",
        "node_modules",
        plugin_environment.LAUNCH_UV_CACHE,
    }
)
"""内容の指紋に含めない名前。保持配布物の複製も同じ名前を写さず、複製の内容を指紋と一致させる。
pyfltr: allow-comment(判断の理由)
"""


def normal_namespace(caller: runtime_environment.CallerContext) -> pathlib.Path:
    with runtime_environment.bind(caller):
        base = state_paths.state_dir() / "services" / "agents-server"
    if os.name == "nt":
        suffix = "elevated" if current_process_elevated() else "standard"
        return base.with_name(f"{base.name}-{suffix}")
    return base


def targets_normal_namespace(scope: str | None) -> bool:
    return not scope or scope == NORMAL_SCOPE


def scoped_namespace(base: pathlib.Path, scope: str | None) -> pathlib.Path:
    if scope is None or targets_normal_namespace(scope):
        return base
    digest = hashlib.sha256(scope.encode()).hexdigest()
    return base.with_name(f"{base.name}-isolated-{digest}")


def source_root(root: pathlib.Path) -> pathlib.Path:
    root = root.resolve()
    seen: set[pathlib.Path] = set()
    while root not in seen:
        seen.add(root)
        try:
            record = json.loads((root.parent / _MARKER).read_bytes())
        except FileNotFoundError:
            return root
        source = pathlib.Path(record["source"])
        if record.get("root_name") != root.name or not source.is_absolute():
            raise ValueError("保持配布物の複製元が不正")
        root = source.resolve()
    raise ValueError("保持配布物の複製元が循環")


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclasses.dataclass(frozen=True)
class _Directory:
    stamp: tuple[int, ...]
    entries: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class _Distribution:
    digest: str
    directories: dict[pathlib.Path, _Directory]
    files: dict[pathlib.Path, tuple[int, ...]]

    def changes(self, *, limit: int = 8, digests: Mapping[pathlib.Path, bytes] | None = None) -> list[str]:
        found: list[str] = []
        for path, directory in self.directories.items():
            try:
                info = path.lstat()
                if _stamp(info) != directory.stamp and (
                    _stamp(info)[:3] != directory.stamp[:3] or _entries(path) != directory.entries
                ):
                    found.append(f"{path} (フォルダーの構成)")
            except OSError as error:
                found.append(f"{path} (フォルダーを確認できない: {error.__class__.__name__})")
            if len(found) >= limit:
                return found
        for path, stamp in self.files.items():
            try:
                current = _stamp(path.stat())
                if current == stamp:
                    continue
                if digests is not None and current[:-1] == stamp[:-1] and _file_digest(path) == digests[path]:
                    continue
                found.append(f"{path} (ファイルの内容・時刻)")
            except OSError as error:
                found.append(f"{path} (ファイルを確認できない: {error.__class__.__name__})")
            if len(found) >= limit:
                return found
        return found


def _file_digest(path: pathlib.Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _entries(folder: pathlib.Path) -> tuple[str, ...]:
    with os.scandir(folder) as entries:
        return tuple(
            sorted(f"{'d' if entry.is_dir() else 'f'}:{entry.name}" for entry in entries if entry.name not in CONTENT_EXCLUDED)
        )


def content_digest(root: pathlib.Path) -> str:
    return _read_distribution(root.resolve()).digest


def _read_distribution(root: pathlib.Path) -> _Distribution:
    contents = hashlib.sha256()
    directories = {}
    observed_files = {}
    digests = {}
    pending = [root]
    while pending:
        folder = pending.pop()
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or folder.is_junction():
            raise ValueError("配布物のフォルダーにリンクがあるため内容を確定できない")
        folders = []
        files = []
        names = []
        with os.scandir(folder) as entries:
            for entry in entries:
                path = folder / entry.name
                if entry.is_dir():
                    if entry.name not in CONTENT_EXCLUDED:
                        folders.append(path)
                        names.append(f"d:{entry.name}")
                elif entry.name not in CONTENT_EXCLUDED:
                    files.append(path)
                    names.append(f"f:{entry.name}")
        directories[folder] = _Directory(_stamp(info), tuple(sorted(names)))
        pending.extend(sorted(folders, reverse=True))
        for path in sorted(files):
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("配布物の通常ファイル以外の内容は比較できない")
            observed_files[path] = _stamp(info)
            contents.update(os.fsencode(path.relative_to(root).as_posix()))
            contents.update(b"\0")
            digests[path] = _file_digest(path)
            contents.update(digests[path])
    result = _Distribution(contents.hexdigest(), directories, observed_files)
    if changes := result.changes(digests=digests):
        raise ValueError("読取中に配布物が変化した: " + "、".join(changes))
    return result
