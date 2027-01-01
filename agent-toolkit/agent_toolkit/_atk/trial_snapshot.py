from __future__ import annotations

import dataclasses
import hashlib
import os
import pathlib
import stat
from collections.abc import Iterator

from agent_toolkit._atk import trial_git
from agent_toolkit._atk.managed_temp import paths
from agent_toolkit._atk.managed_temp import trial_registry as registry
from agent_toolkit._common.rejection import Check

_GIT_OPERATIONS = (
    "index.lock",
    "HEAD.lock",
    "MERGE_HEAD",
    "MERGE_AUTOSTASH",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "REBASE_HEAD",
    "rebase-apply",
    "rebase-merge",
    "BISECT_START",
    "sequencer",
)


def _fail_walk(error: OSError) -> None:
    raise error


def _content_digest(target: pathlib.Path, metadata: os.stat_result, *, read: bool) -> bytes:
    if stat.S_ISSOCK(metadata.st_mode) or stat.S_ISFIFO(metadata.st_mode):
        return f"{metadata.st_dev}:{metadata.st_ino}:{metadata.st_ctime_ns}".encode("ascii")
    if stat.S_ISDIR(metadata.st_mode) and target.is_junction():
        raise ValueError(Check.DATA.explain("試行の中にジャンクションがある"))
    if stat.S_ISLNK(metadata.st_mode):
        return hashlib.sha256(os.fsencode(os.readlink(target))).digest()
    if stat.S_ISREG(metadata.st_mode) and not paths.is_link(metadata):
        if not read:
            # ハードリンクを共有するほかの場所の削除でも変わるctimeは比べない。 pyfltr: allow-comment(判断の理由)
            return f"stat:{metadata.st_ino}:{metadata.st_size}:{metadata.st_mtime_ns}".encode("ascii")
        with target.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").digest()
    raise ValueError(Check.DATA.explain(f"ファイルの実体が不明: {target}"))


def _walk(path: pathlib.Path) -> Iterator[tuple[pathlib.Path, os.stat_result]]:
    for parent, dirs, files in path.walk(on_error=_fail_walk):
        descend = []
        for name in (*dirs, *files):
            item = parent / name
            metadata = item.lstat()
            if stat.S_ISDIR(metadata.st_mode) and not paths.is_link(metadata):
                descend.append(name)
            yield item, metadata
        dirs[:] = descend


def _fingerprint(path: pathlib.Path, item: pathlib.Path, metadata: os.stat_result, *, read: bool) -> str:
    digest = hashlib.sha256(os.fsencode(item.relative_to(path)) + b"\0")
    directory = stat.S_ISDIR(metadata.st_mode) and not paths.is_link(metadata)
    # 消す処理が、ディレクトリの権限と、Windowsでは読み取り専用のファイルの書き込み権限を補う。
    # その差は変更とみなさない。 pyfltr: allow-comment(判断の理由)
    mode = metadata.st_mode | (0o222 | stat.S_IRWXU if directory else 0o222)
    digest.update(f"{mode:06o}".encode("ascii"))
    if not directory:
        digest.update(_content_digest(item, metadata, read=read))
    return digest.hexdigest()


def _contents(path: pathlib.Path, ignored: set[pathlib.Path]) -> frozenset[str]:
    covered = set(ignored)
    entries = set()
    for item, metadata in _walk(path):
        if item.parent in covered:
            covered.add(item)
        entries.add(_fingerprint(path, item, metadata, read=item not in covered))
    return frozenset(entries)


def _changed(record: registry.Record) -> trial_git.Retained:
    return trial_git.Retained(Check.DATA.explain(f"試行が記録した処分状態から変化した: {record.trial.path}"))


def require_recorded(record: registry.Record, current: frozenset[str]) -> None:
    if record.contents is None or not current <= record.contents:
        raise _changed(record)


def _index_fingerprints(admin: pathlib.Path) -> frozenset[str]:
    fingerprints = set()
    for directory in (admin, *trial_git.submodule_directories(admin)):
        index = trial_git.git(directory, "--git-dir=.", "--work-tree=.", "ls-files", "-v", "--stage", "-z").stdout
        name = os.fsencode(directory.relative_to(admin))
        fingerprints.add(hashlib.sha256(b"\0index\0" + name + b"\0" + index).hexdigest())
    return frozenset(fingerprints)


def require_recorded_indexes(record: registry.Record, admin: pathlib.Path) -> None:
    require_recorded(record, _index_fingerprints(admin))


def require_recorded_leftover(record: registry.Record) -> frozenset[str]:
    path, recorded = record.trial.path, record.contents
    if recorded is None:
        raise _changed(record)
    found = set()
    for item, metadata in _walk(path):
        # Gitの登録が消えた後は無視対象を見分けられないため、どちらの記録とも比べる。 pyfltr: allow-comment(判断の理由)
        for read in (False, True):
            if (fingerprint := _fingerprint(path, item, metadata, read=read)) in recorded:
                found.add(fingerprint)
                break
        else:
            raise _changed(record)
    return frozenset(found)


