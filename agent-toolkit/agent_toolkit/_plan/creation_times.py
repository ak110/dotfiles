"""リモートヘルパーがimportするため、標準ライブラリ、`platformdirs`と`_common`だけに依存する。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import re
import typing

from agent_toolkit._common import file_lock as _file_lock
from agent_toolkit._common import storage_locations


def index_path() -> pathlib.Path:
    return storage_locations.cache_dir() / "creation-times" / "index.json"


_LEGACY_CACHE_NAME_RE = re.compile(r"^[0-9a-f]{64}\.json$")


_LEGACY_TEMPORARY_NAME_RE = re.compile(r"^\.[0-9a-f]{64}\.json\.\d+\.\d+\.tmp$")


@contextlib.contextmanager
def _exclusive_file_lock(path: pathlib.Path) -> typing.Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        _file_lock.acquire_lock(handle)
        try:
            yield
        finally:
            _file_lock.release_lock(handle)


def _index_lock_path() -> pathlib.Path:
    return index_path().with_name(index_path().name + ".lock")


def _enter_index_lock(stack: contextlib.ExitStack) -> bool:
    """キャッシュディレクトリを作成・書き込みできない環境ではロックファイルを開けず`OSError`となる。
    作成日時キャッシュの失敗で一覧機能を止めないため、この例外は呼び出し元へ伝播させない。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        stack.enter_context(_exclusive_file_lock(_index_lock_path()))
    except OSError:
        return False
    return True


def _index_key(host: str, root_key: str, rel: str) -> str:
    return hashlib.sha256(f"{host}\0{root_key}\0{rel}".encode()).hexdigest()


def _root_key(root: pathlib.Path) -> str:
    return str(root.resolve()).replace("\\", "/")


def _entry_ctime(entry: typing.Any) -> float | None:
    value = entry.get("ctime_epoch")
    return float(value) if isinstance(value, (int, float)) else None


def _load_index() -> dict[str, typing.Any]:
    try:
        payload = json.loads(index_path().read_text(encoding="utf-8"))
    except FileNotFoundError, ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    return {key: value for key, value in payload.items() if isinstance(value, dict)}


def _load_legacy_entries() -> dict[tuple[str, str], tuple[float, pathlib.Path]]:
    entries: dict[tuple[str, str], tuple[float, pathlib.Path]] = {}
    try:
        candidates = [path for path in index_path().parent.iterdir() if _LEGACY_CACHE_NAME_RE.match(path.name)]
    except OSError:
        return entries
    for candidate in candidates:
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        host = payload.get("host")
        rel = payload.get("path")
        ctime = _entry_ctime(payload)
        if isinstance(host, str) and isinstance(rel, str) and ctime is not None:
            entries[(host, rel)] = (ctime, candidate)
    return entries


def _write_index(index: dict[str, typing.Any]) -> bool:
    """一時ファイル名は`cleanup_creation_time_temporaries`の除去規則と一致する`index.json.<プロセスID>.tmp`とする。
    pyfltr: allow-comment(連動先)
    """
    content = json.dumps(index, ensure_ascii=False, indent=2) + "\n"
    temporary: pathlib.Path | None = None
    try:
        index_path().parent.mkdir(parents=True, exist_ok=True)
        temporary = index_path().with_name(f"{index_path().name}.{os.getpid()}.tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(index_path())
    except OSError:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()
        return False
    return True


def observed_creation_epoch(st: os.stat_result) -> float:
    """編集で変動する`st_ctime`は用いない。 pyfltr: allow-comment(判断の理由)"""
    birthtime = getattr(st, "st_birthtime", None)
    return float(birthtime) if birthtime is not None else float(st.st_mtime)


def update_creation_time_index(
    host: str,
    root: pathlib.Path,
    observed: dict[str, float],
    *,
    prune: bool = True,
    migrate_legacy: bool = True,
) -> dict[str, float]:
    root_key = _root_key(root)
    resolved: dict[str, float] = {}
    with contextlib.ExitStack() as stack:
        if not _enter_index_lock(stack):
            return dict(observed)
        try:
            index = _load_index()
        except OSError:
            return dict(observed)
        legacy = _load_legacy_entries() if migrate_legacy else {}
        migrated: list[pathlib.Path] = []
        updated: dict[str, typing.Any] = {}
        for rel, observed_epoch in observed.items():
            key = _index_key(host, root_key, rel)
            cached = _entry_ctime(index.get(key, {}))
            if cached is None:
                legacy_entry = legacy.get((host, rel))
                if legacy_entry is not None:
                    cached, legacy_path = legacy_entry
                    migrated.append(legacy_path)
            creation = min(observed_epoch, cached) if cached is not None else observed_epoch
            resolved[rel] = creation
            updated[key] = {"host": host, "root": root_key, "path": rel, "ctime_epoch": creation}
        changed = bool(migrated) or any(index.get(key) != entry for key, entry in updated.items())
        if prune:
            for key, entry in list(index.items()):
                if key not in updated and entry.get("host") == host and entry.get("root") == root_key:
                    del index[key]
                    changed = True
        index.update(updated)

        if changed and _write_index(index):
            for legacy_path in migrated:
                with contextlib.suppress(OSError):
                    legacy_path.unlink()
    return resolved


def cleanup_creation_time_temporaries() -> None:
    directory = index_path().parent
    if not directory.is_dir():
        return
    temporary_pattern = f"{index_path().name}.*.tmp"
    with contextlib.ExitStack() as stack:
        if not _enter_index_lock(stack):
            return
        try:
            candidates = list(directory.iterdir())
        except OSError:
            return
        for candidate in candidates:
            if not candidate.match(temporary_pattern) and not _LEGACY_TEMPORARY_NAME_RE.match(candidate.name):
                continue
            with contextlib.suppress(OSError):
                candidate.unlink()
