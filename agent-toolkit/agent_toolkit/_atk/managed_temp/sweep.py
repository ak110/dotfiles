"""一時root直下の期限切れの対象の自動掃引と、旧版が残した状態の個別回収。

掃引は照会・原稿表示を除き、`atk`の共通起動から呼ばれる。
日次掃引の終了時刻は状態rootの`.sweep/last-sweep`に記録する。
前回から1日未満でディスクの空きに余裕がある起動は、一覧も取らずに戻る。
"""

from __future__ import annotations

import contextlib
import datetime
import enum
import errno
import functools
import hashlib
import json
import os
import pathlib
import re
import secrets
import shutil
import stat
import subprocess
import typing

import psutil

from agent_toolkit._atk.managed_temp import creation, git_cleanup, paths, permissions, resources, trial_registry
from agent_toolkit._atk.managed_temp.cleanup_times import CleanupTimes, update_time
from agent_toolkit._atk.managed_temp.errors import ManagedTempError, ManagedTempPermissionError
from agent_toolkit._atk.managed_temp.removal import plugin_root_in_use, remove_tree
from agent_toolkit._atk.managed_temp.sweep_lock import persistent_lock_path, sweep_access
from agent_toolkit._common import (
    file_lock,
    plugin_root_leases,
    private_directory,
    process_identity,
    registry_index,
    session_activity,
)

_RECORD_NAME = ".sweep/last-sweep"
_PRESSURE_RECORD_NAME = ".sweep/last-pressure"
_PRESSURE_INTERVAL_NS = 300 * 1_000_000_000
_OLD_SCHEDULE_NAME = ".sweep/schedule"
"""対象ごとの予定表を持っていた版の記録。読まずに削除する。"""
_NANOSECONDS_PER_SECOND = 1_000_000_000
_SWEEP_INTERVAL_NS = 86_400 * _NANOSECONDS_PER_SECOND
"""掃引の間隔。使用中・ロック保持中・削除失敗の対象と旧版の状態も、次の掃引で調べ直す。"""
_DESCRIPTOR_WALK = os.scandir in os.supports_fd and os.open in os.supports_dir_fd
"""記述子を基点に相対名で走査できるか。Windowsは記述子による走査を提供しない。"""
_MIN_FREE_RATIO = 0.10
"""一時rootを含むFSの空きの下限（容量比）。

2026-11-12にmanaged-tempだけで容量の約16%（46GB/292GB）に達し、空きが約3%から同時実行中の測定で
短時間に尽きて`atk`の書込が失敗した。容量比にすれば、ディスクの大きさによらず同じ比率の余裕を残せる。
"""
MIN_FREE_RATIO_ENV = "AGENT_TOOLKIT_MANAGED_TEMP_MIN_FREE_RATIO"
"""空きの下限（容量比）を上書きする環境変数。

pytestが起動する子プロセスの`atk`は実ディスクの空きを見て回収を始めるため、同一プロセスの差し替えでは隔離できない。
試験基盤が`0`を設定して子へ継承させ、空きによる回収を止める。
"""
OWNER_FILE = ".owner-process"
"""作成プロセスの識別を記録するファイル名。長時間書き込まない実行中の領域を、最終更新の猶予だけでは使用中と区別できないため残す。"""
WORK_OWNER_FILE = ".work-dir-owner"
PYTEST_WORK_PREFIX = "pytest-verification-"
_RESERVED_PREFIXES = ("atk-output", "quality-experiment", "work-contract", "handoff")
_TOP_RECLAIMED = 5
_PRESSURE_GRACE_NS = 3600 * _NANOSECONDS_PER_SECOND
"""空きの不足で回収する際に残す、配下を含む最終更新からの猶予。

作成直後の領域は、実行中のコマンドが書き込む途中でもセッション登録や使用記録をまだ持たず、使用中と区別できない。
これを回収すると、空きが不足した起動と同時に動く別のコマンドの記録を消して失敗させる。
"""
_LEGACY_REGISTRY_SUFFIX = ".json"
_LEGACY_CLEANUP_LOCK_SUFFIX = ".json.cleanup.lock"


class SweepResult(typing.NamedTuple):
    deleted: list[pathlib.Path]
    """自動削除したパス。"""
    failed: tuple[tuple[pathlib.Path, str], ...]
    """再生成物や期限切れの対象の回収で対処を要する失敗とその理由。次の掃引で再試行する。"""
    pressure: SpacePressure | None = None
    """空きが下限を割った起動の回収結果。空きが下限以上の通常時はNone。"""
    permission_candidates: tuple[pathlib.Path, ...] = ()
    """期限前の圧力回収やパス不明の失敗と分けた、通常権限での権限不足候補。"""