def nothing_removed(record: registry.Record, admin: pathlib.Path) -> bool:
    lost = local_submodule_commits(record, admin, [], allow_dirty=True)
    return require_recorded_leftover(record) | lost | _index_fingerprints(admin) == record.contents


@dataclasses.dataclass(frozen=True)
class Snapshot:
    state: tuple[str, str]
    contents: frozenset[str]
    dirty: bool
    changed: bool = False
    has_submodules: bool = False
    submodule_dirty: bool = False
    detached: tuple[str, ...] = ()


def local_submodule_commits(
    record: registry.Record, admin: pathlib.Path, submodules: list[tuple[pathlib.Path, str]], *, allow_dirty: bool
) -> frozenset[str]:
    repositories = {}
    for path, _ in submodules:
        if registry.exists(path / ".git"):
            directory = pathlib.Path(trial_git.line(path, "rev-parse", "--absolute-git-dir"))
            repositories[directory.resolve(strict=True)] = path.relative_to(record.trial.path).as_posix()
    commits = set()
    for directory, relative, lost in trial_git.local_submodules(record.common, record.initial, admin, repositories):
        if not allow_dirty:
            raise trial_git.Retained(
                Check.DATA.explain(
                    f"サブモジュール{relative}の中のコミット{', '.join(lost)}が、サブモジュールの取得元にない。"
                    "残すなら取得元へプッシュし、要らなければ`--discard`を付けて回収する（控えには入らない）"
                )
            )
        for oid in lost:
            commits.add(hashlib.sha256(b"\0" + os.fsencode(directory) + b"\0" + oid.encode("ascii")).hexdigest())
    return frozenset(commits)


def _status(path: pathlib.Path) -> bytes:
    return trial_git.git(
        path,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--ignored=matching",
        "--ignore-submodules=none",
        "--no-renames",
    ).stdout


def _status_path(path: pathlib.Path, entry: bytes) -> pathlib.Path:
    return path / os.fsdecode(entry[3:]).rstrip("/")


def _inspect_submodule(
    sub_path: pathlib.Path, expected_oid: str, *, allow_dirty: bool
) -> tuple[bytes, bool, set[pathlib.Path]]:
    if not registry.exists(sub_path):
        if not allow_dirty:
            raise trial_git.Retained(
                Check.DATA.explain("初期OIDからの変更か未追跡のファイルがある。処分の明示または終了確認から7日後の退避を待つ")
            )
        return b"missing\0", True, set()
    metadata = sub_path.lstat()
    if paths.is_link(metadata) or sub_path.is_junction():
        raise ValueError(Check.DATA.explain("追跡ディレクトリがリンクに変化している"))
    if not stat.S_ISDIR(metadata.st_mode):
        raise ValueError(Check.DATA.explain(f"サブモジュールの実体がディレクトリではない: {sub_path}"))
    if not registry.exists(sub_path / ".git"):
        if not any(sub_path.iterdir()):
            return b"uninit\0", False, set()
        if not allow_dirty:
            raise trial_git.Retained(
                Check.DATA.explain("初期OIDからの変更か未追跡のファイルがある。処分の明示または終了確認から7日後の退避を待つ")
            )
        return b"uninit-nonempty\0", True, set()
    sub_head = registry.oid(trial_git.line(sub_path, "rev-parse", "--verify", "HEAD"))
    entries = [entry for entry in _status(sub_path).split(b"\0") if entry]
    ignored = {_status_path(sub_path, entry) for entry in entries if entry.startswith(b"!!")}
    sub_status = b"".join(entry + b"\0" for entry in entries if not entry.startswith(b"!!"))
    sub_dirty = sub_head != expected_oid or bool(sub_status)
    if sub_dirty and not allow_dirty:
        raise trial_git.Retained(
            Check.DATA.explain("初期OIDからの変更か未追跡のファイルがある。処分の明示または終了確認から7日後の退避を待つ")
        )
    digest = hashlib.sha256()
    digest.update(sub_head.encode("ascii") + b"\0")
    digest.update(sub_status + b"\0")
    if sub_dirty:
        digest.update(trial_git.git(sub_path, "diff", "HEAD").stdout + b"\0")
    return b"init\0" + digest.digest(), sub_dirty, ignored


def require_no_operation(admin: pathlib.Path) -> None:
    if any(registry.exists(admin / item) for item in _GIT_OPERATIONS):
        raise trial_git.Retained(Check.DATA.explain("試行でGit操作が進行中"))


