from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import os
import pathlib
import re
import stat
import time
from collections.abc import Mapping

from agent_toolkit._common import (
    file_lock,
    plugin_environment,
    runtime_environment,
    state_paths,
)
from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._common import plugin_root_leases
lazy from agent_toolkit._common.windows_elevation import current_process_elevated


class AcceptanceOutsideNamespace(RuntimeError):
    """生存している受付へこの名前空間から接続できない。 pyfltr: allow-comment"""


SCOPE_ENV = "AGENT_TOOLKIT_AGENTS_SERVICE_SCOPE"
NAMESPACE_NAME = re.compile(r"agents-server(?:-(?:standard|elevated))?(?:-isolated-[0-9a-f]{64})?")
UPDATE_ENV = "AGENT_TOOLKIT_AGENTS_SERVICE_UPDATE"
DISTRIBUTION_SCOPE_PREFIX = "distribution:"
# pyfltr: allow-comment 管理サービスが委譲先のために作る配布物のコピーは、hookとMCPの設定をコピーの場所へ書き換えるため
# pyfltr: allow-comment 公開物とは異なる。コピーのMCPは作成元の実行基盤に固定されるため、コピーから呼んだ`atk agents`も
# pyfltr: allow-comment 同じ実行基盤で管理領域を決めるよう、コピーの直下に実行基盤の場所を残す。
SERVICE_ROOT_MARKER = ".agents-server-root.json"
NORMAL_SCOPE = "normal"
"""`SCOPE_ENV`で通常の管理領域を明示する値。呼出元のコードが公開前の配布物でも隔離領域へ移らない。  pyfltr: allow-comment

process-loopのスーパーバイザーが、会話の状態を持つ通常領域を起動し直しの後も使い続けるために渡す。
"""
_MARKER = ".agent-toolkit-plugin-root.json"
ANTIGRAVITY_DIRECTORY = "agent-toolkit-agy"
# pyfltr: allow-comment `.orphaned_at`（Claude Code）と`.dotfiles-retired-holders.json`（dotfilesのcache回収）は
# pyfltr: allow-comment 保持済みの配布物へ後から置く標識。コード世代の指紋へ含めると既存会話が隔離される。
# pyfltr: allow-comment post_apply_cache.pyの`_IGNORED`はpytools側で、agent_toolkitを読み込まず対象も違うため共有しない。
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
"""内容の指紋に数えない名前。保持配布物の複製も同じ名前を写さず、複製の内容を指紋と一致させる。  pyfltr: allow-comment"""


def normal_namespace(caller: runtime_environment.CallerContext) -> pathlib.Path:
    with runtime_environment.bind(caller):
        base = state_paths.state_dir() / "services" / "agents-server"
    if os.name == "nt":
        suffix = "elevated" if current_process_elevated() else "standard"
        return base.with_name(f"{base.name}-{suffix}")
    return base


def targets_normal_namespace(scope: str | None) -> bool:
    """`SCOPE_ENV`の値が通常の管理領域を指すか（値がないか`NORMAL_SCOPE`）を返す。  pyfltr: allow-comment"""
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


def native_root(root: pathlib.Path) -> pathlib.Path:
    """Antigravity向けに変換した配布物なら、同じ生成元のClaude Code向けの配布物を返す。  pyfltr: allow-comment

    管理サービスは自分のコードの場所を担当の`--plugin-dir`にも使う。変換した配布物にはClaude Code向けの
    MCP設定がなく、サブエージェント定義もAntigravityのツール名を持つため、受付先のコードの場所にしない。
    """
    if root.name != ANTIGRAVITY_DIRECTORY:
        return root
    native = source_root(root).parent / ANTIGRAVITY_DIRECTORY.removesuffix("-agy")
    return native if (native / "agent_toolkit" / "_agents_server" / "service.py").is_file() else root


