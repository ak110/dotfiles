from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import pathlib
import re
import shlex
import stat
import subprocess
import sys
import time
import typing
import uuid

import psutil

from agent_toolkit._atk.managed_temp import paths, sweep_lock
from agent_toolkit._atk.managed_temp import trial_registry as registry
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._common import atomic_file, display_time, process_identity, session_activity, worktree_hooks
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command, worktrees
from agent_toolkit._git.environment import REPOSITORY_NAMES
lazy from agent_toolkit._atk import help_text, outcome, worktree_procedures, worktree_usage
lazy from agent_toolkit._atk.wi import assignments

_PROOF = "atk-trial-owner"
_PREPARE_TIMEOUT = 600
_ARCHIVE_DAYS = 30
_ARCHIVE_PREFIX = "refs/atk-trial-archive/"
_COMMANDS_FILE = "scripts/lane-commands.json"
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
_RECOVERY_ERRORS = (ManagedTempError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, psutil.Error)


_HARMLESS_KEYS = frozenset({"safe.directory", "grep.patterntype"})


@dataclasses.dataclass(frozen=True)
class Result:
    path: pathlib.Path
    removed: bool
    reason: str = ""
    archive: dict[str, str] | None = None


class _Retained(ValueError):
    pass


def _only_hooks_path(parameters: str | None) -> bool:
    if parameters is None:
        return True
    try:
        settings = shlex.split(parameters)
    except ValueError:
        return False
    return all(setting.partition("=")[0].lower() == "core.hookspath" and "=" in setting for setting in settings)


def _git(
    repo: pathlib.Path, *args: str, index: pathlib.Path | None = None, allowed: tuple[int, ...] = (0,)
) -> subprocess.CompletedProcess[bytes]:
    count = os.environ.get("GIT_CONFIG_COUNT", "0")
    if (
        REPOSITORY_NAMES.intersection(os.environ)
        or not _only_hooks_path(os.environ.get("GIT_CONFIG_PARAMETERS"))
        or (
            not re.fullmatch(r"[0-9]{1,3}", count)
            or any(os.environ.get(f"GIT_CONFIG_KEY_{index}", "").lower() not in _HARMLESS_KEYS for index in range(int(count)))
        )
    ):
        raise ValueError(Check.MISTAKE.explain("Gitのリポジトリ選択を上書きする環境変数を解除してから再実行する"))
    result = command.run(
        ["--no-optional-locks", "-c", "core.longpaths=true", *args],
        repo,
        capture_output=True,
        recover_stale_lock=False,
        env=command.repository_environment(GIT_INDEX_FILE=str(index)) if index else None,
    )
    if result.returncode not in allowed:
        raise ValueError(f"git {args[0]}が終了{result.returncode}: {os.fsdecode(result.stderr).strip()}")
    return result


def _line(repo: pathlib.Path, *args: str) -> str:
    return os.fsdecode(_git(repo, *args).stdout).removesuffix("\n")