class SpacePressure(typing.NamedTuple):
    total: int
    """一時rootを含むFSの容量（バイト）。"""
    free_before: int
    free_after: int
    reclaimed_bytes: int
    top_reclaimed: tuple[tuple[str, int], ...]
    """回収量の多い順の対象名とバイト数。作成者が回収しなかった大きな領域を振り返りで見つけるための記録。"""
    top_retained: tuple[tuple[str, int, str], ...] = ()

    @property
    def still_low(self) -> bool:
        return self.free_after < self.total * _min_free_ratio()


def _sweep_due(
    state_root: pathlib.Path, now_ns: int, *, record_name: str = _RECORD_NAME, interval_ns: int = _SWEEP_INTERVAL_NS
) -> bool:
    try:
        last_ns = int((state_root / record_name).read_text(encoding="ascii"))
    except OSError, ValueError:
        return True
    return not 0 <= now_ns - last_ns < interval_ns


def _save_sweep_time(state_root: pathlib.Path, now_ns: int, *, record_name: str = _RECORD_NAME) -> None:
    """掃引を終えた時刻を置き換える。書けない場合は次回の起動が掃引するだけなので、失敗を報告しない。"""
    record = state_root / record_name
    temporary = record.with_name(f".last-sweep-{secrets.token_hex(8)}.tmp")
    try:
        record.parent.mkdir(mode=private_directory.MODE, exist_ok=True)
        temporary.write_text(f"{now_ns}\n", encoding="ascii")
        os.replace(temporary, record)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)


def _disk_usage(path: pathlib.Path) -> typing.Any:
    return shutil.disk_usage(path)


def _allocated_bytes(metadata: os.stat_result) -> int:
    blocks = getattr(metadata, "st_blocks", None)
    return metadata.st_size if blocks is None else blocks * 512


def _tree_bytes(path: pathlib.Path) -> int:
    total = 0
    pending = [path]
    while pending:
        current = pending.pop()
        try:
            metadata = current.lstat()
            total += _allocated_bytes(metadata)
            if stat.S_ISDIR(metadata.st_mode) and not paths.is_link(metadata):
                with os.scandir(current) as children:
                    pending.extend(current / child.name for child in children)
        except OSError:
            continue
    return total


def _now_ns(now: datetime.datetime) -> int:
    reference = now if now.tzinfo is not None else now.astimezone()
    return int(reference.timestamp() * _NANOSECONDS_PER_SECOND)


def _registered_worktree(git_file: pathlib.Path, area: pathlib.Path) -> bool:
    return git_cleanup.registered_gitdir(git_file, area) is not None


def _inspect_tree(path: pathlib.Path, now_ns: int, times: CleanupTimes) -> tuple[int, bool, int]:
    """領域自身と配下の最終更新時刻（ナノ秒）と、登録済みworktreeの有無、実使用量を返す。リンクは辿らない。

    配下を含む最終更新を使うのは、中断後に再開した領域を古いと誤判定しないためである。
    記述子で辿れる環境では親の記述子からの相対名で走査し、連結長がPATH_MAXを超える木も調べる。
    """
    metadata = path.lstat()
    if _DESCRIPTOR_WALK:
        with permissions.directory(path) as opened:
            return _inspect_under(opened, metadata, path, path, now_ns, times)
    latest = times.activity(path, metadata, now_ns)
    size = _allocated_bytes(metadata)
    registered = False
    pending = [path]
    while pending:
        directory = pending.pop()
        try:
            scanned = os.scandir(directory)
        except FileNotFoundError:
            if directory == path:
                raise
            continue
        with scanned as children:
            for child in children:
                child_path = pathlib.Path(child.path)
                try:
                    metadata = child.stat(follow_symlinks=False)
                    is_directory = stat.S_ISDIR(metadata.st_mode) and not paths.is_link(metadata)
                    stamp = times.activity(child_path, metadata, now_ns) if is_directory else update_time(metadata, now_ns)
                except FileNotFoundError:
                    continue
                latest = max(latest, stamp)
                size += _allocated_bytes(metadata)
                if child.name == ".git" and stat.S_ISREG(metadata.st_mode):
                    registered |= _registered_worktree(child_path, path)
                if is_directory:
                    pending.append(child_path)
    return latest, registered, size