def service_root(root: pathlib.Path) -> pathlib.Path:
    """配布物のコピーが記録した実行基盤の場所を返す。記録がないか不正なら`root`をそのまま返す。  pyfltr: allow-comment"""
    try:
        record = json.loads((root / SERVICE_ROOT_MARKER).read_bytes())
    except OSError, ValueError:
        return root
    value = record.get("root") if isinstance(record, dict) else None
    return pathlib.Path(value) if isinstance(value, str) and pathlib.Path(value).is_absolute() else root


def identity(root: pathlib.Path) -> tuple[str, str]:
    origin = os.path.normcase(str(source_root(root)))
    return origin, content_digest(root)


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

    def changes(self, *, limit: int = 8, digests: Mapping[pathlib.Path, bytes] | None = None) -> list[str]:
        """変化したパスを返す。`digests`を渡すと、`st_ctime_ns`だけが違うファイルは内容で比べる。  pyfltr: allow-comment

        別の版の公開と削除は、共有するハードリンクの数を変えて`st_ctime_ns`を進めるが、内容は変えない。
        """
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


@dataclasses.dataclass
class _Observation:
    distribution: _Distribution | None = None


@functools.lru_cache(maxsize=16)
def _cached_observation(_root: pathlib.Path) -> _Observation:
    return _Observation()


def _current_digest(root: pathlib.Path, store: pathlib.Path) -> str:
    cache = _cached_observation(root)
    observed = cache.distribution
    if observed is None or not observed.reusable():
        observed = _stored_distribution(store, root)
        if observed is None:
            observed = _read_distribution(root)
            _store_distribution(store, root, observed)
        cache.distribution = observed if time.time_ns() > observed.reusable_after_ns else None
    return observed.digest


_STORED_LIMIT = 32


def _store_path(store: pathlib.Path, root: pathlib.Path) -> pathlib.Path:
    """中継とCLIの起動ごとの全ファイルのハッシュ計算を省くため、観測した配布物の内容と時刻を保存する。

    保存先はサービスの名前空間の隣に置く（中継はsite-packagesなしで動くため、`state_paths`の解決に頼らない）。
    配布物の中は書かない（内容の指紋が変わり、Codexの照合にも掛かる）。
    読む側は同じ時刻と構成の確認（`_Distribution.reusable`）を通ったときだけ使う。  pyfltr: allow-comment
    """
    name = hashlib.sha256(os.fsencode(os.path.normcase(str(root)))).hexdigest()
    return store / f"{name}.json"


def _stored_distribution(store: pathlib.Path, root: pathlib.Path) -> _Distribution | None:
    try:
        data = json.loads(_store_path(store, root).read_bytes())
        if data.get("schema") != 1 or data.get("root") != str(root):
            return None
        observed = _Distribution(
            data["digest"],
            {root / name: _Directory(tuple(stamp), tuple(entries)) for name, stamp, entries in data["directories"]},
            {root / name: tuple(stamp) for name, stamp in data["files"]},
            data["reusable_after_ns"],
        )
    except OSError, ValueError, TypeError, KeyError:
        return None
    return observed if observed.reusable() else None


def _store_distribution(store: pathlib.Path, root: pathlib.Path, observed: _Distribution) -> None:
    if time.time_ns() <= observed.reusable_after_ns:
        return
    data = {
        "schema": 1,
        "root": str(root),
        "digest": observed.digest,
        "reusable_after_ns": observed.reusable_after_ns,
        "directories": [
            [path.relative_to(root).as_posix(), list(item.stamp), list(item.entries)]
            for path, item in observed.directories.items()
        ],
        "files": [[path.relative_to(root).as_posix(), list(stamp)] for path, stamp in observed.files.items()],
    }
    path = _store_path(store, root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(data, separators=(",", ":")))
        stored = sorted(path.parent.glob("*.json"), key=lambda item: item.stat().st_mtime_ns)
        for old in stored[:-_STORED_LIMIT]:
            old.unlink(missing_ok=True)
    except OSError:
        return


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
    if changes := result.changes(digests=digests):
        raise ValueError("読取中に配布物が変化した: " + "、".join(changes))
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
        if _current_digest(root.resolve(), directory.parent / "distribution-digests") in _published(directory).values():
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
                digests.add(content_digest(root))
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
