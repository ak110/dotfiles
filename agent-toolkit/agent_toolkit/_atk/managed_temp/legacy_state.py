"""旧形式の登録簿・会話参照・cleanupロック・marker付き領域を、旧形式を使うプロセスの利用を妨げない範囲で個別に回収する。"""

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
from agent_toolkit._common import file_lock

_OLD_SCHEDULE_NAME = ".sweep/schedule"
_LEGACY_REGISTRY_SUFFIX = ".json"
_UNUSED_STATE_NAMES = ("wi-policies-v1", "wi-policies-v2", "wi-policies-v3", "wi-submit")
"""今の版が読まない状態。先行適用の照合の旧世代のキャッシュと、撤去した`atk wi submit`の台帳。  pyfltr: allow-comment"""
_LEGACY_CLEANUP_LOCK_SUFFIX = ".json.cleanup.lock"


def _legacy_lock_path(state_root: pathlib.Path, path: pathlib.Path) -> pathlib.Path:
    """旧形式の対象を回収中に保持するcleanupロックのパスを返す。"""
    return state_root / f"{hashlib.sha256(os.fsencode(path)).hexdigest()}{_LEGACY_CLEANUP_LOCK_SUFFIX}"


def legacy_marker(area: pathlib.Path) -> dict[str, typing.Any] | None:
    """不在だけをNoneとする。読取不能なら削除に使う旧形式のロックも特定できない。"""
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
    """競合時は待たずに偽を渡す。旧形式の状態を個別に扱う場合は開けない対象も次回へ残す。"""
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
            yield True
        finally:
            file_lock.release_lock(handle)


def _unlink_released_lock(path: pathlib.Path) -> None:
    """解放して閉じたロックファイルを削除する。他のプロセスが開いていて削除できなければ次の調査まで残す。

    Windowsは開いているファイルを削除できないため、ロックの保持中には削除しない。
    """
    with contextlib.suppress(PermissionError):
        path.unlink(missing_ok=True)


def remove_legacy_area(state_root: pathlib.Path, area: pathlib.Path, marker: dict[str, typing.Any]) -> bool:
    """旧marker付きの領域を、旧形式のcleanupロックを待たずに取れた場合だけ削除する。取れなければ偽を返す。"""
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
    """旧形式の登録簿・会話参照・cleanupロックのうち、対象がなくロックを取れたものだけを個別に回収する。

    旧形式を使うプロセスが解決に使う間は残すため、対象が実在する登録・参照と、消費途中状態を持つ登録は保持する。
    """
    for name in (
        (state_root / _OLD_SCHEDULE_NAME),
        (state_root / ".sweep-schedule"),
        (state_root.parent / ".managed-temp-sweep-gate"),
    ):
        name.unlink(missing_ok=True)
    for unused in _UNUSED_STATE_NAMES:
        remove_directory(state_root.parent / unused)
    with os.scandir(state_root) as entries:
        names = sorted(entry.name for entry in entries if entry.is_file(follow_symlinks=False))
    consuming = {name.partition(".consuming-")[0] for name in names if ".consuming-" in name}
    for name in names:
        if name.endswith(_LEGACY_REGISTRY_SUFFIX) and len(name) == 64 + len(_LEGACY_REGISTRY_SUFFIX):
            if name in consuming:
                continue
            try:
                record = json.loads((state_root / name).read_text(encoding="utf-8"))
            except OSError, UnicodeError, ValueError:
                continue
            target = record.get("path") if isinstance(record, dict) else None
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
