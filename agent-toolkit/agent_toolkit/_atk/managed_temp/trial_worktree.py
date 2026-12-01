"""managed-temp内の試行用worktreeを所有者と処分条件の登録付きで作成・回収する。 pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import logging
import os
import pathlib
import re
import stat
import subprocess
import sys
import uuid

import psutil

from agent_toolkit._atk.managed_temp import paths, sweep_lock
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._common import atomic_file, process_identity, session_activity
from agent_toolkit._git import command, worktrees

# 掃引からの読込を軽く保つため、レーンの判定とCLIの補助は使う時に読み込む。  # pyfltr: allow-comment
lazy from agent_toolkit._atk import help_text, lane_activity, lane_records, lane_retirement

_ID = re.compile(r"[0-9a-f]{32}")
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_REF_PREFIX = "refs/heads/atk-trial/"
_PROOF = "atk-trial-owner"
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
_CONTEXT_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_COMMON_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_NAMESPACE",
        "GIT_CONFIG",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CONFIG_PARAMETERS",
    }
)
_RECOVERY_ERRORS = (ManagedTempError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, psutil.Error)


@dataclasses.dataclass(frozen=True)
class Trial:
    id: str
    path: pathlib.Path
    ref: str | None


@dataclasses.dataclass(frozen=True)
class Result:
    path: pathlib.Path
    removed: bool
    reason: str = ""


@dataclasses.dataclass(frozen=True)
class _Record:
    trial: Trial
    common: pathlib.Path
    initial: str
    owner: process_identity.ProcessIdentity | None
    consumers: tuple[process_identity.ProcessIdentity, ...]
    hold: bool
    phase: str = "creating"
    snapshot: tuple[str, str] | None = None


def _exists(path: pathlib.Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _regular(path: pathlib.Path) -> bool:
    metadata = path.lstat()
    return stat.S_ISREG(metadata.st_mode) and not paths.is_link(metadata)


def _git(repo: pathlib.Path, *args: str, allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
    count = os.environ.get("GIT_CONFIG_COUNT", "0")
    if _CONTEXT_ENV.intersection(os.environ) or (
        not re.fullmatch(r"[0-9]{1,3}", count)
        or any(os.environ.get(f"GIT_CONFIG_KEY_{index}", "").lower() != "safe.directory" for index in range(int(count)))
    ):
        raise ValueError("Gitのリポジトリ選択を上書きする環境変数を解除してから再実行する")
    result = command.run(
        ["--no-optional-locks", *args],
        repo,
        capture_output=True,
        recover_stale_lock=False,
    )
    if result.returncode not in allowed:
        raise ValueError(f"git {args[0]}が終了{result.returncode}: {os.fsdecode(result.stderr).strip()}")
    return result


def _line(repo: pathlib.Path, *args: str) -> str:
    return os.fsdecode(_git(repo, *args).stdout).removesuffix("\n")


def _common(repo: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(_line(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve(strict=True)


def _oid(value: str) -> str:
    if not _OID.fullmatch(value):
        raise ValueError("Git OIDが不正")
    return value


def _ref_oid(repo: pathlib.Path, ref: str) -> str | None:
    if _git(repo, "symbolic-ref", "--quiet", "--no-recurse", ref, allowed=(0, 1)).returncode == 0:
        raise ValueError("専用refがシンボリックrefになっている")
    raw = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)", ref).stdout.splitlines()
    for line in raw:
        name, oid = line.split(b" ", 1)
        if name == ref.encode("ascii"):
            return _oid(oid.decode("ascii"))
    return None


def _directory(state: pathlib.Path) -> pathlib.Path:
    # Windowsでは一時rootと状態rootが同じになる。.sweepは既存のファイル掃引の対象外。  # pyfltr: allow-comment
    return state / ".sweep" / "trial-worktrees"


def _file(state: pathlib.Path, trial_id: str) -> pathlib.Path:
    if not _ID.fullmatch(trial_id):
        raise ValueError("試行IDが不正")
    return _directory(state) / f"{trial_id}.json"


def _save(file: pathlib.Path, record: _Record) -> None:
    value = {
        "version": 1,
        "path": str(record.trial.path),
        "ref": record.trial.ref,
        "common": str(record.common),
        "initial": record.initial,
        "owner": record.owner.payload() if record.owner else None,
        "consumers": [consumer.payload() for consumer in record.consumers],
        "hold": record.hold,
        "phase": record.phase,
        "snapshot": record.snapshot,
    }
    atomic_file.atomic_write(file, json.dumps(value) + "\n", fsync=True)


def _record(file: pathlib.Path) -> _Record:
    if not _ID.fullmatch(file.stem) or not _regular(file):
        raise ValueError("試行登録が通常ファイルではない")
    value = json.loads(file.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("試行登録がJSON objectではない")
    version = value.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version != 1:
        raise ValueError("不明な試行登録の版")
    path = paths.contained_target(value["path"])
    common = pathlib.Path(value["common"])
    ref, hold, phase, snapshot = (value[key] for key in ("ref", "hold", "phase", "snapshot"))
    if (
        not common.is_absolute()
        or ref not in (None, _REF_PREFIX + file.stem)
        or not isinstance(hold, bool)
        or phase not in ("creating", "ready", "removing")
        or not isinstance(value["consumers"], list)
    ):
        raise ValueError("試行登録の内容が不正")
    if snapshot is not None:
        if not isinstance(snapshot, list) or len(snapshot) != 2 or not re.fullmatch(r"[0-9a-f]{64}", snapshot[1]):
            raise ValueError("処分状態の記録が不正")
        snapshot = (_oid(snapshot[0]), snapshot[1])
    owner = process_identity.ProcessIdentity.parse(value["owner"]) if value["owner"] is not None else None
    if (phase == "creating" and (owner is None or snapshot is not None)) or (
        phase == "removing" and (hold or owner is not None or snapshot is None)
    ):
        raise ValueError("試行登録の工程と処分条件が一致しない")
    return _Record(
        Trial(file.stem, path, ref),
        common,
        _oid(value["initial"]),
        owner,
        tuple(process_identity.ProcessIdentity.parse(item) for item in value["consumers"]),
        hold,
        phase,
        snapshot,
    )


def _files(state: pathlib.Path) -> list[pathlib.Path]:
    directory = _directory(state)
    try:
        metadata = directory.lstat()
    except FileNotFoundError:
        return []
    if paths.is_link(metadata) or not stat.S_ISDIR(metadata.st_mode):
        raise ValueError("試行登録の保存先が通常ディレクトリではない")
    return sorted(file for file in directory.iterdir() if file.suffix == ".json")


def protected_paths(state_root: pathlib.Path) -> set[pathlib.Path]:
    root = paths.temp_root_path()
    protected: set[pathlib.Path] = set()
    for file in _files(state_root):
        try:
            target = _record(file).trial.path
        except _RECOVERY_ERRORS as error:
            raise ValueError(f"試行登録から保護対象を確認できない: {file}: {error}") from error
        protected.update(path for path in (target, *target.parents) if path != root and path.is_relative_to(root))
    return protected


def _admin(record: _Record) -> pathlib.Path:
    path = paths.contained_target(record.trial.path)
    marker = path / ".git"
    if not _regular(marker):
        raise ValueError("試行のGit参照が通常ファイルではない")
    admin = pathlib.Path(_line(path, "rev-parse", "--absolute-git-dir")).resolve(strict=True)
    if _common(path) != record.common or admin.parent != record.common / "worktrees":
        raise ValueError("試行のGit共通ディレクトリまたは登録が一致しない")
    reference = admin / "gitdir"
    if not _regular(reference):
        raise ValueError("試行の逆参照が通常ファイルではない")
    backlink = pathlib.Path(reference.read_text(encoding="utf-8", errors="surrogateescape").rstrip("\n"))
    if not backlink.is_absolute():
        backlink = admin / backlink
    if backlink.resolve(strict=True) != marker.resolve(strict=True):
        raise ValueError("Git登録から試行への逆参照が一致しない")
    return admin


def _creation_lock(trial: Trial) -> str:
    return f"atk-trial-creating:{trial.id}"


def _verify_entry(record: _Record, repo: pathlib.Path) -> worktrees.Worktree | None:
    target, ref = record.trial.path, record.trial.ref
    target = paths.contained_target(target).resolve()
    entries = worktrees.list_worktrees(repo, timeout=command.LOCAL_QUERY_TIMEOUT_SECONDS)
    matching = []
    for index, entry in enumerate(entries):
        path = entry.path.resolve()
        if path == target:
            if index == 0 or entry.bare or entry.prunable:
                raise ValueError("主・bare・所在不明のworktreeは回収しない")
            matching.append(entry)
        elif path.is_relative_to(target) or (ref is not None and entry.head_ref == ref):
            raise ValueError("別のworktreeを内包しているか専用refが別のworktreeで使用されている")
    if len(matching) > 1:
        raise ValueError("試行のGit登録が複数ある")
    if not matching:
        return None
    entry = matching[0]
    if (ref is None and not entry.detached) or (ref is not None and entry.head_ref != ref):
        raise ValueError("試行のHEADが登録時の形式と異なる")
    return entry


def _repo(record: _Record) -> pathlib.Path:
    # 元のcheckoutが先に回収されても、共通ディレクトリを起点にGit操作を続ける。  # pyfltr: allow-comment
    if _common(record.common) != record.common:
        raise ValueError("保存したGit共通ディレクトリが別のリポジトリを指す")
    return record.common


def _ensure_available(record: _Record) -> None:
    if record.owner is not None and record.owner.exists():
        raise ValueError("試行の所有プロセスが生存している")
    if any(consumer.exists() for consumer in record.consumers):
        raise ValueError("試行の消費プロセスが生存している")
    if record.hold and record.phase != "creating":
        raise ValueError("試行の消費完了が明示されていない")


def _own_references() -> frozenset[str]:
    # 起動元（atkの起動部分、シェル）の引数に現れる試行のパスは除く。  # pyfltr: allow-comment
    caller = psutil.Process()
    return frozenset(
        f"外部プロセスが資源を参照中: pid={process.pid}" for process in (caller, *process_identity.parents(caller))
    )


def _external_references(path: pathlib.Path) -> str | None:
    resolved = path.resolve()
    own = _own_references()
    return next(
        (
            reason
            for observed, reason in lane_activity._external_process_paths()  # pylint: disable=protected-access
            if reason not in own and observed.resolve().is_relative_to(resolved)
        ),
        None,
    )


def _ensure_unused(record: _Record) -> None:
    path = record.trial.path
    if pathlib.Path.cwd().resolve().is_relative_to(path.resolve()):
        raise ValueError("呼出元が試行worktree内にいる")
    resources = lane_records.list_resources()
    if resources["errors"]:
        raise ValueError("レーンの所有登録を確認できない")
    protected = lane_retirement.integration_worktrees(str(record.common))
    protected.update(item["record"]["worktree"] for item in resources["records"])
    if any(pathlib.Path(other).resolve().is_relative_to(path.resolve()) for other in protected):
        raise ValueError("レーン・統合先のworktreeは回収しない")
    inspection = lane_activity.observe_read_only_activity(worktrees.list_worktrees(path))
    target = worktrees.owning_resolved_worktree(path, inspection.owners)
    if target is not None and inspection.processes.get(target) in _own_references():
        inspection.processes.pop(target)
        if reason := _external_references(path):
            inspection.processes[target] = reason
    if reason := lane_activity.worktree_activity(path, wait_release=False, read_only=True, inspection=inspection):
        raise ValueError(reason)


def _complete_creation(file: pathlib.Path, record: _Record, repo: pathlib.Path, admin: pathlib.Path) -> _Record:
    lock = admin / "locked"
    if not _regular(lock) or lock.read_text(encoding="utf-8").rstrip("\n") != _creation_lock(record.trial):
        raise ValueError("中断した試行の作成ロックが一致しない")
    if _oid(_line(record.trial.path, "rev-parse", "--verify", "HEAD")) != record.initial:
        raise ValueError("作成中の試行のHEADが初期OIDと異なる")
    if record.trial.ref is not None and _ref_oid(repo, record.trial.ref) != record.initial:
        raise ValueError("作成中の専用refが初期OIDと異なる")
    atomic_file.atomic_write(admin / _PROOF, record.trial.id, fsync=True)
    # unlock前に証拠を残し、直後の中断でも取り違えない。  # pyfltr: allow-comment
    _git(repo, "worktree", "unlock", "--", str(record.trial.path))
    record = dataclasses.replace(record, phase="ready")
    _save(file, record)
    return record


def create(
    repo: pathlib.Path,
    path: pathlib.Path,
    *,
    base: str = "HEAD",
    branch: bool = False,
    hold: bool = False,
    owner: process_identity.ProcessIdentity | None = None,
    consumers: tuple[process_identity.ProcessIdentity, ...] = (),
) -> Trial:
    root, state = paths.temp_root(), paths.state_root()
    path = paths.contained_target(path)
    if path.relative_to(root).parts[0] in {".sweep", ".sessions", ".sweep-schedule"}:
        raise ValueError("試行パスがmanaged-tempの状態領域と重なる")
    owner = owner if owner is not None else process_identity.ProcessIdentity.of(os.getpid())
    if owner is None or not owner.exists():
        raise ValueError("作成時の所有プロセスを確認できない")
    repo = pathlib.Path(repo).resolve(strict=True)
    with sweep_lock.sweep_access(root, state) as locked:
        if not locked:
            raise ValueError("managed-tempの掃引中。終了後に再実行する")
        targets = (_record(file).trial.path for file in _files(state))
        if any(existing.is_relative_to(path) or path.is_relative_to(existing) for existing in targets):
            raise ValueError("試行パスが既存の試行と重なる")
        if _exists(path) or not path.parent.is_dir():
            raise ValueError("既存の親ディレクトリ配下に未存在の試行パスを指定する")
        common = _common(repo)
        initial = _oid(_line(repo, "rev-parse", "--verify", "--end-of-options", base + "^{commit}"))
        trial_id = uuid.uuid4().hex
        trial = Trial(trial_id, path, _REF_PREFIX + trial_id if branch else None)
        record = _Record(trial, common, initial, owner, consumers, hold)
        if worktrees.owning_worktree(path, worktrees.list_worktrees(repo)) is not None:
            raise ValueError("別のworktree内に試行worktreeを作らない")
        if trial.ref is not None and _ref_oid(repo, trial.ref) is not None:
            raise ValueError("専用refが既に存在する")
        file = _file(state, trial.id)
        if _exists(file):
            raise ValueError("試行IDが既に存在する")
        _save(file, record)
        if trial.ref is not None:
            _git(repo, "update-ref", "--no-deref", trial.ref, initial, "0" * len(initial))
        revision = trial.ref.removeprefix("refs/heads/") if trial.ref else initial
        detached = () if trial.ref else ("--detach",)
        _git(repo, "worktree", "add", "--lock", "--reason", _creation_lock(trial), *detached, "--", str(path), revision)
        _complete_creation(file, record, repo, _admin(record))
        return trial


def _fail_walk(error: OSError) -> None:
    raise error


def _content_digest(target: pathlib.Path, metadata: os.stat_result) -> bytes:
    if stat.S_ISLNK(metadata.st_mode):
        return hashlib.sha256(os.fsencode(os.readlink(target))).digest()
    if stat.S_ISREG(metadata.st_mode) and not paths.is_link(metadata):
        with target.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").digest()
    raise ValueError(f"ファイルの実体が不明: {target}")


def _snapshot(record: _Record, admin: pathlib.Path, *, allow_dirty: bool) -> tuple[tuple[str, str], bool]:
    """処分の判定に使う状態を返す。 pyfltr: allow-comment

    無視対象は試行の中で生じた生成物として名前だけを照合し、処分の明示なしでも捨ててよい。
    追跡ファイルの変更、未追跡ファイル、Gitが示さない内容（空のディレクトリなど）、HEADの移動は、
    処分の明示（allow_dirty）がある時だけ許し、内容を照合して後発の変更を区別する。
    """
    path = record.trial.path
    if any(_exists(admin / item) for item in _GIT_OPERATIONS):
        raise ValueError("試行でGit操作が進行中")
    index = _git(path, "ls-files", "-v", "--stage", "-z").stdout
    tracked: list[pathlib.Path] = []
    for entry in filter(None, index.split(b"\0")):
        header, name = entry.split(b"\t", 1)
        tag, mode, _object, stage = header.split(b" ")
        if tag != b"H" or stage != b"0" or mode not in {b"100644", b"100755", b"120000"}:
            raise ValueError("submodule、競合または追跡状態が不明なファイルを含む")
        tracked.append(path / name.decode("utf-8", errors="surrogateescape"))
    status = _git(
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
    untracked: list[pathlib.Path] = []
    covered: list[pathlib.Path] = []
    changed = False
    for entry in filter(None, status.split(b"\0")):
        code, name = entry[:2], path / os.fsdecode(entry[3:]).rstrip("/")
        if code in (b"??", b"!!"):
            covered.append(name)
            if code == b"??":
                untracked.append(name)
        else:
            changed = True
    head = _oid(_line(path, "rev-parse", "--verify", "HEAD"))
    if not allow_dirty and (changed or untracked or head != record.initial):
        raise ValueError("初期OIDからの変更か未追跡のファイルがある。処分を明示しない限り回収しない")
    tracked_paths = set(tracked)
    tracked_dirs = {parent for item in tracked for parent in item.parents if parent.is_relative_to(path)}
    covered_dirs = {parent for item in covered for parent in item.parents if parent.is_relative_to(path)}
    for directory, subdirs, files in os.walk(path, onerror=_fail_walk):
        parent = pathlib.Path(directory)
        names = {entry.casefold() for entry in (*subdirs, *files)}
        if parent != path and (".git" in names or {"head", "objects", "refs"} <= names):
            raise ValueError("試行に入れ子のGitリポジトリがある")
        for name in (*subdirs, *files):
            child = parent / name
            if name in subdirs and child.is_junction():
                raise ValueError("試行の中にjunctionがある")
            if child in tracked_dirs:
                if paths.is_link(child.lstat()):
                    raise ValueError("追跡ディレクトリがリンクに変化している")
            elif (
                child not in tracked_paths
                and child != path / ".git"
                and child not in covered_dirs
                and not any(child.is_relative_to(item) for item in covered)
                and not allow_dirty
            ):
                raise ValueError("Gitが示さない未追跡の内容（空のディレクトリなど）を含む")
    digest = hashlib.sha256()
    digest.update(index)
    digest.update(status)
    # Gitのフィルタが同一視する後発の変更も保護する。  # pyfltr: allow-comment
    for item in (*tracked, *untracked):
        try:
            metadata = item.lstat()
        except FileNotFoundError:
            digest.update(b"M")
            continue
        digest.update(f"{metadata.st_mode:06o}".encode("ascii"))
        digest.update(_content_digest(item, metadata))
    return (head, digest.hexdigest()), bool(status)


def _proof_matches(admin: pathlib.Path, trial: Trial) -> bool:
    proof = admin / _PROOF
    return _exists(proof) and _regular(proof) and proof.read_text(encoding="ascii") == trial.id


def _operates_on(admin: pathlib.Path, ref: str) -> bool:
    # 無関係なworktreeの操作や残った目印（REBASE_HEADなど）では止めず、専用refを指す操作だけを見る。  # pyfltr: allow-comment
    for name in ("rebase-merge/head-name", "rebase-apply/head-name", "BISECT_START"):
        entry = admin / name
        if not _exists(entry):
            continue
        if not _regular(entry):
            return True
        if entry.read_text(encoding="utf-8", errors="surrogateescape").strip() in (ref, ref.removeprefix("refs/heads/")):
            return True
    return False


def _require_private_ref(repo: pathlib.Path, ref: str, *, own_admin: pathlib.Path | None = None) -> None:
    # Git 2.34のworktreepathはrebase等で一時的にdetachedになったブランチを示さない。  # pyfltr: allow-comment
    registry = repo / "worktrees"
    admins = [repo, *registry.iterdir()] if _exists(registry) else [repo]
    for admin in admins[1:]:
        for name in ("HEAD", "gitdir"):
            entry = admin / name
            if not _regular(entry) or not entry.read_bytes().strip():
                raise ValueError("別のworktreeのGit登録が不明なため専用refを回収しない")
    if any(_operates_on(admin, ref) for admin in admins if admin != own_admin):
        raise ValueError("別のworktreeで専用refを対象とするGit操作中のため専用refを回収しない")
    references = _git(repo, "for-each-ref", "--format=%(symref)%00%(upstream)").stdout
    if any(ref.encode("ascii") in line.split(b"\0") for line in references.splitlines()):
        raise ValueError("別のrefまたはupstreamが専用refを参照している")
    branch = ref.removeprefix("refs/heads/")
    if _git(repo, "config", "--get-regexp", rf"^branch\.{re.escape(branch)}\.", allowed=(0, 1)).returncode == 0:
        raise ValueError("専用refにbranch設定があるため回収しない")


def _delete_ref(repo: pathlib.Path, ref: str, expected: str) -> None:
    actual = _ref_oid(repo, ref)
    if actual is None:
        return
    if actual != expected:
        raise ValueError("専用refが記録したOIDから変化した")
    _require_private_ref(repo, ref)
    uses = _line(repo, "for-each-ref", "--format=%(refname) %(worktreepath)", ref)
    if any(line.startswith(ref + " ") and line != ref + " " for line in uses.splitlines()):
        raise ValueError("専用refが別のworktreeで使用中")
    _git(repo, "update-ref", "--no-deref", "-d", ref, expected)


def _recover(file: pathlib.Path, record: _Record, *, discard: bool = False) -> Result:
    trial = record.trial
    _ensure_available(record)
    repo = _repo(record)
    entry = _verify_entry(record, repo)
    if entry is not None:
        _ensure_unused(record)
        admin = _admin(record)
        if record.phase == "creating":
            # createはready保存前には試行を返さないため、未配送の保留は外せる。  # pyfltr: allow-comment
            record = dataclasses.replace(record, hold=False)
            if entry.locked:
                _snapshot(record, admin, allow_dirty=False)
                record = _complete_creation(file, record, repo, admin)
                entry = _verify_entry(record, repo)
            elif _proof_matches(admin, trial):
                record = dataclasses.replace(record, phase="ready")
        if entry is None or entry.locked or not _proof_matches(admin, trial):
            raise ValueError("Gitでロック中、または試行所有の証拠が一致しない")
        if record.phase == "creating":
            raise ValueError("試行の作成完了を確認できない")
        allow_dirty = discard or record.snapshot is not None
        snapshot, dirty = _snapshot(record, admin, allow_dirty=allow_dirty)
        if record.snapshot is not None and record.snapshot != snapshot:
            raise ValueError("試行が記録した処分状態から変化した")
        if trial.ref is not None:
            if _ref_oid(repo, trial.ref) != snapshot[0]:
                raise ValueError("専用refが試行のHEADと一致しない")
            _require_private_ref(repo, trial.ref, own_admin=admin)
        if record.snapshot is None:
            record = dataclasses.replace(record, phase="removing", owner=None, snapshot=snapshot)
            _save(file, record)
        _ensure_available(record)
        current = _verify_entry(record, repo)
        if current != entry or _admin(record) != admin or not _proof_matches(admin, trial):
            raise ValueError("処分前に試行のGit登録が変化した")
        _ensure_unused(record)
        if _snapshot(record, admin, allow_dirty=True)[0] != record.snapshot:
            raise ValueError("処分直前に試行の状態が変化した")
        if trial.ref is not None and _ref_oid(repo, trial.ref) != snapshot[0]:
            raise ValueError("処分直前に専用refが変化した")
        force = ("--force",) if dirty else ()
        _git(repo, "worktree", "remove", *force, "--", str(trial.path))
    elif record.phase == "ready":
        raise ValueError("作成済みの試行のGit登録が無い")
    elif reason := _external_references(trial.path):
        # 所有者が終了しても、Gitが登録を書き出す前の子プロセスは残り得る。  # pyfltr: allow-comment
        raise ValueError(reason)
    if _exists(trial.path) or _verify_entry(record, repo) is not None:
        raise ValueError("試行のパスまたはGit登録が残っている")
    if trial.ref is not None:
        _delete_ref(repo, trial.ref, record.snapshot[0] if record.snapshot is not None else record.initial)
    file.unlink()
    return Result(trial.path, True)


def retry_locked(state_root: pathlib.Path) -> list[Result]:
    """呼出元がsweep_accessのロックを保持する。 pyfltr: allow-comment"""
    results = []
    for file in _files(state_root):
        path = file
        try:
            record = _record(file)
            path = record.trial.path
            results.append(_recover(file, record))
        except _RECOVERY_ERRORS as error:
            results.append(Result(path, False, str(error)))
    return results


def retry() -> list[dict[str, str | bool]]:
    """掃引のロックを取り、登録した試行を再試行する。掃引中は次の掃引に任せる。 pyfltr: allow-comment"""
    root, state = paths.temp_root(), paths.state_root()
    with sweep_lock.sweep_access(root, state) as locked:
        if not locked:
            return []
        results = retry_locked(state)
    return [{"path": str(result.path), "removed": result.removed, "reason": result.reason} for result in results]


def sweep_locked(
    state_root: pathlib.Path, deleted: list[pathlib.Path], failed: list[tuple[pathlib.Path, str]]
) -> frozenset[pathlib.Path] | None:
    """掃引のロック下で試行を再試行し、残った試行のパスを返す。 pyfltr: allow-comment

    掃引は残った試行を登録外のworktreeの回収から外す。登録を読めない時と、レーンの判定に要る依存を持たない
    起動元（PEP 723のupdate-dotfilesなど）ではNoneを返し、掃引は登録外の回収も見送ってatkの次の掃引に任せる。
    """
    try:
        results = retry_locked(state_root)
        remaining = protected_paths(state_root)
    except ImportError:
        return None
    except (OSError, ValueError) as error:
        failed.append((_directory(state_root), str(error)))
        return None
    deleted.extend(result.path for result in results if result.removed)
    if retained := [(str(result.path), result.reason) for result in results if not result.removed]:
        logging.getLogger(__name__).info("試行worktree%d件を保持した: %s", len(retained), retained)
    return frozenset(remaining)


def _caller_is(owner: process_identity.ProcessIdentity) -> bool:
    caller = psutil.Process()
    return any(owner.matches(process) for process in (caller, *process_identity.parents(caller)))


def finish(
    trial_id: str, *, discard: bool = False, consumed: bool = False, expected_path: pathlib.Path | None = None
) -> Result:
    root, state = paths.temp_root(), paths.state_root()
    file = _file(state, trial_id)
    path = file
    try:
        with sweep_lock.sweep_access(root, state) as locked:
            if not locked:
                raise ValueError("managed-tempの掃引中。終了後に再実行する")
            record = _record(file)
            path = record.trial.path
            if expected_path is not None and paths.contained_target(expected_path) != path:
                raise ValueError("試行IDの登録パスが期待した試行パスと異なる")
            if record.owner is not None and record.owner.exists() and not _caller_is(record.owner):
                raise ValueError("別の所有プロセスが試行を使用している")
            if record.hold and not consumed:
                raise ValueError("試行の消費完了を明示する")
            if record.phase != "creating":
                record = dataclasses.replace(record, owner=None, hold=False)
                _save(file, record)
            return _recover(file, record, discard=discard)
    except _RECOVERY_ERRORS as error:
        return Result(path, False, str(error))


def build_parser(parser: argparse.ArgumentParser) -> None:
    children = help_text.add_subcommands(parser, dest="trial_worktree_subcommand", required=True)
    start = help_text.add_command(children, "create", **help_text.HELP["atk trial-worktree create"])
    start.add_argument("path", type=pathlib.Path, metavar="PATH", help="managed-temp内の未存在の作成先の絶対パス。")
    start.add_argument("--repo", type=pathlib.Path, default=None, help="元のworktree。省略するとカレントディレクトリ。")
    start.add_argument("--base", default="HEAD", help="作成するコミット。省略するとHEAD。")
    start.add_argument("--branch", action="store_true", help="専用ローカルブランチrefs/heads/atk-trial/<ID>を作る。")
    start.add_argument("--hold", action="store_true", help="所有者の終了後もfinish --consumedまで保持する。")
    start.add_argument("--owner-pid", type=int, help="所有プロセスのPID。省略すると祖先の対話CLI本体。")
    end = help_text.add_command(children, "finish", **help_text.HELP["atk trial-worktree finish"])
    end.add_argument("trial_id", metavar="ID", help="createが返したid。")
    end.add_argument("--discard", action="store_true", help="試行内の変更・未追跡ファイル・合成コミットを捨ててよい。")
    end.add_argument("--consumed", action="store_true", help="--holdで作った試行の消費完了を示す。")
    end.add_argument("--expected-path", type=pathlib.Path, help="IDの取り違えを防ぐため、試行のパスを照合する。")


def _default_owner(owner_pid: int | None) -> process_identity.ProcessIdentity:
    if owner_pid is not None:
        owner = process_identity.ProcessIdentity.of(owner_pid)
    else:
        # atk自身と起動用のシェルは直後に終わるため、試行を使い続ける対話CLI本体を所有者にする。  # pyfltr: allow-comment
        host = session_activity.host_process()
        owner = host.identity if host is not None else None
    if owner is None:
        raise ValueError("所有プロセスを確認できない。試行を使い続けるプロセスを--owner-pidで指定する")
    return owner


def dispatch(args: argparse.Namespace) -> int:
    try:
        if args.trial_worktree_subcommand == "create":
            repo = args.repo if args.repo is not None else pathlib.Path.cwd()
            trial = create(
                repo, args.path, base=args.base, branch=args.branch, hold=args.hold, owner=_default_owner(args.owner_pid)
            )
            print(json.dumps({"id": trial.id, "path": str(trial.path), "ref": trial.ref}, ensure_ascii=False))
            return 0
        result = finish(args.trial_id, discard=args.discard, consumed=args.consumed, expected_path=args.expected_path)
        print(json.dumps({"path": str(result.path), "removed": result.removed, "reason": result.reason}, ensure_ascii=False))
        if result.removed:
            return 0
    except _RECOVERY_ERRORS as error:
        print(str(error), file=sys.stderr)
    return 1
