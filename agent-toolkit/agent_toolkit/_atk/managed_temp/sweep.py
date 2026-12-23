"""一時root直下の期限切れの対象の自動掃引と、旧形式で保存した状態の個別回収。

掃引は照会・原稿表示を除き、`atk`の共通起動から呼ばれる。
日次掃引の終了時刻は状態rootの`.sweep/last-sweep`に記録する。
前回から1日未満でディスクの空きに余裕がある起動は、一覧も取らずに戻る。
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import enum
import errno
import functools
import os
import pathlib
import re
import shutil
import stat
import subprocess
import typing

lazy import psutil

from agent_toolkit._atk.managed_temp import (
    creation,
    git_cleanup,
    legacy_state,
    paths,
    permissions,
    resources,
    review_timings,
    trial_registry,
)
from agent_toolkit._atk.managed_temp import finished_sessions as _finished
from agent_toolkit._atk.managed_temp.cleanup_times import CleanupTimes, update_time
from agent_toolkit._atk.managed_temp.errors import ManagedTempError, ManagedTempPermissionError
from agent_toolkit._atk.managed_temp.ownership import OWNER_FILE as OWNER_FILE
from agent_toolkit._atk.managed_temp.ownership import WORK_OWNER_FILE as WORK_OWNER_FILE
from agent_toolkit._atk.managed_temp.ownership import marked_owner_alive as _marked_owner_alive
from agent_toolkit._atk.managed_temp.ownership import owner_alive as owner_alive
from agent_toolkit._atk.managed_temp.ownership import owner_token as owner_token
from agent_toolkit._atk.managed_temp.removal import PLUGIN_ROOT_PREFIX, plugin_root_in_use, remove_tree
from agent_toolkit._atk.managed_temp.sweep_lock import persistent_lock_path, sweep_access
from agent_toolkit._common import (
    atomic_file,
    plugin_root_leases,
    private_directory,
    registry_index,
    session_activity,
    session_review_storage,
)
lazy from agent_toolkit._common import service_processes

_RECORD_NAME = ".sweep/last-sweep"
_PRESSURE_RECORD_NAME = ".sweep/last-pressure"
_PRESSURE_INTERVAL_NS = 300 * 1_000_000_000
"""対象ごとの対象ごとの掃引予定を保存していた方式の記録。読まずに削除する。"""
_NANOSECONDS_PER_SECOND = 1_000_000_000
_SWEEP_INTERVAL_NS = 86_400 * _NANOSECONDS_PER_SECOND
"""掃引の間隔。使用中・ロック保持中・削除失敗の対象と旧形式の状態も、次の掃引で調べ直す。"""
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
PYTEST_WORK_PREFIX = "pytest-verification-"
_RESERVED_PREFIXES = ("atk-output", "quality-experiment", "work-contract", "handoff")
_TOP_RECLAIMED = 5
_EARLY_RECLAIM_GRACE_NS = 3600 * _NANOSECONDS_PER_SECOND
"""有効期限より前に回収する際に残す、配下を含む最終更新からの猶予。  pyfltr: allow-comment