def _inspect_under(
    directory: int, metadata: os.stat_result, current: pathlib.Path, area: pathlib.Path, now_ns: int, times: CleanupTimes
) -> tuple[int, bool, int]:
    size = _allocated_bytes(metadata)
    registered = False
    with os.scandir(directory) as children:
        listed = list(children)
    latest = times.activity(current, metadata, now_ns, children=lambda: {entry.name: entry.inode() for entry in listed})
    for child in listed:
        child_path = current / child.name
        try:
            child_metadata = child.stat(follow_symlinks=False)
            if stat.S_ISDIR(child_metadata.st_mode) and not paths.is_link(child_metadata):
                with permissions.directory(
                    child.name, dir_fd=directory, expected=child_metadata, display_path=child_path
                ) as nested:
                    child_latest, child_registered, child_size = _inspect_under(
                        nested, child_metadata, child_path, area, now_ns, times
                    )
            else:
                child_latest = update_time(child_metadata, now_ns)
                child_registered = (
                    child.name == ".git" and stat.S_ISREG(child_metadata.st_mode) and _registered_worktree(child_path, area)
                )
                child_size = _allocated_bytes(child_metadata)
        except FileNotFoundError:
            continue
        latest = max(latest, child_latest)
        registered |= child_registered
        size += child_size
    return latest, registered, size


def _legacy_lock_path(state_root: pathlib.Path, path: pathlib.Path) -> pathlib.Path:
    """旧版が対象の回収中に保持するcleanupロックのパスを返す。"""
    return state_root / f"{hashlib.sha256(os.fsencode(path)).hexdigest()}{_LEGACY_CLEANUP_LOCK_SUFFIX}"


def _legacy_marker(area: pathlib.Path) -> dict[str, typing.Any] | None:
    """不在だけをNoneとする。読取不能なら削除に使う旧版のロックも特定できない。"""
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
    """競合時は待たずに偽を渡す。旧版の状態を個別に扱う場合は開けない対象も次回へ残す。"""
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


def _remove_legacy_area(state_root: pathlib.Path, area: pathlib.Path, marker: dict[str, typing.Any]) -> bool:
    """旧marker付きの領域を、旧版のcleanupロックを待たずに取れた場合だけ削除する。取れなければ偽を返す。"""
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


def _sweep_legacy_state(state_root: pathlib.Path) -> None:
    """旧版の登録簿・会話参照・cleanupロックのうち、対象が無くロックを取れたものだけを個別に回収する。

    旧版プロセスが解決に使う間は残すため、対象が実在する登録・参照と、消費途中状態を持つ登録は保持する。
    """
    for name in (
        (state_root / _OLD_SCHEDULE_NAME),
        (state_root / ".sweep-schedule"),
        (state_root.parent / ".managed-temp-sweep-gate"),
    ):
        name.unlink(missing_ok=True)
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
    for reference, target in _legacy_session_references(state_root, skip_unreadable=True):
        if os.path.lexists(target):
            continue
        lock = reference.with_suffix(".lock")
        with _try_lock(lock) as locked:
            if locked:
                reference.unlink(missing_ok=True)
        if locked:
            _unlink_released_lock(lock)


def _legacy_session_references(state_root: pathlib.Path, *, skip_unreadable: bool) -> typing.Iterator[tuple[pathlib.Path, str]]:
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


def _sweep_entries(temp_root: pathlib.Path, state_root: pathlib.Path) -> list[pathlib.Path]:
    children = sorted(temp_root.iterdir())
    try:
        separate = not temp_root.samefile(state_root)
    except FileNotFoundError:
        return children
    if separate:
        return children
    # Windowsでは一時領域も状態もLOCALAPPDATA配下に置く。旧参照・登録簿は割当先の有無で別途回収する。
    return [
        child
        for child in children
        if child.name not in {".sweep", ".sessions", ".sweep-schedule"}
        and not re.fullmatch(r"[0-9a-f]{64}\.json(?:\.cleanup\.lock|\.consuming-.+)?", child.name)
    ]


def _inspect_entry(child: pathlib.Path, metadata: os.stat_result, now_ns: int, times: CleanupTimes) -> tuple[int, bool, int]:
    if stat.S_ISDIR(metadata.st_mode):
        return _inspect_tree(child, now_ns, times)
    return update_time(metadata, now_ns), False, _allocated_bytes(metadata)


def _examine(
    state_root: pathlib.Path,
    child: pathlib.Path,
    metadata: os.stat_result,
    cutoff_ns: int,
    now_ns: int,
    protected_sessions: set[pathlib.Path],
    times: CleanupTimes,
    deleted_children: list[pathlib.Path],
    *,
    inspected: tuple[int, bool, int] | None = None,
    permission_candidates: list[pathlib.Path] | None = None,
) -> bool:
    """1件を調べ、削除した場合は真を返す。日次掃引ではworktreeの外の兄弟も期限で回収する。"""
    latest, has_git, _size = inspected if inspected is not None else _inspect_entry(child, metadata, now_ns, times)
    if latest >= cutoff_ns and not has_git:
        return False
    if _protected(child, metadata, protected_sessions):
        return False
    if has_git:
        # 登録worktree自身は木全体を保護し、包含する親では無関係な兄弟だけを期限判定する。
        with permissions.directory(child) if _DESCRIPTOR_WALK else contextlib.nullcontext():
            if _registered_worktree(child / ".git", child):
                return False
            for nested in child.iterdir():
                if nested.name == OWNER_FILE:
                    continue
                nested_metadata = nested.lstat()
                if paths.is_link(nested_metadata):
                    continue
                removed = _examine(
                    state_root, nested, nested_metadata, cutoff_ns, now_ns, protected_sessions, times, deleted_children
                )
                if removed:
                    deleted_children.append(nested)
        return False
    try:
        return _remove(state_root, child, metadata)
    except (OSError, ManagedTempError) as error:
        if permission_candidates is not None and _permission_denied(error):
            permission_candidates.append(child)
        raise