def take(
    record: registry.Record,
    admin: pathlib.Path,
    *,
    allow_dirty: bool,
    allow_integrated_head: bool = False,
) -> Snapshot:
    path = record.trial.path
    require_no_operation(admin)
    index = trial_git.git(path, "ls-files", "-v", "--stage", "-z").stdout
    tracked: list[pathlib.Path] = []
    submodules: list[tuple[pathlib.Path, str]] = []
    for entry in filter(None, index.split(b"\0")):
        header, name = entry.split(b"\t", 1)
        tag, mode, obj, stage = header.split(b" ")
        if tag != b"H" or stage != b"0" or mode not in {b"100644", b"100755", b"120000", b"160000"}:
            raise ValueError(Check.DATA.explain("競合または追跡状態が不明なファイルを含む"))
        entry_path = path / name.decode("utf-8", errors="surrogateescape")
        if mode == b"160000":
            submodules.append((entry_path, obj.decode("ascii")))
        else:
            tracked.append(entry_path)
    status = _status(path)
    untracked: set[pathlib.Path] = set()
    ignored: set[pathlib.Path] = set()
    changed = False
    for entry in filter(None, status.split(b"\0")):
        if entry.startswith(b"??"):
            untracked.add(_status_path(path, entry))
        elif entry.startswith(b"!!"):
            ignored.add(_status_path(path, entry))
        else:
            changed = True
    head = registry.oid(trial_git.line(path, "rev-parse", "--verify", "HEAD"))
    if not allow_dirty and (changed or untracked or (head != record.initial and not allow_integrated_head)):
        raise trial_git.Retained(
            Check.DATA.explain("初期OIDからの変更か未追跡のファイルがある。処分の明示または終了確認から7日後の退避を待つ")
        )
    detached = trial_git.detached_commits(record, admin.name, head)
    if detached and not allow_dirty:
        raise trial_git.Retained(
            Check.DATA.explain(
                f"試行の中のコミット{', '.join(detached)}がHEADから外れ、どのrefからもたどれない。"
                "残すなら`git branch <名前> <OID>`でブランチを付け、要らなければ`--discard`を付けて回収する"
            )
        )
    submodule_digests: list[bytes] = []
    submodule_dirty = False
    submodule_ignored: set[pathlib.Path] = set()
    for sub_path, expected_oid in submodules:
        sub_digest, sub_is_dirty, sub_ignored = _inspect_submodule(sub_path, expected_oid, allow_dirty=allow_dirty)
        submodule_digests.append(os.fsencode(sub_path.relative_to(path)) + b"\0" + sub_digest)
        submodule_dirty = submodule_dirty or sub_is_dirty
        submodule_ignored |= sub_ignored
    lost = local_submodule_commits(record, admin, submodules, allow_dirty=allow_dirty)
    if lost:
        submodule_dirty = True
        submodule_digests.extend(b"\0" + fingerprint.encode("ascii") for fingerprint in lost)
    tracked_paths = set(tracked)
    submodule_paths = {sub_path for sub_path, _oid in submodules}
    tracked_dirs = {parent for item in (*tracked, *submodule_paths) for parent in item.parents if parent.is_relative_to(path)}
    covered_paths = untracked | ignored
    covered_dirs = {parent for item in covered_paths for parent in item.parents if parent.is_relative_to(path)}
    extra: list[bytes] = []
    for directory, subdirs, files in os.walk(path, onerror=_fail_walk):
        parent = pathlib.Path(directory)
        names = {entry.casefold() for entry in (*subdirs, *files)}
        if parent != path and (".git" in names or {"head", "objects", "refs"} <= names):
            raise trial_git.Retained(Check.DATA.explain("試行に入れ子のGitリポジトリがある"))
        subdir_set = set(subdirs)
        kept_subdirs: list[str] = []
        for name in (*subdirs, *files):
            child = parent / name
            is_dir = name in subdir_set
            if is_dir and child.is_junction():
                raise ValueError(Check.DATA.explain("試行の中にジャンクションがある"))
            if is_dir and (child in tracked_paths or child in untracked) and not paths.is_link(child.lstat()):
                raise trial_git.Retained(Check.DATA.explain(f"Gitがファイルとして示す場所にディレクトリがある: {child}"))
            if child in submodule_paths:
                continue
            if child in tracked_dirs:
                if paths.is_link(child.lstat()):
                    raise ValueError(Check.DATA.explain("追跡ディレクトリがリンクに変化している"))
                if is_dir:
                    kept_subdirs.append(name)
            elif child in covered_paths:
                continue
            elif child not in tracked_paths and child != path / ".git" and child not in covered_dirs:
                if not allow_dirty:
                    raise trial_git.Retained(Check.DATA.explain("Gitが示さない未追跡の内容（空のディレクトリなど）を含む"))
                extra.append(os.fsencode(child.relative_to(path)))
                if is_dir:
                    kept_subdirs.append(name)
            elif is_dir:
                kept_subdirs.append(name)
        subdirs[:] = kept_subdirs
    digest = hashlib.sha256()
    digest.update(index)
    digest.update(status)
    for name in sorted(extra):
        digest.update(name + b"\0")
    for sub_digest in sorted(submodule_digests):
        digest.update(sub_digest + b"\0")
    return Snapshot(
        (head, digest.hexdigest()),
        _contents(path, ignored | submodule_ignored) | lost | _index_fingerprints(admin),
        bool(status) or submodule_dirty,
        changed or bool(untracked),
        bool(submodules),
        submodule_dirty,
        detached,
    )