作成直後の領域は、実行中のコマンドが書き込む途中でもセッション登録や使用記録をまだ持たず、使用中と区別できない。
これを回収すると、空きが不足した起動と同時に動く別のコマンドの記録を消して失敗させる。
"""


class SweepResult(typing.NamedTuple):
    deleted: list[pathlib.Path]
    """自動削除したパス。"""
    failed: tuple[tuple[pathlib.Path, str], ...]
    """再生成物や期限切れの対象の回収で対処を要する失敗とその理由。次の掃引で再試行する。"""
    pressure: SpacePressure | None = None
    """空きが下限を割った起動の回収結果。空きが下限以上の通常時はNone。"""
    permission_candidates: tuple[pathlib.Path, ...] = ()
    """期限前の圧力回収やパス不明の失敗と分けた、通常権限での権限不足候補。"""

    path_limited: tuple[tuple[pathlib.Path, str], ...] = ()
    """安全に回収できないパス長上限での保持。権限障害や手動再実行とは区別する。 pyfltr: allow-comment"""


@dataclasses.dataclass
class _SweepIssues:
    failed: list[tuple[pathlib.Path, str]] = dataclasses.field(default_factory=list)
    path_limited: list[tuple[pathlib.Path, str]] = dataclasses.field(default_factory=list)

    def record(self, target: pathlib.Path, error: OSError | ManagedTempError, *, reason: str | None = None) -> None:
        issues = self.path_limited if resources.path_length_limited(error) else self.failed
        issues.append((target, _failure_reason(error, target) if reason is None else reason))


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
    with contextlib.suppress(OSError):
        record.parent.mkdir(mode=private_directory.MODE, exist_ok=True)
        atomic_file.atomic_write(record, f"{now_ns}\n")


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
    管理サービスの領域の更新は数えない。接続も作業もないサービスも負荷の記録を書き続け、領域が期限に達しなくなる。
    pyfltr: allow-comment
    記述子で辿れる環境では親の記述子からの相対名で走査し、連結長がPATH_MAXを超える木も調べる。
    """
    metadata = path.lstat()
    if _DESCRIPTOR_WALK:
        with permissions.directory(path) as opened:
            try:
                return _inspect_under(opened, metadata, path, path, now_ns, times)
            except RecursionError as error:
                raise ManagedTempError(
                    f"ディレクトリが深すぎて調べられない: {path}", next_action="不要なら`rm -r`で消す"
                ) from error
    latest = times.activity(path, metadata, now_ns)
    size = _allocated_bytes(metadata)
    registered = False
    pending = [(path, True)]
    while pending:
        directory, counted = pending.pop()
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
                service = is_directory and times.observe_services(child_path)
                if counted and not service:
                    latest = max(latest, stamp)
                size += _allocated_bytes(metadata)
                if child.name == ".git" and stat.S_ISREG(metadata.st_mode):
                    registered |= _registered_worktree(child_path, path)
                if is_directory:
                    pending.append((child_path, counted and not service))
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
        if not times.observe_services(child_path):
            latest = max(latest, child_latest)
        registered |= child_registered
        size += child_size
    return latest, registered, size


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
    own_owner: bool = True,
) -> bool:
    """1件を調べ、削除した場合は真を返す。日次掃引ではworktreeの外の兄弟も期限で回収する。"""
    latest, has_git, _size = inspected if inspected is not None else _inspect_entry(child, metadata, now_ns, times)
    if latest >= cutoff_ns and not has_git:
        return False
    if _protected(child, metadata, protected_sessions, own_owner=own_owner):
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
        return _remove(state_root, child, metadata, times)
    except (OSError, ManagedTempError) as error:
        if permission_candidates is not None and _permission_denied(error):
            permission_candidates.append(child)
        raise


def _stop_services(child: pathlib.Path, times: CleanupTimes) -> None:
    """消す領域を保存先にする管理サービスと転送側を止める。止められなければ領域を残す。  pyfltr: allow-comment"""
    for services in sorted(times.services):
        if not services.is_relative_to(child):
            continue
        try:
            service_processes.stop(services.parent.parent)
        except (RuntimeError, psutil.Error) as error:
            raise ManagedTempError(
                f"{child}を保存先にする管理サービスを止められないため回収しない: {error}",
                next_action="示したプロセスを終了する。次の掃引でも再試行する",
            ) from error


def _remove(state_root: pathlib.Path, child: pathlib.Path, metadata: os.stat_result, times: CleanupTimes) -> bool:
    if stat.S_ISDIR(metadata.st_mode):
        with permissions.directory(child, expected=metadata) if _DESCRIPTOR_WALK else contextlib.nullcontext() as opened:
            if resources.is_tagged_cache(child if opened is None else pathlib.Path(), dir_fd=opened):
                observed = resources.process_references()
                if observed is None or any(reference.is_relative_to(child) for reference in observed):
                    return False
            marker = legacy_state.legacy_marker(child)
        _stop_services(child, times)
        if marker is not None:
            return legacy_state.remove_legacy_area(state_root, child, marker)
    remove_tree(child)
    return True


def pressure_reserved(name: str) -> bool:
    folded = name.casefold()
    return any(folded == prefix or folded.startswith(prefix + "-") for prefix in _RESERVED_PREFIXES)