def _common(repo: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(_line(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve(strict=True)


def _ref_oid(repo: pathlib.Path, ref: str) -> str | None:
    raw = _git(repo, "for-each-ref", "--format=%(refname)%00%(symref)%00%(objectname)", ref).stdout.splitlines()
    for line in raw:
        name, symref, value = line.split(b"\0")
        if name == ref.encode("ascii"):
            if symref:
                raise ValueError(Check.DATA.explain("専用refがシンボリックrefになっている"))
            return registry.oid(value.decode("ascii"))
    return None


def _admin(record: registry.Record) -> pathlib.Path:
    path = paths.contained_target(record.trial.path)
    marker = path / ".git"
    if not registry.regular(marker):
        raise ValueError(Check.DATA.explain("試行のGit参照が通常ファイルではない"))
    locations = _line(path, "rev-parse", "--path-format=absolute", "--absolute-git-dir", "--git-common-dir").split("\n")
    if len(locations) == 2:
        admin, common = (pathlib.Path(location).resolve(strict=True) for location in locations)
    else:
        admin = pathlib.Path(_line(path, "rev-parse", "--absolute-git-dir")).resolve(strict=True)
        common = _common(path)
    if common != record.common or admin.parent != record.common / "worktrees":
        raise ValueError(Check.DATA.explain("試行のGit共通ディレクトリまたは登録が一致しない"))
    reference = admin / "gitdir"
    if not registry.regular(reference):
        raise ValueError(Check.DATA.explain("試行の逆参照が通常ファイルではない"))
    backlink = pathlib.Path(reference.read_text(encoding="utf-8", errors="surrogateescape").rstrip("\n"))
    if not backlink.is_absolute():
        backlink = admin / backlink
    if backlink.resolve(strict=True) != marker.resolve(strict=True):
        raise ValueError(Check.DATA.explain("Git登録から試行への逆参照が一致しない"))
    return admin


def _creation_lock(trial: registry.Trial) -> str:
    return f"atk-trial-creating:{trial.id}"


def _verify_entry(record: registry.Record, repo: pathlib.Path, *, allow_missing: bool = False) -> worktrees.Worktree | None:
    target, ref = record.trial.path, record.trial.ref
    target = paths.contained_target(target).resolve()
    entries = worktrees.list_worktrees(repo, timeout=command.LOCAL_QUERY_TIMEOUT_SECONDS)
    matching = []
    for index, entry in enumerate(entries):
        path = entry.path.resolve()
        if path == target:
            if index == 0 or entry.bare or (entry.prunable and not allow_missing):
                raise ValueError(Check.DATA.explain("主・ベア・所在不明のworktreeは回収しない"))
            matching.append(entry)
        elif path.is_relative_to(target) or (ref is not None and entry.head_ref == ref):
            raise _Retained(Check.DATA.explain("別のworktreeを内包しているか専用refが別のworktreeで使用されている"))
    if len(matching) > 1:
        raise ValueError(Check.DATA.explain("試行のGit登録が複数ある"))
    if not matching:
        return None
    entry = matching[0]
    if (ref is None and not entry.detached) or (ref is not None and entry.head_ref != ref):
        raise ValueError(Check.DATA.explain("試行のHEADが登録時の形式と異なる"))
    return entry


def _repo(record: registry.Record) -> pathlib.Path:
    if _common(record.common) != record.common:
        raise ValueError(Check.DATA.explain("保存したGit共通ディレクトリが別のリポジトリを指す"))
    return record.common


def _ensure_owners_gone(record: registry.Record) -> None:
    if record.owner is not None and record.owner.exists():
        raise _Retained(Check.OWNER.explain("試行の所有プロセスが生存している"))
    if any(consumer.exists() for consumer in record.consumers):
        raise _Retained(Check.OWNER.explain("試行の消費プロセスが生存している"))


def _ensure_available(record: registry.Record) -> None:
    _ensure_owners_gone(record)
    if record.hold and record.phase != "creating":
        raise _Retained(Check.MISTAKE.explain("試行の消費完了が明示されていない"))


def _integrated_branch_refs(repo: pathlib.Path) -> list[str]:
    refs: list[str] = []
    origin_head = _git(repo, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", allowed=(0, 1))
    if origin_head.returncode == 0:
        ref = origin_head.stdout.decode("utf-8", errors="surrogateescape").strip()
        if ref:
            refs.append(ref)
    remotes = _git(repo, "for-each-ref", "--format=%(refname)", "refs/remotes/origin", allowed=(0, 1))
    if remotes.returncode == 0:
        for line in remotes.stdout.decode("utf-8", errors="surrogateescape").splitlines():
            if line and line != "refs/remotes/origin/HEAD" and line not in refs:
                refs.append(line)
    entries = worktrees.list_worktrees(repo, timeout=command.LOCAL_QUERY_TIMEOUT_SECONDS)
    if entries and not entries[0].bare and entries[0].head_ref:
        main_ref = entries[0].head_ref
        if main_ref.startswith("refs/heads/") and not main_ref.startswith(registry.REF_PREFIX) and main_ref not in refs:
            refs.append(main_ref)
    return refs


def _is_integrated_into_tracked_branch(repo: pathlib.Path, head: str) -> bool:
    for ref in _integrated_branch_refs(repo):
        if _git(repo, "merge-base", "--is-ancestor", head, ref, allowed=(0, 1)).returncode == 0:
            return True
    return False


class _InvocationReferences:
    def __init__(self) -> None:
        self._caller = os.getpid()
        self._ancestors: set[str] | None = None

    def __contains__(self, reason: object) -> bool:
        prefix = "外部プロセスが資源を参照中: pid="
        if reason == f"{prefix}{self._caller}":
            return True
        if not isinstance(reason, str) or not reason.startswith(prefix):
            return False
        pid = reason.removeprefix(prefix)
        if not pid.isascii() or not pid.isdecimal() or pid.startswith("0"):
            return False
        if self._ancestors is None:
            self._ancestors = {f"{prefix}{process.pid}" for process in process_identity.parents(psutil.Process())}
        return reason in self._ancestors


def _external_references(path: pathlib.Path) -> str | None:
    resolved = path.resolve()
    own = _InvocationReferences()
    for observed, reason in worktree_usage._external_process_paths(trial=True):
        if observed.is_relative_to(resolved) and reason not in own:
            return reason
    return None


def _ensure_unused(record: registry.Record) -> None:
    path = record.trial.path
    if pathlib.Path.cwd().resolve().is_relative_to(path.resolve()):
        raise ValueError(Check.DATA.explain("呼出元が試行worktree内にいる"))
    resources = assignments.list_resources()
    if resources["errors"]:
        raise ValueError(Check.DATA.explain("レーンの所有登録を確認できない"))
    listed = worktrees.list_worktrees(path)
    protected = {str(listed[0].path)} if listed and not listed[0].bare else set()
    protected.update(item["record"]["worktree"] for item in resources["records"])
    if any(pathlib.Path(other).resolve().is_relative_to(path.resolve()) for other in protected):
        raise ValueError(Check.DATA.explain("レーン・統合先のworktreeは回収しない"))
    inspection = worktree_usage.observe_read_only_activity(listed, trial=True)
    target = worktrees.owning_resolved_worktree(path, inspection.owners)
    reference = inspection.processes.get(target) if target is not None else None
    own = _InvocationReferences()
    if target is not None and reference in own:
        inspection.processes.pop(target)
        if reason := _external_references(path):
            inspection.processes[target] = reason
    if reason := worktree_usage.worktree_activity(path, wait_release=False, read_only=True, inspection=inspection):
        raise ValueError(Check.DATA.explain(reason))


def _complete_creation(file: pathlib.Path, record: registry.Record, repo: pathlib.Path, admin: pathlib.Path) -> registry.Record:
    lock = admin / "locked"
    if not registry.regular(lock) or lock.read_text(encoding="utf-8").rstrip("\n") != _creation_lock(record.trial):
        raise ValueError(Check.DATA.explain("中断した試行の作成ロックが一致しない"))
    if registry.oid(_line(record.trial.path, "rev-parse", "--verify", "HEAD")) != record.initial:
        raise ValueError(Check.DATA.explain("作成中の試行のHEADが初期OIDと異なる"))
    if record.trial.ref is not None and _ref_oid(repo, record.trial.ref) != record.initial:
        raise ValueError(Check.DATA.explain("作成中の専用refが初期OIDと異なる"))
    atomic_file.atomic_write(admin / _PROOF, record.trial.id, fsync=True)
    _git(repo, "worktree", "unlock", "--", str(record.trial.path))
    record = dataclasses.replace(record, phase="ready")
    registry.save(file, record)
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
    discard: bool = False,
) -> registry.Trial:
    root, state = paths.temp_root(), paths.state_root()
    path = paths.contained_target(path)
    if path.relative_to(root).parts[0] in {".sweep", ".sessions", ".sweep-schedule"}:
        raise ValueError(Check.MISTAKE.explain("試行パスがmanaged-tempの状態領域と重なる"))
    owner = owner if owner is not None else process_identity.ProcessIdentity.of(os.getpid())
    if owner is None or not owner.exists():
        raise ValueError(Check.OWNER.explain("作成時の所有プロセスを確認できない"))
    repo = pathlib.Path(repo).resolve(strict=True)
    with sweep_lock.sweep_access(root, state) as locked:
        if not locked:
            raise ValueError(Check.OWNER.explain("managed-tempの掃引中。終了後に再実行する"))
        targets = (registry.load(file).trial.path for file in registry.files(state))
        if any(existing.is_relative_to(path) or path.is_relative_to(existing) for existing in targets):
            raise ValueError(Check.DATA.explain("試行パスが既存の試行と重なる"))
        if registry.exists(path) or not path.parent.is_dir():
            raise ValueError(Check.MISTAKE.explain("既存の親ディレクトリ配下に未存在の試行パスを指定する"))
        common = _common(repo)
        initial = registry.oid(_line(repo, "rev-parse", "--verify", "--end-of-options", base + "^{commit}"))
        trial_id = uuid.uuid4().hex
        trial = registry.Trial(trial_id, path, registry.REF_PREFIX + trial_id if branch else None)
        record = registry.Record(trial, common, initial, owner, consumers, hold, discard=discard)
        if worktrees.owning_worktree(path, worktrees.list_worktrees(repo)) is not None:
            raise ValueError(Check.MISTAKE.explain("別のworktree内に試行worktreeを作らない"))
        if trial.ref is not None and _ref_oid(repo, trial.ref) is not None:
            raise ValueError(Check.DATA.explain("専用refが既に存在する"))
        file = registry.record_file(state, trial.id)
        if registry.exists(file):
            raise ValueError(Check.DATA.explain("試行IDが既に存在する"))
        registry.save(file, record)
        if trial.ref is not None:
            _git(repo, "update-ref", "--no-deref", trial.ref, initial, "0" * len(initial))
        revision = trial.ref.removeprefix("refs/heads/") if trial.ref else initial
        detached = () if trial.ref else ("--detach",)
        _git(repo, "worktree", "add", "--lock", "--reason", _creation_lock(trial), *detached, "--", str(path), revision)
        _complete_creation(file, record, repo, _admin(record))
        return trial


def _prepare(repo: pathlib.Path, trial: registry.Trial, argv: list[str]) -> dict[str, typing.Any]:
    fields = {
        "repo": str(repo),
        "worktree": str(trial.path),
        "branch": (trial.ref or "").removeprefix("refs/heads/"),
        "lane": trial.id,
    }
    observed, code, failure = worktree_procedures.run_procedure(argv, fields, _PREPARE_TIMEOUT)
    if code:
        raise ValueError(
            f"prepare手順が終了{code}: {failure or observed['record_path']}。試行{trial.id}は{trial.path}に残した。"
            f"次の操作: 手順を直し、`atk trial-worktree finish {trial.id} --discard`で回収してから作り直す"
        )
    return observed


def _unprepared(repo: pathlib.Path, trial: registry.Trial) -> str | None:
    reasons = []
    try:
        if worktree_hooks.configured(repo):
            reasons.append("WorktreeCreateフックの設定がある")
    except (OSError, ValueError) as error:
        reasons.append(f"WorktreeCreateフックの設定を読めない（{error}）")
    if (trial.path / _COMMANDS_FILE).is_file():
        reasons.append(f"{_COMMANDS_FILE}がある")
    return "、".join(reasons) or None


def _fail_walk(error: OSError) -> None:
    raise error


def _content_digest(target: pathlib.Path, metadata: os.stat_result) -> bytes:
    if stat.S_ISLNK(metadata.st_mode):
        return hashlib.sha256(os.fsencode(os.readlink(target))).digest()
    if stat.S_ISREG(metadata.st_mode) and not paths.is_link(metadata):
        with target.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").digest()
    raise ValueError(Check.DATA.explain(f"ファイルの実体が不明: {target}"))


@dataclasses.dataclass(frozen=True)
class _Snapshot:
    state: tuple[str, str]
    dirty: bool
    changed: bool = False
    has_submodules: bool = False
    submodule_dirty: bool = False


def _inspect_submodule(sub_path: pathlib.Path, expected_oid: str, *, allow_dirty: bool) -> tuple[bytes, bool]:
    if not registry.exists(sub_path):
        if not allow_dirty:
            raise _Retained(
                Check.DATA.explain("初期OIDからの変更か未追跡のファイルがある。処分の明示または終了確認から7日後の退避を待つ")
            )
        return b"missing\0", True
    metadata = sub_path.lstat()
    if paths.is_link(metadata) or sub_path.is_junction():
        raise ValueError(Check.DATA.explain("追跡ディレクトリがリンクに変化している"))
    if not stat.S_ISDIR(metadata.st_mode):
        raise ValueError(Check.DATA.explain(f"サブモジュールの実体がディレクトリではない: {sub_path}"))
    if not registry.exists(sub_path / ".git"):
        entries = sorted(entry.name for entry in sub_path.iterdir())
        if not entries:
            return b"uninit\0", False
        if not allow_dirty:
            raise _Retained(
                Check.DATA.explain("初期OIDからの変更か未追跡のファイルがある。処分の明示または終了確認から7日後の退避を待つ")
            )
        digest = hashlib.sha256()
        for name in entries:
            digest.update(os.fsencode(name) + b"\0")
        return b"uninit-nonempty\0" + digest.digest(), True
    sub_head = registry.oid(_line(sub_path, "rev-parse", "--verify", "HEAD"))
    sub_status = _git(
        sub_path,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--ignore-submodules=none",
        "--no-renames",
    ).stdout
    sub_dirty = sub_head != expected_oid or bool(sub_status)
    if sub_dirty and not allow_dirty:
        raise _Retained(
            Check.DATA.explain("初期OIDからの変更か未追跡のファイルがある。処分の明示または終了確認から7日後の退避を待つ")
        )
    digest = hashlib.sha256()
    digest.update(sub_head.encode("ascii") + b"\0")
    digest.update(sub_status + b"\0")
    if sub_dirty:
        digest.update(_git(sub_path, "diff", "HEAD").stdout + b"\0")
        for entry in filter(None, sub_status.split(b"\0")):
            if entry[:2] == b"??":
                item = sub_path / os.fsdecode(entry[3:]).rstrip("/")
                try:
                    item_meta = item.lstat()
                except FileNotFoundError:
                    digest.update(b"M")
                else:
                    if not stat.S_ISDIR(item_meta.st_mode):
                        digest.update(f"{item_meta.st_mode:06o}".encode("ascii"))
                        digest.update(_content_digest(item, item_meta))
    return b"init\0" + digest.digest(), sub_dirty


def _snapshot(
    record: registry.Record,
    admin: pathlib.Path,
    *,
    allow_dirty: bool,
    allow_integrated_head: bool = False,
) -> _Snapshot:
    path = record.trial.path
    if any(registry.exists(admin / item) for item in _GIT_OPERATIONS):
        raise _Retained(Check.DATA.explain("試行でGit操作が進行中"))
    index = _git(path, "ls-files", "-v", "--stage", "-z").stdout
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
    head = registry.oid(_line(path, "rev-parse", "--verify", "HEAD"))
    if not allow_dirty and (changed or untracked or (head != record.initial and not allow_integrated_head)):
        raise _Retained(
            Check.DATA.explain("初期OIDからの変更か未追跡のファイルがある。処分の明示または終了確認から7日後の退避を待つ")
        )
    submodule_digests: list[bytes] = []
    submodule_dirty = False
    for sub_path, expected_oid in submodules:
        sub_digest, sub_is_dirty = _inspect_submodule(sub_path, expected_oid, allow_dirty=allow_dirty)
        submodule_digests.append(os.fsencode(sub_path.relative_to(path)) + b"\0" + sub_digest)
        submodule_dirty = submodule_dirty or sub_is_dirty
    tracked_paths = set(tracked)
    submodule_paths = {sub_path for sub_path, _oid in submodules}
    tracked_dirs = {parent for item in (*tracked, *submodule_paths) for parent in item.parents if parent.is_relative_to(path)}
    covered_paths = set(covered)
    covered_dirs = {parent for item in covered for parent in item.parents if parent.is_relative_to(path)}
    extra: list[bytes] = []
    for directory, subdirs, files in os.walk(path, onerror=_fail_walk):
        parent = pathlib.Path(directory)
        names = {entry.casefold() for entry in (*subdirs, *files)}
        if parent != path and (".git" in names or {"head", "objects", "refs"} <= names):
            raise _Retained(Check.DATA.explain("試行に入れ子のGitリポジトリがある"))
        subdir_set = set(subdirs)
        kept_subdirs: list[str] = []
        for name in (*subdirs, *files):
            child = parent / name
            is_dir = name in subdir_set
            if is_dir and child.is_junction():
                raise ValueError(Check.DATA.explain("試行の中にジャンクションがある"))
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
                    raise _Retained(Check.DATA.explain("Gitが示さない未追跡の内容（空のディレクトリなど）を含む"))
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
    for item in (*tracked, *untracked):
        try:
            metadata = item.lstat()
        except FileNotFoundError:
            digest.update(b"M")
            continue
        digest.update(f"{metadata.st_mode:06o}".encode("ascii"))
        digest.update(_content_digest(item, metadata))
    return _Snapshot(
        (head, digest.hexdigest()),
        bool(status) or submodule_dirty,
        changed or bool(untracked),
        bool(submodules),
        submodule_dirty,
    )


def _proof_matches(admin: pathlib.Path, trial: registry.Trial) -> bool:
    proof = admin / _PROOF
    return registry.exists(proof) and registry.regular(proof) and proof.read_text(encoding="ascii") == trial.id


def _operates_on(admin: pathlib.Path, ref: str) -> bool:
    for name in ("rebase-merge/head-name", "rebase-apply/head-name", "BISECT_START"):
        entry = admin / name
        if not registry.exists(entry):
            continue
        if not registry.regular(entry):
            return True
        if entry.read_text(encoding="utf-8", errors="surrogateescape").strip() in (ref, ref.removeprefix("refs/heads/")):
            return True
    return False


def _require_private_ref(
    repo: pathlib.Path, ref: str, *, own_admin: pathlib.Path | None = None, expected_oid: str | None = None
) -> None:
    administration = repo / "worktrees"
    admins = [repo, *administration.iterdir()] if registry.exists(administration) else [repo]
    for admin in admins[1:]:
        for name in ("HEAD", "gitdir"):
            entry = admin / name
            if not registry.regular(entry) or not entry.read_bytes().strip():
                raise ValueError(Check.DATA.explain("別のworktreeのGit登録が不明なため専用refを回収しない"))
    if any(_operates_on(admin, ref) for admin in admins if admin != own_admin):
        raise ValueError(Check.DATA.explain("別のworktreeで専用refを対象とするGit操作中のため専用refを回収しない"))
    references = _git(repo, "for-each-ref", "--format=%(refname)%00%(symref)%00%(upstream)%00%(objectname)").stdout
    target = ref.encode("ascii")
    actual = None
    for line in references.splitlines():
        name, symref, upstream, oid = line.split(b"\0")
        if target in (symref, upstream):
            raise _Retained(Check.DATA.explain("別のrefまたはupstreamが専用refを参照している"))
        if expected_oid is not None and name == target:
            if symref:
                raise ValueError(Check.DATA.explain("専用refがシンボリックrefになっている"))
            actual = registry.oid(oid.decode("ascii"))
    if expected_oid is not None and actual != expected_oid:
        raise ValueError(Check.DATA.explain("専用refが試行のHEADと一致しない"))
    branch = ref.removeprefix("refs/heads/")
    if _git(repo, "config", "--get-regexp", rf"^branch\.{re.escape(branch)}\.", allowed=(0, 1)).returncode == 0:
        raise ValueError(Check.DATA.explain("専用refにブランチ設定があるため回収しない"))


def _delete_ref(repo: pathlib.Path, ref: str, expected: str) -> None:
    actual = _ref_oid(repo, ref)
    if actual is None:
        return
    if actual != expected:
        raise _Retained(Check.DATA.explain("専用refが記録したOIDから変化した"))
    _require_private_ref(repo, ref)
    uses = _line(repo, "for-each-ref", "--format=%(refname) %(worktreepath)", ref)
    if any(line.startswith(ref + " ") and line != ref + " " for line in uses.splitlines()):
        raise ValueError(Check.DATA.explain("専用refが別のworktreeで使用中"))
    _git(repo, "update-ref", "--no-deref", "-d", ref, expected)


def _archive_place(file: pathlib.Path, record: registry.Record) -> tuple[pathlib.Path, str, int, dict[str, str]]:
    ref = _ARCHIVE_PREFIX + record.trial.id
    expires = int(time.time()) + _ARCHIVE_DAYS * 86400
    saved_location = {
        "ref": ref,
        "expires": display_time.format_display_time(expires),
        "restore": (
            f"atk trial-worktree create <managed-temp内の未作成のパス> --repo {shlex.quote(str(record.common))} --base {ref}"
        ),
    }
    return file.parent.parent / "trial-archives" / file.name, ref, expires, saved_location


def _archive_tip(file: pathlib.Path, record: registry.Record, tip: str) -> dict[str, str]:
    manifest, ref, expires, saved_location = _archive_place(file, record)
    existing = _ref_oid(record.common, ref)
    if existing not in (None, tip):
        # ディレクトリがある間に作った控えは、試行の先端を親に持ち、未コミットの差分も含む。 pyfltr: allow-comment(判断の理由)
        if _git(record.common, "merge-base", "--is-ancestor", tip, existing, allowed=(0, 1)).returncode:
            raise _Retained(Check.DATA.explain("既存の控えが試行と一致しない"))
        tip = existing
    atomic_file.atomic_write(manifest, json.dumps({"common": str(record.common), "oid": tip, "expires": expires}), fsync=True)
    if existing is None:
        _git(record.common, "update-ref", "--no-deref", ref, tip, "0" * len(tip))
    return saved_location


def _archive(file: pathlib.Path, record: registry.Record, head: str) -> dict[str, str]:
    trial = record.trial
    path = trial.path
    manifest, ref, expires, saved_location = _archive_place(file, record)
    index = _admin(record) / ("atk-index-" + uuid.uuid4().hex)
    try:
        staged = registry.oid(_line(path, "write-tree"))
        _git(path, "read-tree", staged, index=index)
        _git(path, "add", "-A", index=index)
        tree = registry.oid(_git(path, "write-tree", index=index).stdout.decode().strip())
    finally:
        index.unlink(missing_ok=True)
    existing = _ref_oid(path, ref)
    if existing:
        saved = json.loads(manifest.read_text(encoding="utf-8")) if registry.regular(manifest) else {}
        if (
            saved.get("oid") != existing
            or saved.get("staged") != staged
            or _line(path, "rev-parse", existing + "^{tree}") != tree
            or _line(path, "rev-parse", existing + "^") != head
        ):
            raise _Retained(Check.DATA.explain("既存の控えが試行と一致しない"))
        saved["expires"] = expires
        atomic_file.atomic_write(manifest, json.dumps(saved), fsync=True)
        return saved_location
    parents = ["-p", head]
    if staged not in (tree, _line(path, "rev-parse", head + "^{tree}")):
        parents.extend(["-p", registry.oid(_line(path, "commit-tree", staged, "-p", head, "-m", "Trial index"))])
    oid = registry.oid(_line(path, "commit-tree", tree, *parents, "-m", "Trial " + trial.id))
    data = {"common": str(record.common), "oid": oid, "staged": staged, "expires": expires}
    atomic_file.atomic_write(manifest, json.dumps(data), fsync=True)
    _git(path, "update-ref", "--no-deref", ref, oid, "0" * len(oid))
    return saved_location


def _expire_archives(state: pathlib.Path) -> None:
    for file in (state / ".sweep" / "trial-archives").glob("*.json"):
        try:
            if not registry.ID.fullmatch(file.stem) or not registry.regular(file):
                continue
            if registry.exists(registry.record_file(state, file.stem)):
                continue
            data = json.loads(file.read_text(encoding="utf-8"))
            if time.time() < data["expires"]:
                continue
            common = pathlib.Path(data["common"])
            if common.is_absolute() and not registry.exists(common):
                file.unlink()
                continue
            if not common.is_absolute() or _common(common) != common:
                continue
            ref = _ARCHIVE_PREFIX + file.stem
            if _ref_oid(common, ref) is not None:
                _git(common, "update-ref", "--no-deref", "-d", ref, registry.oid(data["oid"]))
            file.unlink()
        except _RECOVERY_ERRORS:
            continue


def _registered_head(repo: pathlib.Path, path: pathlib.Path) -> str:
    for block in _line(repo, "worktree", "list", "--porcelain").split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        if pathlib.Path(fields["worktree"]).resolve() == path.resolve():
            return registry.oid(fields["HEAD"])
    raise ValueError(Check.DATA.explain("試行のGit登録のHEADを確認できない"))


def _recover_missing(file: pathlib.Path, record: registry.Record, repo: pathlib.Path) -> Result:
    trial = record.trial
    entry = _verify_entry(record, repo, allow_missing=True)
    if entry is not None and entry.locked and record.phase != "creating":
        raise _Retained(Check.DATA.explain("Gitでロック中"))
    if trial.ref is not None:
        tip = _ref_oid(repo, trial.ref)
    else:
        tip = _registered_head(repo, trial.path) if entry is not None else None
    archive = None
    if tip is not None and (record.snapshot is None or record.snapshot[0] != tip):
        archive = _archive_tip(file, record, tip)
    if entry is not None:
        force = ("--force", "--force") if entry.locked else ("--force",)
        _git(repo, "worktree", "remove", *force, "--", str(trial.path))
    if trial.ref is not None and tip is not None:
        _delete_ref(repo, trial.ref, tip)
    file.unlink()
    return Result(trial.path, True, archive=archive)


def _recover(file: pathlib.Path, record: registry.Record, *, discard: bool = False) -> Result:
    trial = record.trial
    _ensure_owners_gone(record)
    missing = not registry.exists(trial.path)
    if missing and not registry.exists(record.common):
        file.unlink()
        return Result(trial.path, True)
    if record.inactive_since is None and (missing or record.phase == "ready"):
        record = dataclasses.replace(record, inactive_since=int(time.time()))
        registry.save(file, record)
    expired = record.inactive_since is not None and time.time() - record.inactive_since >= paths.MAX_AGE_DAYS * 86400
    repo = _repo(record)
    if missing and (expired or discard):
        return _recover_missing(file, record, repo)
    archive = None
    entry = _verify_entry(record, repo)
    if entry is None:
        _ensure_available(record)
    if entry is not None:
        _ensure_unused(record)
        admin = _admin(record)
        if record.phase == "creating":
            record = dataclasses.replace(record, hold=False)
            if entry.locked:
                _snapshot(record, admin, allow_dirty=False)
                record = _complete_creation(file, record, repo, admin)
                entry = _verify_entry(record, repo)
            elif _proof_matches(admin, trial):
                record = dataclasses.replace(record, phase="ready")
        if entry is None or not _proof_matches(admin, trial):
            raise _Retained(Check.OWNER.explain("試行所有の証拠が一致しない"))
        if record.phase == "creating":
            raise ValueError(Check.OWNER.explain("試行の作成完了を確認できない"))
        head_oid = registry.oid(_line(trial.path, "rev-parse", "--verify", "HEAD"))
        integrated = _is_integrated_into_tracked_branch(repo, head_oid)
        if expired and not (discard or record.discard):
            snap = _snapshot(record, admin, allow_dirty=True)
            if snap.submodule_dirty:
                raise _Retained(Check.DATA.explain("サブモジュールに変更がある"))
        elif record.hold:
            if not integrated:
                raise _Retained(Check.MISTAKE.explain("試行の消費完了が明示されていない"))
            try:
                snap = _snapshot(record, admin, allow_dirty=False, allow_integrated_head=True)
            except _Retained as error:
                raise _Retained(Check.MISTAKE.explain("試行の消費完了が明示されていない")) from error
            record = dataclasses.replace(record, hold=False)
        else:
            allow_dirty = discard or record.discard or record.snapshot is not None
            snap = _snapshot(record, admin, allow_dirty=allow_dirty, allow_integrated_head=integrated)
        snapshot, dirty = snap.state, snap.dirty
        if record.snapshot is not None and record.snapshot != snapshot:
            raise _Retained(Check.DATA.explain("試行が記録した処分状態から変化した"))
        if trial.ref is not None:
            _require_private_ref(repo, trial.ref, own_admin=admin, expected_oid=snapshot[0])
        # 明示の処分は、打ち間違いや失敗の見落としから戻せるよう控えを残す。
        # 作成時の使い捨ての宣言だけなら、壊した差分が溜まらないよう残さない。
        # pyfltr: allow-comment(判断の理由)
        unsaved = discard and (snap.changed or (snapshot[0] != record.initial and not integrated))
        if unsaved or (expired and not (discard or record.discard)):
            try:
                archive = _archive(file, record, snapshot[0])
            except _RECOVERY_ERRORS as error:
                raise _Retained(Check.DATA.explain("試行の控えを保存できない")) from error
            if snap.submodule_dirty:
                archive["omitted"] = "サブモジュール内の変更は控えに含まれない"
        if entry.locked:
            if record.snapshot is None and (discard or record.discard):
                registry.save(file, dataclasses.replace(record, snapshot=snapshot))
            raise _Retained(Check.DATA.explain("Gitでロック中"))
        if record.phase != "removing":
            record = dataclasses.replace(record, phase="removing", owner=None, hold=False, snapshot=snapshot)
            registry.save(file, record)
        _ensure_available(record)
        current = _verify_entry(record, repo)
        if current != entry or _admin(record) != admin or not _proof_matches(admin, trial):
            raise ValueError(Check.DATA.explain("処分前に試行のGit登録が変化した"))
        _ensure_unused(record)
        if _snapshot(record, admin, allow_dirty=True).state != record.snapshot:
            raise ValueError(Check.DATA.explain("処分直前に試行の状態が変化した"))
        if trial.ref is not None and _ref_oid(repo, trial.ref) != snapshot[0]:
            raise ValueError(Check.DATA.explain("処分直前に専用refが変化した"))
        force = ("--force", "--force") if snap.has_submodules else (("--force",) if dirty else ())
        _git(repo, "worktree", "remove", *force, "--", str(trial.path))
    elif reason := _external_references(trial.path):
        raise ValueError(Check.DATA.explain(reason))
    if registry.exists(trial.path) or _verify_entry(record, repo) is not None:
        raise _Retained(Check.DATA.explain("試行のパスまたはGit登録が残っている"))
    if record.phase == "ready":
        if trial.ref is not None and _ref_oid(repo, trial.ref) is not None:
            raise _Retained(Check.DATA.explain("Git登録がなく専用refの帰属を確認できない"))
    elif trial.ref is not None:
        _delete_ref(repo, trial.ref, record.snapshot[0] if record.snapshot is not None else record.initial)
    file.unlink()
    return Result(trial.path, True, archive=archive)


def retry_locked(state_root: pathlib.Path, *, retained: dict[str, str] | None = None) -> list[Result]:
    results = []
    _expire_archives(state_root)
    for file in registry.files(state_root):
        path = file
        try:
            record = registry.load(file)
            path = record.trial.path
            results.append(_recover(file, record))
        except _RECOVERY_ERRORS as error:
            results.append(Result(path, False, str(error)))
            if retained is not None:
                retained[file.stem] = str(error) if isinstance(error, _Retained) else "利用・所有または処分条件を確認できない"
    return results


def retry() -> list[dict[str, str | bool]]:
    root, state = paths.temp_root(), paths.state_root()
    with sweep_lock.sweep_access(root, state) as locked:
        if not locked:
            return []
        results = retry_locked(state)
    return [{"path": str(result.path), "removed": result.removed, "reason": result.reason} for result in results]


def retry_for_sweep(state_root: pathlib.Path) -> list[pathlib.Path]:
    retained: dict[str, str] = {}
    results = retry_locked(state_root, retained=retained)
    registry.save_sweep(state_root, retained)
    return [result.path for result in results if result.removed]


def _caller_is(owner: process_identity.ProcessIdentity) -> bool:
    caller = psutil.Process()
    return owner.matches(caller) or any(owner.matches(process) for process in process_identity.parents(caller))


def _resolve_finish_record(state: pathlib.Path, identifier: str) -> pathlib.Path:
    if registry.ID.fullmatch(identifier):
        return registry.record_file(state, identifier)
    try:
        target = paths.contained_target(identifier)
    except ValueError, paths.ManagedTempError:
        target = None
    if target is not None:
        found = registry.find_by_path(state, target)
        if found is not None:
            return found
    raise ValueError(
        Check.MISTAKE.explain(
            f"試行IDが不正、または登録済みの試行パスではない: {identifier}。"
            "createが返した32桁の16進IDか登録済みの試行パスを指定する"
            f"（確認: `git worktree list` または {registry.directory(state)}）"
        )
    )


def finish(
    trial_id: str, *, discard: bool = False, consumed: bool = False, expected_path: pathlib.Path | None = None
) -> Result:
    root, state = paths.temp_root(), paths.state_root()
    path: pathlib.Path | None = None
    with sweep_lock.sweep_access(root, state) as locked:
        if not locked:
            return Result(pathlib.Path(trial_id), False, "managed-tempの掃引中。終了後に再実行する")
        file = _resolve_finish_record(state, trial_id)
        path = file
        try:
            record = registry.load(file)
            path = record.trial.path
            if expected_path is not None and paths.contained_target(expected_path) != path:
                raise ValueError(Check.DATA.explain("試行IDの登録パスが期待した試行パスと異なる"))
            if record.owner is not None and record.owner.exists() and not _caller_is(record.owner):
                raise ValueError(Check.OWNER.explain("別の所有プロセスが試行を使用している"))
            if record.hold and not consumed:
                raise ValueError(Check.MISTAKE.explain("試行の消費完了を明示する"))
            if record.phase != "creating":
                record = dataclasses.replace(record, owner=None, hold=False)
                registry.save(file, record)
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
    start.add_argument(
        "--hold", action="store_true", help="消費完了はfinish --consumedで示す。変更は終了確認から7日後に30日間の控えへ移す。"
    )
    start.add_argument(
        "--discard", action="store_true", help="試行内の変更・未追跡ファイル・合成コミットを、finishが無くても捨ててよい。"
    )
    start.add_argument(
        "--commands-file",
        type=pathlib.Path,
        help="atk lane createと同じ手順ファイルの絶対パス。作成後にprepare手順だけを実行する。",
    )
    start.add_argument("--owner-pid", type=int, help="所有プロセスのPID。省略すると祖先の対話CLI本体。")
    end = help_text.add_command(children, "finish", **help_text.HELP["atk trial-worktree finish"])
    end.add_argument("trial_id", metavar="ID_OR_PATH", help="createが返した32桁の16進id、または登録済みの作成先パス。")
    end.add_argument(
        "--discard",
        action="store_true",
        help="試行内の変更・未追跡ファイル・合成コミットがあっても回収する。内容は30日間の控えに残す。",
    )
    end.add_argument("--consumed", action="store_true", help="--holdで作った試行の消費完了を示す。")
    end.add_argument("--expected-path", type=pathlib.Path, help="IDの取り違えを防ぐため、試行のパスを照合する。")


def _default_owner(owner_pid: int | None) -> process_identity.ProcessIdentity:
    if owner_pid is not None:
        owner = process_identity.ProcessIdentity.of(owner_pid)
    else:
        host = session_activity.host_process()
        owner = host.identity if host is not None else None
    if owner is None:
        raise ValueError(Check.MISTAKE.explain("所有プロセスを確認できない。試行を使い続けるプロセスを--owner-pidで指定する"))
    return owner


def dispatch(args: argparse.Namespace) -> int:
    try:
        if args.trial_worktree_subcommand == "create":
            repo = (args.repo if args.repo is not None else pathlib.Path.cwd()).resolve()
            argv = worktree_procedures.commands(args.commands_file).get("prepare")
            trial = create(
                repo,
                args.path,
                base=args.base,
                branch=args.branch,
                hold=args.hold,
                owner=_default_owner(args.owner_pid),
                discard=args.discard,
            )
            created: dict[str, typing.Any] = {"id": trial.id, "path": str(trial.path), "ref": trial.ref}
            if argv:
                created["prepare"] = _prepare(repo, trial, argv)
            print(json.dumps(created, ensure_ascii=False))
            if not argv and (reason := _unprepared(repo, trial)):
                outcome.report_warning(
                    f"プロジェクトの作成後の準備は実行していない: {reason}",
                    next_action="準備のコマンド（WorktreeCreateフックが呼ぶスクリプトなど）を試行worktreeへ実行するか、"
                    "finishで回収してから、prepare手順を持つ手順ファイルを--commands-fileに指定して作り直す",
                )
            return 0
        result = finish(args.trial_id, discard=args.discard, consumed=args.consumed, expected_path=args.expected_path)
        output: dict[str, typing.Any] = {"path": str(result.path), "removed": result.removed, "reason": result.reason}
        if result.archive is not None:
            output["archive"] = result.archive
        print(json.dumps(output, ensure_ascii=False))
        if result.removed:
            return 0
    except _RECOVERY_ERRORS as error:
        print(str(error), file=sys.stderr)
    return 1