def _remove(state_root: pathlib.Path, child: pathlib.Path, metadata: os.stat_result) -> bool:
    if stat.S_ISDIR(metadata.st_mode):
        with permissions.directory(child, expected=metadata) if _DESCRIPTOR_WALK else contextlib.nullcontext():
            if resources.is_tagged_cache(child):
                observed = resources.process_references()
                if observed is None or any(reference.is_relative_to(child) for reference in observed):
                    return False
            marker = _legacy_marker(child)
        if marker is not None:
            return _remove_legacy_area(state_root, child, marker)
    remove_tree(child)
    return True


def owner_token(identity: process_identity.ProcessIdentity | None = None) -> str:
    if identity is None:
        return f"{os.getpid()} {process_identity.start_id(psutil.Process()) or ''}"
    return f"{identity.pid} {identity.start_id or ''}"


def owner_alive(token: str) -> bool:
    pid_text, _, saved_id = token.strip().partition(" ")
    try:
        pid = int(pid_text)
        if not 0 < pid <= 2**31 - 1:
            return True
        if saved_id:
            process_identity.ProcessIdentity.parse({"pid": pid, "create_time": 1.0, "start_id": saved_id})
        process = psutil.Process(pid)
        observed_id = process_identity.start_id(process) if saved_id else None
        return (
            process.is_running()
            and process.status() not in {psutil.STATUS_DEAD, psutil.STATUS_ZOMBIE}
            and (not saved_id or observed_id is None or observed_id == saved_id)
        )
    except psutil.NoSuchProcess:
        return False
    except ValueError, psutil.Error, OSError:
        return True


def pressure_reserved(name: str) -> bool:
    folded = name.casefold()
    return any(folded == prefix or folded.startswith(prefix + "-") for prefix in _RESERVED_PREFIXES)


def _marked_owner_alive(area: pathlib.Path, filename: str = OWNER_FILE) -> bool | None:
    marker = area / filename
    try:
        metadata = marker.lstat()
        if not stat.S_ISREG(metadata.st_mode) or paths.is_link(metadata):
            return True
        return owner_alive(marker.read_text(encoding="ascii"))
    except FileNotFoundError:
        return None
    except OSError, UnicodeError:
        return True


def has_live_owner(area: pathlib.Path) -> bool:
    if not area.is_dir():
        return False
    # 期限走査と同じ所有・同一性検証付きの権限回復を使い、保持時は元modeへ戻す。
    with permissions.directory(area) if _DESCRIPTOR_WALK else contextlib.nullcontext():
        candidates = [area]
        with os.scandir(area) as children:
            candidates.extend(area / entry.name for entry in children if entry.is_dir(follow_symlinks=False))
        for candidate in candidates:
            with permissions.directory(candidate) if _DESCRIPTOR_WALK else contextlib.nullcontext():
                if any(_marked_owner_alive(candidate, filename) for filename in (OWNER_FILE, WORK_OWNER_FILE)):
                    return True
    return False


def _protected(child: pathlib.Path, metadata: os.stat_result, sessions: set[pathlib.Path]) -> bool:
    return paths.is_link(metadata) or child in sessions or plugin_root_in_use(child) or has_live_owner(child)


def _min_free_ratio() -> float:
    """空きの下限（容量比）を返す。環境変数が不正な値なら容量の10%を使う。"""
    try:
        return float(os.environ.get(MIN_FREE_RATIO_ENV, _MIN_FREE_RATIO))
    except ValueError:
        return _MIN_FREE_RATIO


def _below_floor(temp_root: pathlib.Path) -> bool:
    try:
        usage = _disk_usage(temp_root)
    except OSError:
        return False
    return usage.free < usage.total * _min_free_ratio()


class _ReclaimScope(enum.Enum):
    EXPIRED = enum.auto()
    TAGGED_CACHE = enum.auto()
    CONTENTS = enum.auto()
    WORKTREE_CONTENTS = enum.auto()


class _PressureCandidate(typing.NamedTuple):
    latest: int
    path: pathlib.Path
    metadata: os.stat_result
    scope: _ReclaimScope
    size: int


def _recorded_sessions() -> dict[pathlib.Path, str]:
    return {creation.session_temp_path(path.stem): path.stem for path in session_activity.activity_directory().glob("*.json")}


