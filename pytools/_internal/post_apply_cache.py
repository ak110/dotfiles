import datetime
import hashlib
import json
import os
import stat
import time
from collections.abc import Iterable
from pathlib import Path

import platformdirs

from pytools._internal import codex_plugin_manifests, common

_EXTERNAL_REFRESH_SECONDS = 24 * 60 * 60
_IGNORED = frozenset(
    {".git", ".venv", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".hypothesis", ".orphaned_at"}
)


def fingerprint(paths: Iterable[Path], *, values: Iterable[str] = ()) -> str:
    digest = hashlib.sha256()

    def add(data: bytes) -> None:
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)

    def read_error(error: OSError) -> None:
        raise error

    for value in values:
        add(b"value")
        add(value.encode())
    for root in paths:
        add(b"path")
        if not root.exists() and not root.is_symlink():
            add(b"missing")
            continue
        files = [root]
        if root.is_dir():
            files = []
            for directory, names, filenames in os.walk(root, onerror=read_error):
                names[:] = sorted(name for name in names if name not in _IGNORED)
                files.extend(Path(directory) / name for name in names if (Path(directory) / name).is_symlink())
                files.extend(Path(directory) / name for name in sorted(filenames) if name not in _IGNORED)
        add(b"present")
        add(str(len(files)).encode())
        for path in sorted(files):
            add(str(path.relative_to(root) if path != root else Path(".")).encode())
            add(str(stat.S_IMODE(path.lstat().st_mode)).encode())
            add(os.readlink(path).encode() if path.is_symlink() else path.read_bytes())
    return digest.hexdigest()


def record_path(name: str) -> Path:
    return Path(platformdirs.user_cache_dir("dotfiles", appauthor=False)) / "post-apply" / f"{name}.json"


def matches(name: str, key: str) -> bool:
    record = common.load_json_dict(record_path(name))
    return record is not None and record.get("key") == key


def save(name: str, key: str) -> None:
    common.atomic_write_text(record_path(name), json.dumps({"key": key}), tag="post-apply cache")


def external_is_fresh(name: str, key: str = "") -> bool:
    record = common.load_json_dict(record_path(name))
    if record is None or record.get("key", "") != key:
        return False
    refreshed_at = record.get("refreshed_at")
    return isinstance(refreshed_at, (int, float)) and 0 <= time.time() - refreshed_at < _EXTERNAL_REFRESH_SECONDS


def automatic_update_is_fresh(name: str, key: str = "") -> bool:
    return bool(os.environ.get(codex_plugin_manifests.PUBLISHED_HEAD_ENV)) and external_is_fresh(name, key)


def recent_automatic_prune(finished_at: str) -> bool:
    if not os.environ.get(codex_plugin_manifests.PUBLISHED_HEAD_ENV) or os.environ.get("UPDATE_DOTFILES_FORCE_PRUNE") == "1":
        return False
    try:
        finished = datetime.datetime.fromisoformat(finished_at)
        age = datetime.datetime.now(datetime.UTC) - finished
    except ValueError, TypeError, OverflowError:
        return False
    return 0 <= age.total_seconds() < _EXTERNAL_REFRESH_SECONDS


def invalidate_refresh(name: str) -> None:
    record_path(name).unlink(missing_ok=True)


def mark_external_refreshed(name: str, key: str = "") -> None:
    record = {"refreshed_at": time.time(), "key": key}
    common.atomic_write_text(record_path(name), json.dumps(record), tag="post-apply cache")