def has_live_owner(area: pathlib.Path, *, own_owner: bool = True) -> bool:
    """領域と直下のディレクトリに生存する所有の印があれば真を返す。

    `own_owner`が偽なら領域自身の`.owner-process`を見ない（登録簿で会話の終了を確かめた領域）。
    pyfltr: allow-comment
    """
    if not area.is_dir():
        return False
    # 期限走査と同じ所有・同一性検証付きの権限回復を使い、保持時は元modeへ戻す。
    with permissions.directory(area) if _DESCRIPTOR_WALK else contextlib.nullcontext():
        candidates = [area]
        with os.scandir(area) as children:
            candidates.extend(area / entry.name for entry in children if entry.is_dir(follow_symlinks=False))
        for candidate in candidates:
            filenames = (OWNER_FILE, WORK_OWNER_FILE) if own_owner or candidate != area else (WORK_OWNER_FILE,)
            with permissions.directory(candidate) if _DESCRIPTOR_WALK else contextlib.nullcontext():
                if any(_marked_owner_alive(candidate, filename) for filename in filenames):
                    return True
    return False


def _protected(child: pathlib.Path, metadata: os.stat_result, sessions: set[pathlib.Path], *, own_owner: bool = True) -> bool:
    return (
        paths.is_link(metadata) or child in sessions or plugin_root_in_use(child) or has_live_owner(child, own_owner=own_owner)
    )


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
    registered_sessions: typing.Callable[[], dict[pathlib.Path, str]],
    references: typing.Callable[[], list[pathlib.Path] | None],
    issues: _SweepIssues,
    now_ns: int,
    times: CleanupTimes,
    notes: list[str] | None = None,
) -> list[pathlib.Path]:
    if not area.name.startswith(f"{creation.SESSION_TEMP_PREFIX}-"):
        return []
    removed: list[pathlib.Path] = []

    def session_finished() -> bool:
        return _finished.session_finished(area, recorded_sessions, registered_sessions)[0]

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
                issues.failed.append((directory, error.stderr.strip() if error.stderr else str(error)))
            except subprocess.TimeoutExpired as error:
                issues.failed.append((directory, str(error)))
            except (OSError, ManagedTempError) as error:
                issues.record(directory, error, reason=str(error))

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
            if resources.path_length_limited(error) or os.path.lexists(verification):
                issues.record(verification, error)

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
            if resources.path_length_limited(error) or os.path.lexists(work):
                issues.record(work, error)
    return removed