def _clean_finished_work(
    area: pathlib.Path,
    *,
    has_git: bool,
    trials: frozenset[pathlib.Path],
    recorded_sessions: typing.Callable[[], dict[pathlib.Path, str]],
    references: typing.Callable[[], list[pathlib.Path] | None],
    failed: list[tuple[pathlib.Path, str]],
    now_ns: int,
    times: CleanupTimes,
    notes: list[str] | None = None,
) -> list[pathlib.Path]:
    if not area.name.startswith(f"{creation.SESSION_TEMP_PREFIX}-"):
        return []
    removed: list[pathlib.Path] = []

    def session_finished() -> bool:
        marked = _marked_owner_alive(area)
        if marked is not None:
            return not marked
        session_id = recorded_sessions().get(area)
        identity = session_activity.recorded_root_process(session_id) if session_id else None
        try:
            return identity is not None and not process_identity.ProcessIdentity.parse(identity.payload()).exists()
        except ValueError:
            return False

    def unused(target: pathlib.Path, metadata: os.stat_result) -> bool:
        observed = references()
        return (
            observed is not None
            and not any(reference.is_relative_to(target) for reference in observed)
            and paths.contained_target(target) == target
            and os.path.samestat(metadata, target.lstat())
            and not has_live_owner(area)
            and not has_live_owner(target)
            and not any(
                _marked_owner_alive(parent) for parent in target.parents if parent != area and parent.is_relative_to(area)
            )
        )

    if has_git and session_finished():
        for directory, children, files in area.walk():
            children[:] = [
                name
                for name in children
                if name not in {".git", "quality-experiment"}
                and not name.startswith("atk-output-")
                and not (directory / name).is_junction()
            ]
            if ".git" not in files:
                continue
            children.clear()
            try:
                marker = directory / ".git"
                # 登録した試行は所有と処分条件を持つ試行の判定だけで回収する。  # pyfltr: allow-comment
                if directory == area or directory in trials or paths.is_link(marker.lstat()):
                    continue
                metadata = directory.lstat()
                if (gitdir := git_cleanup.registered_gitdir(marker, area)) is None or not unused(directory, metadata):
                    continue

                def still_unused(
                    target: pathlib.Path = directory,
                    expected: os.stat_result = metadata,
                    expected_gitdir: pathlib.Path = gitdir,
                ) -> bool:
                    return (
                        session_finished()
                        and unused(target, expected)
                        and (git_cleanup.registered_gitdir(target / ".git", area) == expected_gitdir)
                    )

                if git_cleanup.remove(directory, gitdir, still_unused):
                    removed.append(directory)
                elif notes is not None:
                    notes.append(f"{directory.name}: 変更・固有コミットまたはロックを持つ登録済みworktree")
            except subprocess.CalledProcessError as error:
                failed.append((directory, error.stderr.strip() if error.stderr else str(error)))
            except (OSError, ManagedTempError, subprocess.TimeoutExpired) as error:
                failed.append((directory, str(error)))

    for verification in area.glob(f"{PYTEST_WORK_PREFIX}*"):
        try:
            metadata = verification.lstat()
            if paths.is_link(metadata) or not stat.S_ISDIR(metadata.st_mode) or _marked_owner_alive(verification) is not False:
                continue
            _latest, registered, _size = _inspect_tree(verification, now_ns, times)
            if not registered and unused(verification, metadata) and _marked_owner_alive(verification) is False:
                remove_tree(verification)
                removed.append(verification)
        except (OSError, ManagedTempError) as error:
            if os.path.lexists(verification):
                failed.append((verification, _failure_reason(error, verification)))

    work_notes = notes if notes is not None else []
    for work in area.iterdir() if notes is not None else ():
        try:
            metadata = work.lstat()
            if (
                pressure_reserved(work.name)
                or paths.is_link(metadata)
                or not stat.S_ISDIR(metadata.st_mode)
                or _marked_owner_alive(work, WORK_OWNER_FILE) is not False
            ):
                continue
            if hasattr(os, "geteuid") and metadata.st_uid != os.geteuid():
                continue
            _latest, registered, _size = _inspect_tree(work, now_ns, times)
            if registered:
                work_notes.append(f"{work.name}: 登録済みworktreeを含む")
                continue
            if unused(work, metadata) and _marked_owner_alive(work, WORK_OWNER_FILE) is False:
                remove_tree(work)
                removed.append(work)
            else:
                work_notes.append(f"{work.name}: 使用中のプロセスが参照している")
        except (OSError, ManagedTempError) as error:
            if os.path.lexists(work):
                failed.append((work, _failure_reason(error, work)))
    return removed


