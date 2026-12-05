from __future__ import annotations

import contextlib
import dataclasses
import functools
import hashlib
import json
import os
import pathlib
import stat
import time
from collections.abc import Mapping

from agent_toolkit._common import (
    agents_generation_index,
    delegated_session,
    file_lock,
    plugin_environment,
    process_loop_session,
    runtime_environment,
    state_paths,
)
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError
lazy from agent_toolkit._common import plugin_root_leases
lazy from agent_toolkit._common.windows_elevation import current_process_elevated

SCOPE_ENV = "AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE"
UPDATE_ENV = "AGENT_TOOLKIT_AGENTS_SERVICE_UPDATE"
PROCESS_LOOP_MCP_ROOT_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_MCP_ROOT"
DISTRIBUTION_SCOPE_PREFIX = "distribution:"
_MARKER = ".agent-toolkit-plugin-root.json"
# pyfltr: allow-comment `.orphaned_at`（Claude Code）と`.dotfiles-retired-holders.json`（dotfilesのcache回収）は
# pyfltr: allow-comment 保持済みの配布物へ後から置く標識。コード世代の指紋へ含めると既存会話が隔離される。
# pyfltr: allow-comment post_apply_cache.pyの`_IGNORED`はpytools側で、agent_toolkitを読み込まず対象も違うため共有しない。
_EXCLUDED = {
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


def normal_namespace(caller: runtime_environment.CallerContext) -> pathlib.Path:
    with runtime_environment.bind(caller):
        base = state_paths.state_dir() / "services" / "agents-server"
    if os.name == "nt":
        suffix = "elevated" if current_process_elevated() else "standard"
        return base.with_name(f"{base.name}-{suffix}")
    return base


def scoped_namespace(base: pathlib.Path, scope: str | None) -> pathlib.Path:
    if not scope:
        return base
    digest = hashlib.sha256(scope.encode()).hexdigest()
    return base.with_name(f"{base.name}-isolated-{digest}")


def _published_mcp_root(root: pathlib.Path, caller: runtime_environment.CallerContext) -> pathlib.Path | None:
    directory = normal_namespace(caller)
    current = agents_generation_index.current_generation(directory) if directory.is_dir() else None
    roots = (current.get("root"),) if current else (caller.environment.get(PROCESS_LOOP_MCP_ROOT_ENV), str(root))
    if current and isinstance(value := current.get("root"), str) and pathlib.Path(value).is_absolute():
        # pyfltr: allow-comment 受付終了と起動が重なっても、回収される保持コピーより先に公開済みの配布元を使う。
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            roots = (str(source_root(pathlib.Path(value))), *roots)
    for value in dict.fromkeys(value for value in roots if isinstance(value, str)):
        candidate = pathlib.Path(value)
        if not candidate.is_absolute():
            continue
        candidate = candidate.resolve()
        if (
            (candidate / "scripts" / "launch.py").is_file()
            and (candidate / "agent_toolkit" / "agents_server_mcp.py").is_file()
            and (candidate / "agent_toolkit" / "_agents_server" / "service.py").is_file()
            and isolated_scope(directory, candidate) is None
        ):
            return candidate
    return None


def _uses_explicit_service_route(environment: Mapping[str, str]) -> bool:
    return bool(environment.get(SCOPE_ENV) or environment.get(UPDATE_ENV) == "1")


def prepare_process_loop_mcp_environment(environment: dict[str, str], cwd: pathlib.Path, *, root: pathlib.Path) -> None:
    environment.pop(PROCESS_LOOP_MCP_ROOT_ENV, None)
    if _uses_explicit_service_route(environment):
        return
    with contextlib.suppress(OSError, ValueError):
        if selected := _published_mcp_root(root, runtime_environment.CallerContext(environment, cwd)):
            environment[PROCESS_LOOP_MCP_ROOT_ENV] = str(selected)


def process_loop_published_root(root: pathlib.Path, environment: Mapping[str, str], cwd: pathlib.Path) -> pathlib.Path:
    actual_session = environment.get("CLAUDE_CODE_SESSION_ID")
    if (
        not actual_session
        or _uses_explicit_service_route(environment)
        or delegated_session.is_delegated(environment)
        or not process_loop_session.is_identified_process_loop_session(actual_session, environment)
    ):
        return root
    if approved := _published_mcp_root(root, runtime_environment.CallerContext(environment, cwd)):
        return approved
    raise ActionableError(
        "統括を通常の管理領域へ接続できません。公開済みの配布物を確認できませんでした",
        next_action="通常の管理領域で正式な配布物を準備・反映し、同じ統括の会話で接続し直す",
    )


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


def identity(root: pathlib.Path) -> tuple[str, str]:
    origin = os.path.normcase(str(source_root(root)))
    return origin, _content_digest(root)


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
    reusable_after_ns: int

    def reusable(self) -> bool:
        return time.time_ns() > self.reusable_after_ns and self.unchanged()

    def unchanged(self) -> bool:
        return not self.changes(limit=1)

    def changes(self, *, limit: int = 8) -> list[str]:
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
                if _stamp(path.stat()) != stamp:
                    found.append(f"{path} (ファイルの内容・時刻)")
            except OSError as error:
                found.append(f"{path} (ファイルを確認できない: {error.__class__.__name__})")
            if len(found) >= limit:
                return found
        return found


def _entries(folder: pathlib.Path) -> tuple[str, ...]:
    with os.scandir(folder) as entries:
        return tuple(
            sorted(f"{'d' if entry.is_dir() else 'f'}:{entry.name}" for entry in entries if entry.name not in _EXCLUDED)
        )


def _content_digest(root: pathlib.Path) -> str:
    return _read_distribution(root.resolve()).digest


@dataclasses.dataclass
class _Observation:
    distribution: _Distribution | None = None


@functools.lru_cache(maxsize=16)
def _cached_observation(_root: pathlib.Path) -> _Observation:
    return _Observation()


def _current_digest(root: pathlib.Path) -> str:
    cache = _cached_observation(root)
    observed = cache.distribution
    if observed is None or not observed.reusable():
        observed = _read_distribution(root)
        cache.distribution = observed if time.time_ns() > observed.reusable_after_ns else None
    return observed.digest


def _read_distribution(root: pathlib.Path) -> _Distribution:
    contents = hashlib.sha256()
    directories = {}
    observed_files = {}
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
                    if entry.name not in _EXCLUDED:
                        folders.append(path)
                        names.append(f"d:{entry.name}")
                elif entry.name not in _EXCLUDED:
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
            with path.open("rb") as stream:
                contents.update(hashlib.file_digest(stream, "sha256").digest())
    second_ns = 1_000_000_000
    latest_coarse_stamp = max(
        (
            value
            for item in (*(directory.stamp for directory in directories.values()), *observed_files.values())
            for value in item[-2:]
            if value % second_ns == 0
        ),
        default=-second_ns,
    )
    result = _Distribution(contents.hexdigest(), directories, observed_files, latest_coarse_stamp + second_ns)
    if not result.unchanged():
        raise ValueError("読取中に配布物が変化した: " + "、".join(result.changes()))
    return result


_PUBLISHED_PER_SOURCE = 32


def _published(directory: pathlib.Path) -> dict[str, str]:
    try:
        data = json.loads((directory / "published-distributions.json").read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or not all(isinstance(value, str) for value in data.values()):
        raise ValueError("公開済み配布物の記録が不正")
    return data


def isolated_scope(directory: pathlib.Path, root: pathlib.Path) -> str | None:
    source = os.path.normcase(str(root.resolve()))
    try:
        source = os.path.normcase(str(source_root(root)))
        # pyfltr: allow-comment 公開の記録は配布元のパスごとだが、同じ内容を別の場所に置いた配布物
        # pyfltr: allow-comment （開発用のmarketplaceなど）も同じ配布物として扱う。
        if _current_digest(root.resolve()) in _published(directory).values():
            return None
    except OSError, ValueError, TypeError, KeyError:
        pass
    return f"{DISTRIBUTION_SCOPE_PREFIX}{source}"


def _retained_digests(source: str) -> set[str] | None:
    """配布元から作られ、使用記録の残る保持コピーの内容を返す。確かめられなければNoneを返す。  pyfltr: allow-comment

    会話・サービスは保持コピーを使う間その使用記録を持つため、生きている会話・サービスが参照する内容はここに含まれる。
    """
    digests = set()
    try:
        for area in plugin_root_leases.leased_areas():
            root = plugin_root_leases.completed_plugin_copy(area)
            if root is not None and os.path.normcase(str(source_root(root))) == source:
                digests.add(_content_digest(root))
    except OSError, ValueError, KeyError, TypeError:
        return None
    return digests


def publish(directory: pathlib.Path, approved: tuple[str, str]) -> None:
    source, digest = approved
    with (directory / "published-distributions.lock").open("a+", encoding="utf-8") as handle:
        file_lock.acquire_lock(handle)
        try:
            # pyfltr: allow-comment 配布元ごとに過去の公開内容も残す。再公開で消すと、旧内容の保持コピーで動く会話が
            # pyfltr: allow-comment 次の呼び出しから隔離領域と判定され、通常領域の担当を操作できなくなる（2026-12-02、12-04）。
            entries = {}
            for key, value in _published(directory).items():
                entries[key if "\0" in key else f"{key}\0{value}"] = value
            entries.pop(f"{source}\0{digest}", None)
            entries[f"{source}\0{digest}"] = digest
            same_source = [key for key in entries if key.split("\0", 1)[0] == source]
            # pyfltr: allow-comment 上限は保持コピーの残らない内容だけに当てる。保持コピーを確かめられなければ消さない。
            if len(same_source) > _PUBLISHED_PER_SOURCE and (retained := _retained_digests(source)) is not None:
                unreferenced = [key for key in same_source if entries[key] not in retained]
                for key in unreferenced[: max(0, len(unreferenced) - _PUBLISHED_PER_SOURCE)]:
                    del entries[key]
            atomic_write(directory / "published-distributions.json", json.dumps(entries, ensure_ascii=False))
        finally:
            file_lock.release_lock(handle)