def _clean_regenerable(
    area: pathlib.Path,
    references: typing.Callable[[], list[pathlib.Path] | None],
    issues: _SweepIssues,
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
    for row in cleaned["retained"]:
        if row.get("failed"):
            issues.failed.append((pathlib.Path(row["path"]), row["reason"]))
        elif row.get("path_limited"):
            issues.path_limited.append((pathlib.Path(row["path"]), row["reason"]))
    resources.log_retained(cleaned["retained"])
    return [pathlib.Path(path) for path in cleaned["removed"]]


def _reclaim_space(
    state_root: pathlib.Path,
    temp_root: pathlib.Path,
    now_ns: int,
    protected_sessions: set[pathlib.Path],
    deleted: list[pathlib.Path],
    issues: _SweepIssues,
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
        references = legacy_state.legacy_session_references(state_root, skip_unreadable=False)
        legacy_sessions = {pathlib.Path(target) for _, target in references}
    except OSError as error:
        issues.record(pathlib.Path(error.filename or state_root / ".sessions"), error)
        legacy_sessions = None
    references = functools.cache(resources.process_references)
    recorded_sessions = functools.cache(_recorded_sessions)
    registered_sessions = functools.cache(_finished.registered_sessions)
    finished_sessions = _finished.FinishedSessions(recorded_sessions)
    automated_cutoff_ns = max(cutoff_ns, now_ns - paths.AUTOMATED_SESSION_MAX_AGE_SECONDS * _NANOSECONDS_PER_SECOND)
    retained: dict[pathlib.Path, tuple[int, str]] = {}

    def candidate(child: pathlib.Path) -> _PressureCandidate | None:
        metadata = child.lstat()
        if paths.is_link(metadata) or child in protected_sessions or plugin_root_in_use(child):
            return None
        directory = stat.S_ISDIR(metadata.st_mode)
        automated_early = False
        by_registry = False
        if (
            directory
            and not caches_only
            and not (after_daily_sweep and child.name.startswith(f"{creation.SESSION_TEMP_PREFIX}-"))
            and child.name.startswith((f"{creation.SESSION_TEMP_PREFIX}-", "work-contract-", "review-batch-"))
        ):
            automated_early, by_registry = finished_sessions.automated_reclaimable(child, temp_root)
        if has_live_owner(child, own_owner=not by_registry):
            return None
        with (
            permissions.directory(child, expected=metadata)
            if directory and _DESCRIPTOR_WALK
            else contextlib.nullcontext() as opened
        ):
            session = (
                legacy_sessions is None
                or child in legacy_sessions
                or (
                    directory
                    and (
                        child.name.startswith(f"{creation.SESSION_TEMP_PREFIX}-")
                        or isinstance((legacy_state.legacy_marker(child) or {}).get("session_id"), str)
                    )
                )
            )
            if session and after_daily_sweep:
                return None
            latest, has_git, size = _inspect_entry(child, metadata, now_ns, times)
            if latest >= now_ns - _EARLY_RECLAIM_GRACE_NS:
                retained[child] = (size, "直前の更新からの猶予")
                return None
            if has_git:
                if not session or caches_only:
                    return None
                scope = _ReclaimScope.WORKTREE_CONTENTS
            elif not caches_only and (latest < cutoff_ns or (automated_early and latest < automated_cutoff_ns)):
                scope = _ReclaimScope.EXPIRED
            elif (
                directory
                and not session
                and (
                    resources.is_tagged_cache(child if opened is None else pathlib.Path(), dir_fd=opened)
                    or plugin_root_leases.completed_plugin_copy(child) is not None
                )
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
            issues.record(child, error)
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

            # 候補は先行する回収の間に再開され得るため、回収の直前に実体・最終利用・用途を調べ直す。  pyfltr: allow-comment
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
                        registered_sessions=registered_sessions,
                        references=references,
                        issues=issues,
                        now_ns=now_ns,
                        times=times,
                        notes=notes,
                    )
                    if not caches_only
                    else []
                )
                if scope == _ReclaimScope.CONTENTS:
                    removed.extend(_clean_regenerable(child, references, issues, latest, times, now_ns))
                left = _tree_bytes(child) if removed or notes else size
                if left:
                    retained[child] = (left, "、".join(notes) or "期限内で、回収できる作業用ディレクトリや再生成物がない")
                if not removed:
                    continue
                deleted.extend(removed)
                size = max(0, size - left)
            else:
                if not _remove(state_root, child, current.metadata, times):
                    continue
                deleted.append(child)
        except (OSError, ManagedTempError) as error:
            if resources.path_length_limited(error) or os.path.lexists(child):
                issues.record(child, error)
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
    使用中の保持配布物、リンクは削除しない。旧形式のmarkerを持つ領域は旧形式のcleanupロックを取れた場合だけ削除する。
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
        issues = _SweepIssues()
        issues.record(pathlib.Path(error.filename or state_root), error)
        return SweepResult([], tuple(issues.failed), path_limited=tuple(issues.path_limited))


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
        review_timings.retain_pending()
        with contextlib.suppress(OSError):
            plugin_root_leases.sweep_plugin_root_records()
    protected_sessions = {
        area
        for identifier in registry_index.pending_conversations()
        if (area := creation.find_session_temp(identifier)) is not None
    }
    protected_sessions.update(_review_preparations(temp_root))
    deleted: list[pathlib.Path] = []
    issues = _SweepIssues()
    permission_candidates: list[pathlib.Path] = []
    trials = trial_registry.sweep_trials(state_root, retry_trials, deleted, issues.failed)
    if daily:
        _daily_sweep(
            temp_root, state_root, now_ns, cutoff_ns, protected_sessions, times, deleted, issues, permission_candidates, trials
        )
    pressure = None
    if pressure_due:
        pressure = _reclaim_space(
            state_root,
            temp_root,
            now_ns,
            protected_sessions,
            deleted,
            issues,
            cutoff_ns=cutoff_ns,
            after_daily_sweep=daily,
            caches_only=caches_only,
            times=times,
            trials=trials,
        )
    # 続く掃引で親ごと回収できれば対処は不要。  # pyfltr: allow-comment
    removed = set(deleted)
    failed = tuple((path, reason) for path, reason in issues.failed if path not in removed and removed.isdisjoint(path.parents))
    path_limited = tuple(
        (path, reason) for path, reason in issues.path_limited if path not in removed and removed.isdisjoint(path.parents)
    )
    if daily:
        with contextlib.suppress(OSError):
            legacy_state.sweep_legacy_state(state_root)
        if retry_trials is not None and trials is not None:
            _save_sweep_time(state_root, now_ns)
    still_failed = {path for path, _reason in failed}
    candidates = tuple(path for path in permission_candidates if path in still_failed)
    return SweepResult(deleted, failed, pressure, candidates, path_limited)


def _review_preparations(temp_root: pathlib.Path) -> set[pathlib.Path]:
    protected: set[pathlib.Path] = set()
    for record in (session_review_storage.directory() / "runs").glob("*.json"):
        try:
            batch = session_review_storage.read(record)
        except OSError, ValueError:
            continue
        items = batch.get("prepared")
        if batch.get("status") not in ("running", "usage-limit-paused") or not isinstance(items, list):
            continue
        for prepared in items:
            if not isinstance(prepared, dict) or not isinstance(value := prepared.get("work_dir"), str):
                continue
            path = pathlib.Path(value)
            if path.parent == temp_root and path.name.startswith("review-batch-"):
                protected.add(path)
            elif path.parent.parent == temp_root and path.name.startswith("session-review-"):
                protected.add(path.parent)
    return protected


def _daily_sweep(
    temp_root: pathlib.Path,
    state_root: pathlib.Path,
    now_ns: int,
    cutoff_ns: int,
    protected_sessions: set[pathlib.Path],
    times: CleanupTimes,
    deleted: list[pathlib.Path],
    issues: _SweepIssues,
    permission_candidates: list[pathlib.Path],
    trials: frozenset[pathlib.Path] | None,
) -> None:
    references = functools.cache(resources.process_references)
    recorded_sessions = functools.cache(_recorded_sessions)
    finished_sessions = _finished.FinishedSessions(recorded_sessions)
    plugin_root_cutoff_ns = max(cutoff_ns, now_ns - paths.PLUGIN_ROOT_MAX_AGE_SECONDS * _NANOSECONDS_PER_SECOND)
    finished_cutoff_ns = max(cutoff_ns, now_ns - paths.FINISHED_SESSION_MAX_AGE_SECONDS * _NANOSECONDS_PER_SECOND)
    automated_cutoff_ns = max(cutoff_ns, now_ns - paths.AUTOMATED_SESSION_MAX_AGE_SECONDS * _NANOSECONDS_PER_SECOND)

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
            session = child.name.startswith(f"{creation.SESSION_TEMP_PREFIX}-") and stat.S_ISDIR(metadata.st_mode)
            if session and latest < now_ns - _EARLY_RECLAIM_GRACE_NS and not _protected(child, metadata, protected_sessions):
                deleted.extend(
                    _clean_finished_work(
                        child,
                        has_git=has_git and trials is not None,
                        trials=trials or frozenset(),
                        recorded_sessions=recorded_sessions,
                        registered_sessions=finished_sessions.registered,
                        references=references,
                        issues=issues,
                        now_ns=now_ns,
                        times=times,
                    )
                )
            child_cutoff_ns = plugin_root_cutoff_ns if child.name.startswith(PLUGIN_ROOT_PREFIX) else cutoff_ns
            own_owner = True
            if session and (latest < automated_cutoff_ns or has_git):
                # 終了を確かめた会話の領域は、手動起動は1日、自動起動は1時間で回収する。  # pyfltr: allow-comment
                window, by_registry = finished_sessions.reclaim_window(child)
                if window is not None:
                    early_cutoff_ns = (
                        automated_cutoff_ns if window == paths.AUTOMATED_SESSION_MAX_AGE_SECONDS else finished_cutoff_ns
                    )
                    child_cutoff_ns, own_owner = early_cutoff_ns, not by_registry
            elif (
                stat.S_ISDIR(metadata.st_mode)
                and child.name.startswith(("work-contract-", "review-batch-"))
                and latest < automated_cutoff_ns
                and finished_sessions.automated_reclaimable(child, temp_root)[0]
            ):
                child_cutoff_ns = automated_cutoff_ns
            if _examine(
                state_root,
                child,
                metadata,
                child_cutoff_ns,
                now_ns,
                protected_sessions,
                times,
                deleted,
                inspected=inspected,
                permission_candidates=permission_candidates,
                own_owner=own_owner,
            ):
                deleted.append(child)
                continue
        except (OSError, ManagedTempError) as error:
            if resources.path_length_limited(error) or os.path.lexists(child):
                issues.record(child, error)
        # 全体の走査・削除が失敗しても、別に確認できる未使用キャッシュは回収する。
        try:
            if child.is_dir() and not _protected(child, child.lstat(), protected_sessions):
                deleted.extend(_clean_regenerable(child, references, issues, latest, times, now_ns))
        except (OSError, ManagedTempError) as error:
            if resources.path_length_limited(error) or os.path.lexists(child):
                issues.record(child, error)