def _clean_regenerable(
    area: pathlib.Path,
    references: typing.Callable[[], list[pathlib.Path] | None],
    failed: list[tuple[pathlib.Path, str]],
    last_use_ns: int | None,
    times: CleanupTimes,
    now_ns: int,
) -> list[pathlib.Path]:
    cleaned = resources.cleanup_regenerable(
        area,
        references=references,
        observe_parent=(
            functools.partial(times.observe_parent, last_use_ns=last_use_ns, now_ns=now_ns) if last_use_ns is not None else None
        ),
    )
    failed.extend((pathlib.Path(row["path"]), row["reason"]) for row in cleaned["retained"] if row.get("failed"))
    resources.log_retained(cleaned["retained"])
    return [pathlib.Path(path) for path in cleaned["removed"]]


def _reclaim_space(
    state_root: pathlib.Path,
    temp_root: pathlib.Path,
    now_ns: int,
    protected_sessions: set[pathlib.Path],
    deleted: list[pathlib.Path],
    failed: list[tuple[pathlib.Path, str]],
    *,
    cutoff_ns: int,
    after_daily_sweep: bool,
    caches_only: bool,
    times: CleanupTimes,
    trials: frozenset[pathlib.Path] | None,
) -> SpacePressure | None:
    try:
        usage = _disk_usage(temp_root)
    except OSError:
        return None
    floor = usage.total * _min_free_ratio()
    if usage.free >= floor:
        return None
    # 失敗や中断でも次の起動による即時の全走査を避ける。
    _save_sweep_time(state_root, now_ns, record_name=_PRESSURE_RECORD_NAME)
    try:
        legacy_sessions = {pathlib.Path(target) for _, target in _legacy_session_references(state_root, skip_unreadable=False)}
    except OSError as error:
        failed.append((pathlib.Path(error.filename or state_root / ".sessions"), _failure_reason(error)))
        legacy_sessions = None
    references = functools.cache(resources.process_references)
    recorded_sessions = functools.cache(_recorded_sessions)
    retained: dict[pathlib.Path, tuple[int, str]] = {}

    def candidate(child: pathlib.Path) -> _PressureCandidate | None:
        metadata = child.lstat()
        if _protected(child, metadata, protected_sessions):
            return None
        directory = stat.S_ISDIR(metadata.st_mode)
        with permissions.directory(child, expected=metadata) if directory and _DESCRIPTOR_WALK else contextlib.nullcontext():
            session = (
                legacy_sessions is None
                or child in legacy_sessions
                or (
                    directory
                    and (
                        child.name.startswith(f"{creation.SESSION_TEMP_PREFIX}-")
                        or isinstance((_legacy_marker(child) or {}).get("session_id"), str)
                    )
                )
            )
            if session and after_daily_sweep:
                return None
            latest, has_git, size = _inspect_entry(child, metadata, now_ns, times)
            if latest >= now_ns - _PRESSURE_GRACE_NS:
                retained[child] = (size, "直前の更新からの猶予")
                return None
            if has_git:
                if not session or caches_only:
                    return None
                scope = _ReclaimScope.WORKTREE_CONTENTS
            elif not caches_only and latest < cutoff_ns:
                scope = _ReclaimScope.EXPIRED
            elif (
                directory
                and not session
                and (resources.is_tagged_cache(child) or plugin_root_leases.completed_plugin_copy(child) is not None)
            ):
                if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
                    return None
                scope = _ReclaimScope.TAGGED_CACHE
            elif directory:
                scope = _ReclaimScope.CONTENTS
            else:
                return None
        return _PressureCandidate(latest, child, metadata, scope, size)

    candidates: list[_PressureCandidate] = []
    for child in _sweep_entries(temp_root, state_root):
        try:
            if (item := candidate(child)) is not None:
                candidates.append(item)
        except FileNotFoundError:
            continue
        except (OSError, ManagedTempError) as error:
            failed.append((child, _failure_reason(error, child)))
    candidates.sort(key=lambda item: (item.latest, item.path.name))
    sizes: list[tuple[str, int]] = []
    free = usage.free
    for latest, child, metadata, scope, size in candidates:
        if free >= floor:
            break
        contents_only = scope in {_ReclaimScope.CONTENTS, _ReclaimScope.WORKTREE_CONTENTS}
        try:
            if contents_only and (after_daily_sweep or not stat.S_ISDIR(metadata.st_mode)):
                continue

            current = candidate(child)
            if (
                current is None
                or not os.path.samestat(metadata, current.metadata)
                or (current.latest, current.scope) != (latest, scope)
            ):
                continue
            if contents_only:
                notes: list[str] = []
                removed = (
                    _clean_finished_work(
                        child,
                        has_git=scope == _ReclaimScope.WORKTREE_CONTENTS and trials is not None,
                        trials=trials or frozenset(),
                        recorded_sessions=recorded_sessions,
                        references=references,
                        failed=failed,
                        now_ns=now_ns,
                        times=times,
                        notes=notes,
                    )
                    if not caches_only
                    else []
                )
                if scope == _ReclaimScope.CONTENTS:
                    removed.extend(_clean_regenerable(child, references, failed, latest, times, now_ns))
                left = _tree_bytes(child) if removed or notes else size
                if left:
                    retained[child] = (left, "、".join(notes) or "期限内で、回収できる作業用ディレクトリや再生成物がない")
                if not removed:
                    continue
                deleted.extend(removed)
                size = max(0, size - left)
            else:
                if not _remove(state_root, child, current.metadata):
                    continue
                deleted.append(child)
        except (OSError, ManagedTempError) as error:
            if os.path.lexists(child):
                failed.append((child, _failure_reason(error, child)))
                retained[child] = (size, "回収処理が失敗した")
            continue
        sizes.append((child.name, size))
        try:
            free = _disk_usage(temp_root).free
        except OSError:
            free = usage.free + sum(size for _name, size in sizes)
    sizes.sort(key=lambda item: item[1], reverse=True)
    remaining: list[tuple[str, int, str]] = []
    if free < floor:
        remaining = [(path.name, size, reason) for path, (size, reason) in retained.items() if os.path.lexists(path)]
        remaining.sort(key=lambda item: (-item[1], item[0]))
    return SpacePressure(
        usage.total,
        usage.free,
        free,
        sum(size for _name, size in sizes),
        tuple(sizes[:_TOP_RECLAIMED]),
        tuple(remaining[:_TOP_RECLAIMED]),
    )


