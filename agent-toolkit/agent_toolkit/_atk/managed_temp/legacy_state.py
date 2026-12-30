from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import stat
import typing

from agent_toolkit._atk.managed_temp import paths
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._atk.managed_temp.removal import remove_directory, remove_tree
from agent_toolkit._common import file_lock, json_file, unused_locks

_OLD_SCHEDULE_NAME = ".sweep/schedule"
_LEGACY_REGISTRY_SUFFIX = ".json"
_UNUSED_STATE_NAMES = ("wi-policies-v1", "wi-policies-v2", "wi-policies-v3", "wi-policies-v4", "wi-policies-v5", "wi-submit")
_UNUSED_STATE_FILES = ("serve/wi-entry-index.json", "process-loop/supervisor/wi-entry-index.json")
_LEGACY_CLEANUP_LOCK_SUFFIX = ".json.cleanup.lock"


def _legacy_lock_path(state_root: pathlib.Path, path: pathlib.Path) -> pathlib.Path:
    return state_root / f"{hashlib.sha256(os.fsencode(path)).hexdigest()}{_LEGACY_CLEANUP_LOCK_SUFFIX}"


def legacy_marker(area: pathlib.Path) -> dict[str, typing.Any] | None:
    marker = area / paths.LEGACY_MARKER_NAME
    try:
        metadata = marker.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(metadata.st_mode) or paths.is_link(metadata):
        raise ManagedTempError(f"旧形式の管理記録が通常ファイルではない: {marker}")
    try:
        record = json.loads(marker.read_text(encoding="utf-8"))
    except (UnicodeError, ValueError) as error:
        raise ManagedTempError(f"旧形式の管理記録を読めない: {marker}: {error}") from error
    if not isinstance(record, dict):
        raise ManagedTempError(f"旧形式の管理記録がオブジェクトではない: {marker}")
    return record


@contextlib.contextmanager
def _try_lock(path: pathlib.Path) -> typing.Generator[bool]:
    try:
        handle = path.open("a+", encoding="utf-8")
    except OSError:
        yield False
        return
    with handle:
        try:
            file_lock.acquire_lock(handle, blocking=False)
        except OSError:
            yield False
            return
        try:
            yield file_lock.still_at(handle, path)
        finally:
            file_lock.release_lock(handle)


def _unlink_released_lock(path: pathlib.Path) -> None:
    with contextlib.suppress(PermissionError):
        unused_locks.remove_if_unused(path, unused=lambda: True)


def remove_legacy_area(state_root: pathlib.Path, area: pathlib.Path, marker: dict[str, typing.Any]) -> bool:
    recorded = marker.get("path")
    original = pathlib.Path(recorded) if isinstance(recorded, str) and pathlib.Path(recorded).is_absolute() else area
    lock_path = _legacy_lock_path(state_root, original)
    collected = False
    with _try_lock(lock_path) as locked:
        if not locked:
            return False
        remove_tree(area)
        registry = lock_path.with_name(lock_path.name.removesuffix(".cleanup.lock"))
        if not os.path.lexists(original) and not any(state_root.glob(f"{registry.name}.consuming-*")):
            registry.unlink(missing_ok=True)
            collected = True
    if collected:
        _unlink_released_lock(lock_path)
    return True


def sweep_legacy_state(state_root: pathlib.Path) -> None:
    for name in (
        (state_root / _OLD_SCHEDULE_NAME),
        (state_root / ".sweep-schedule"),
        (state_root.parent / ".managed-temp-sweep-gate"),
    ):
        name.unlink(missing_ok=True)
    for unused in _UNUSED_STATE_NAMES:
        remove_directory(state_root.parent / unused)
    for unused in _UNUSED_STATE_FILES:
        with contextlib.suppress(PermissionError):
            (state_root.parent / unused).unlink(missing_ok=True)
    with os.scandir(state_root) as entries:
        names = sorted(entry.name for entry in entries if entry.is_file(follow_symlinks=False))
    consuming = {name.partition(".consuming-")[0] for name in names if ".consuming-" in name}
    for name in names:
        if name.endswith(_LEGACY_REGISTRY_SUFFIX) and len(name) == 64 + len(_LEGACY_REGISTRY_SUFFIX):
            if name in consuming:
                continue
            target = (json_file.read_object(state_root / name) or {}).get("path")
            if not isinstance(target, str) or os.path.lexists(target):
                continue
            with _try_lock(state_root / f"{name}.cleanup.lock") as locked:
                if locked:
                    (state_root / name).unlink(missing_ok=True)
            if locked:
                _unlink_released_lock(state_root / f"{name}.cleanup.lock")
        elif name.endswith(_LEGACY_CLEANUP_LOCK_SUFFIX):
            registry = name.removesuffix(".cleanup.lock")
            if registry in names or registry in consuming:
                continue
            with _try_lock(state_root / name) as locked:
                pass
            if locked:
                _unlink_released_lock(state_root / name)
    for reference, target in legacy_session_references(state_root, skip_unreadable=True):
        if os.path.lexists(target):
            continue
        lock = reference.with_suffix(".lock")
        with _try_lock(lock) as locked:
            if locked:
                reference.unlink(missing_ok=True)
        if locked:
            _unlink_released_lock(lock)


def legacy_session_references(state_root: pathlib.Path, *, skip_unreadable: bool) -> typing.Iterator[tuple[pathlib.Path, str]]:
    sessions = state_root / ".sessions"
    try:
        with os.scandir(sessions) as entries:
            references = sorted(sessions / entry.name for entry in entries if entry.is_file(follow_symlinks=False))
    except FileNotFoundError:
        return
    for reference in references:
        if "." in reference.name:
            continue
        try:
            record = json.loads(reference.read_text(encoding="utf-8"))
        except FileNotFoundError, UnicodeError, ValueError:
            continue
        except OSError:
            if skip_unreadable:
                continue
            raise
        target = record.get("path") if isinstance(record, dict) else None
        if isinstance(target, str):
            yield reference, target