def _failure_reason(error: OSError | ManagedTempError, target: pathlib.Path | None = None) -> str:
    """失敗理由を文字列で返す形式を保ち、回復操作を持つ例外の案内も受信側へ渡す。"""
    if isinstance(error, ManagedTempError):
        reason = f"{error}。次の操作: {error.next_action}"
    else:
        reason = str(error)
        if error.filename and pathlib.Path(error.filename).is_absolute():
            target = pathlib.Path(error.filename)
    if target is not None and _permission_denied(error):
        try:
            metadata = target.lstat()
        except OSError:
            return reason
        return f"{reason} (uid={metadata.st_uid}, gid={metadata.st_gid})"
    return reason


def _permission_denied(error: OSError | ManagedTempError) -> bool:
    return isinstance(error, ManagedTempPermissionError) or (
        isinstance(error, OSError)
        and (error.errno in {errno.EACCES, errno.EPERM} or getattr(error, "winerror", None) in {5, 1314})
    )


def automatic_sweep_status(now: datetime.datetime) -> tuple[bool, bool]:
    state_root = paths.state_root_path()
    now_ns = _now_ns(now)
    temp_root = paths.temp_root_path()
    if not temp_root.exists() and not state_root.exists():
        return False, False
    low = _below_floor(temp_root)
    daily = _sweep_due(state_root, now_ns)
    pressure = low and _sweep_due(state_root, now_ns, record_name=_PRESSURE_RECORD_NAME, interval_ns=_PRESSURE_INTERVAL_NS)
    return daily or pressure, low


@plugin_root_leases.reuse_process_observation()
def sweep_managed_temp(
    *,
    now: datetime.datetime,
    max_age_days: int = paths.MAX_AGE_DAYS,
    force: bool = False,
    retry_trials: typing.Callable[[pathlib.Path], list[pathlib.Path]] | None = None,
) -> SweepResult:
    """一時root直下で配下を含む最終更新から`max_age_days`を超えた対象を削除し、削除結果と失敗を返す。

    通常ファイルも同じ期限の対象とする。外部gitdirと逆参照が一致する登録済みworktree、
    使用中の保持配布物、リンクは削除しない。旧版のmarkerを持つ領域は旧版のcleanupロックを取れた場合だけ削除する。
    一時rootを指定しない場合に使う場所は`atk`だけが作成する場所であり、所有の検証なしに回収しても
    ユーザーのディレクトリを巻き込まない（2026年10月2日のユーザーの判断）。
    """
    now_ns = _now_ns(now)
    cutoff_ns = now_ns - max_age_days * 86_400 * _NANOSECONDS_PER_SECOND
    try:
        temp_root = paths.temp_root()
        state_root = paths.state_root(create=False)
    except ManagedTempError as error:
        return SweepResult([], ((paths.temp_root_path(), _failure_reason(error)),))
    if not force and not _sweep_due(state_root, now_ns) and not _below_floor(temp_root):
        return SweepResult([], ())
    try:
        with sweep_access(temp_root, state_root) as locked:
            if not locked:
                return SweepResult([], ())
            caches_only = not persistent_lock_path(state_root).is_file()
            return _sweep_locked(
                temp_root,
                state_root,
                now_ns,
                cutoff_ns,
                daily=not caches_only and (force or _sweep_due(state_root, now_ns)),
                caches_only=caches_only,
                retry_trials=retry_trials,
            )
    except OSError as error:
        return SweepResult([], ((pathlib.Path(error.filename or state_root), _failure_reason(error)),))


def _sweep_locked(
    temp_root: pathlib.Path,
    state_root: pathlib.Path,
    now_ns: int,
    cutoff_ns: int,
    *,
    daily: bool,
    caches_only: bool,
    retry_trials: typing.Callable[[pathlib.Path], list[pathlib.Path]] | None = None,
) -> SweepResult:
    pressure_due = _sweep_due(state_root, now_ns, record_name=_PRESSURE_RECORD_NAME, interval_ns=_PRESSURE_INTERVAL_NS)
    if not daily and not pressure_due:
        return SweepResult([], ())
    times = CleanupTimes(state_root, cutoff_ns)
    if daily or (pressure_due and not caches_only and _below_floor(temp_root)):
        with contextlib.suppress(OSError):
            plugin_root_leases.sweep_plugin_root_records()
    protected_sessions = {
        area
        for identifier in registry_index.pending_session_ids()
        if (area := creation.find_session_temp(identifier)) is not None
    }
    deleted: list[pathlib.Path] = []
    failed: list[tuple[pathlib.Path, str]] = []
    permission_candidates: list[pathlib.Path] = []
    trials = trial_registry.sweep_trials(state_root, retry_trials, deleted, failed)
    if daily:
        _daily_sweep(
            temp_root, state_root, now_ns, cutoff_ns, protected_sessions, times, deleted, failed, permission_candidates, trials
        )
    pressure = None
    if pressure_due:
        pressure = _reclaim_space(
            state_root,
            temp_root,
            now_ns,
            protected_sessions,
            deleted,
            failed,
            cutoff_ns=cutoff_ns,
            after_daily_sweep=daily,
            caches_only=caches_only,
            times=times,
            trials=trials,
        )
    if failed and deleted:
        # 再生成物の回収に失敗しても、続く期限・空き容量の掃引で親ごと回収できれば対処は不要。
        removed = set(deleted)
        failed = [(path, reason) for path, reason in failed if path not in removed and removed.isdisjoint(path.parents)]
    if daily:
        with contextlib.suppress(OSError):
            _sweep_legacy_state(state_root)
        _save_sweep_time(state_root, now_ns)
    still_failed = {path for path, _reason in failed}
    candidates = tuple(path for path in permission_candidates if path in still_failed)
    return SweepResult(deleted, tuple(failed), pressure, candidates)


def _daily_sweep(
    temp_root: pathlib.Path,
    state_root: pathlib.Path,
    now_ns: int,
    cutoff_ns: int,
    protected_sessions: set[pathlib.Path],
    times: CleanupTimes,
    deleted: list[pathlib.Path],
    failed: list[tuple[pathlib.Path, str]],
    permission_candidates: list[pathlib.Path],
    trials: frozenset[pathlib.Path] | None,
) -> None:
    references = functools.cache(resources.process_references)
    recorded_sessions = functools.cache(_recorded_sessions)
    for child in _sweep_entries(temp_root, state_root):
        try:
            metadata = child.lstat()
        except FileNotFoundError:
            continue
        if child in protected_sessions or paths.is_link(metadata):
            continue
        latest = None
        try:
            inspected = _inspect_entry(child, metadata, now_ns, times)
            latest, has_git, _size = inspected
            if (
                child.name.startswith(f"{creation.SESSION_TEMP_PREFIX}-")
                and stat.S_ISDIR(metadata.st_mode)
                and latest < now_ns - _PRESSURE_GRACE_NS
                and not _protected(child, metadata, protected_sessions)
            ):
                deleted.extend(
                    _clean_finished_work(
                        child,
                        has_git=has_git and trials is not None,
                        trials=trials or frozenset(),
                        recorded_sessions=recorded_sessions,
                        references=references,
                        failed=failed,
                        now_ns=now_ns,
                        times=times,
                    )
                )
            if _examine(
                state_root,
                child,
                metadata,
                cutoff_ns,
                now_ns,
                protected_sessions,
                times,
                deleted,
                inspected=inspected,
                permission_candidates=permission_candidates,
            ):
                deleted.append(child)
                continue
        except (OSError, ManagedTempError) as error:
            if os.path.lexists(child):
                failed.append((child, _failure_reason(error, child)))
        # 全体の走査・削除が失敗しても、別に確認できる未使用キャッシュは回収する。
        try:
            if child.is_dir() and not _protected(child, child.lstat(), protected_sessions):
                deleted.extend(_clean_regenerable(child, references, failed, latest, times, now_ns))
        except (OSError, ManagedTempError) as error:
            if os.path.lexists(child):
                failed.append((child, _failure_reason(error, child)))
