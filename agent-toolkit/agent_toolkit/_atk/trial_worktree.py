from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import pathlib
import sys
import time
import typing
import uuid

import psutil

from agent_toolkit._atk import trial_archive, trial_git, trial_snapshot
from agent_toolkit._atk.managed_temp import paths, permissions, removal, sweep_lock
from agent_toolkit._atk.managed_temp import trial_registry as registry
from agent_toolkit._atk.managed_temp.errors import ManagedTempPermissionError
from agent_toolkit._common import atomic_file, process_identity, session_activity, worktree_hooks
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command, worktrees
lazy from agent_toolkit._atk import help_text, outcome, worktree_procedures, worktree_usage
lazy from agent_toolkit._atk.wi import assignments

_PROOF = "atk-trial-owner"
_PREPARE_TIMEOUT = 600
_SWEEPING = "managed-tempの掃引が終わらず、何も変えていない。次の操作: 時間をおいて同じコマンドを再実行する"


@dataclasses.dataclass(frozen=True)
class Result:
    path: pathlib.Path
    removed: bool
    reason: str = ""
    archive: dict[str, str] | None = None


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
            raise trial_git.Retained(Check.DATA.explain("別のworktreeを内包しているか専用refが別のworktreeで使用されている"))
    if len(matching) > 1:
        raise ValueError(Check.DATA.explain("試行のGit登録が複数ある"))
    if not matching:
        return None
    entry = matching[0]
    if (ref is None and not entry.detached) or (ref is not None and entry.head_ref != ref):
        raise ValueError(Check.DATA.explain("試行のHEADが登録時の形式と異なる"))
    return entry


def _repo(record: registry.Record) -> pathlib.Path:
    if trial_git.common(record.common) != record.common:
        raise ValueError(Check.DATA.explain("保存したGit共通ディレクトリが別のリポジトリを指す"))
    return record.common


def _ensure_owners_gone(record: registry.Record) -> None:
    if record.owner is not None and record.owner.exists():
        raise trial_git.Retained(Check.OWNER.explain("試行の所有プロセスが生存している"))
    if any(consumer.exists() for consumer in record.consumers):
        raise trial_git.Retained(Check.OWNER.explain("試行の消費プロセスが生存している"))


def _ensure_available(record: registry.Record) -> None:
    _ensure_owners_gone(record)
    if record.hold and record.phase != "creating":
        raise trial_git.Retained(Check.MISTAKE.explain("試行の消費完了が明示されていない"))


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


def _ensure_caller_outside(path: pathlib.Path) -> None:
    if pathlib.Path.cwd().resolve().is_relative_to(path.resolve()):
        raise ValueError(Check.DATA.explain("呼出元が試行worktree内にいる"))


def _ensure_unused(record: registry.Record) -> None:
    path = record.trial.path
    _ensure_caller_outside(path)
    resources = assignments.list_resources()
    if resources["errors"]:
        raise ValueError(Check.DATA.explain("レーンの所有登録を確認できない"))
    listed = worktrees.list_worktrees(record.common)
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
    if registry.oid(trial_git.line(record.trial.path, "rev-parse", "--verify", "HEAD")) != record.initial:
        raise ValueError(Check.DATA.explain("作成中の試行のHEADが初期OIDと異なる"))
    if record.trial.ref is not None and trial_git.ref_oid(repo, record.trial.ref) != record.initial:
        raise ValueError(Check.DATA.explain("作成中の専用refが初期OIDと異なる"))
    atomic_file.atomic_write(admin / _PROOF, record.trial.id, fsync=True)
    trial_git.git(repo, "worktree", "unlock", "--", str(record.trial.path))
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
    # 待つ間に進んだコミットから作らない。 pyfltr: allow-comment(判断の理由)
    initial = registry.oid(trial_git.line(repo, "rev-parse", "--verify", "--end-of-options", base + "^{commit}"))
    with sweep_lock.wait_sweep_access(root, state) as locked:
        if not locked:
            raise ValueError(Check.OWNER.explain(_SWEEPING))
        targets = (registry.load(file).trial.path for file in registry.files(state))
        if any(existing.is_relative_to(path) or path.is_relative_to(existing) for existing in targets):
            raise ValueError(Check.DATA.explain("試行パスが既存の試行と重なる"))
        if registry.exists(path) or not path.parent.is_dir():
            raise ValueError(Check.MISTAKE.explain("既存の親ディレクトリ配下に未存在の試行パスを指定する"))
        common = trial_git.common(repo)
        trial_id = uuid.uuid4().hex
        trial = registry.Trial(trial_id, path, registry.REF_PREFIX + trial_id if branch else None)
        record = registry.Record(trial, common, initial, owner, consumers, hold, discard=discard)
        if worktrees.owning_worktree(path, worktrees.list_worktrees(repo)) is not None:
            raise ValueError(Check.MISTAKE.explain("別のworktree内に試行worktreeを作らない"))
        if trial.ref is not None and trial_git.ref_oid(repo, trial.ref) is not None:
            raise ValueError(Check.DATA.explain("専用refが既に存在する"))
        file = registry.record_file(state, trial.id)
        if registry.exists(file):
            raise ValueError(Check.DATA.explain("試行IDが既に存在する"))
        registry.save(file, record)
        if trial.ref is not None:
            trial_git.git(repo, "update-ref", "--no-deref", trial.ref, initial, "0" * len(initial))
        revision = trial.ref.removeprefix("refs/heads/") if trial.ref else initial
        detached = () if trial.ref else ("--detach",)
        trial_git.git(
            repo, "worktree", "add", "--lock", "--reason", _creation_lock(trial), *detached, "--", str(path), revision
        )
        _complete_creation(file, record, repo, trial_git.admin_directory(record))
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
    if (trial.path / worktree_procedures.PROJECT_FILE).is_file():
        reasons.append(f"{worktree_procedures.PROJECT_FILE}がある")
    return "、".join(reasons) or None


def _proof_matches(admin: pathlib.Path, trial: registry.Trial) -> bool:
    proof = admin / _PROOF
    return registry.exists(proof) and registry.regular(proof) and proof.read_text(encoding="ascii") == trial.id


def _directory_id(path: pathlib.Path) -> tuple[int, int]:
    metadata = path.lstat()
    return metadata.st_dev, metadata.st_ino


def _restore_permissions(path: pathlib.Path) -> None:
    # 所有者の違うファイルがあっても、親のディレクトリに書ければ消せるため、可否はGitの削除に任せる。
    # pyfltr: allow-comment(外部制約)
    with contextlib.suppress(ManagedTempPermissionError):
        permissions.prepare_tree(path)


def _check_archive(record: registry.Record, detached: tuple[str, ...]) -> None:
    if record.snapshot is not None and not record.discard and (unsaved := trial_archive.missing(record, detached)):
        raise trial_git.Retained(
            Check.DATA.explain(
                f"処分を決めた後に、試行の中のコミット{', '.join(unsaved)}がどのrefからもたどれなくなった。"
                "`git branch <名前> <OID>`でブランチを付けてから、同じfinishを再実行する"
            )
        )


def _recover_missing(file: pathlib.Path, record: registry.Record, repo: pathlib.Path, *, discard: bool) -> Result:
    trial = record.trial
    entry = _verify_entry(record, repo, allow_missing=True)
    if entry is not None and entry.locked and record.phase != "creating":
        raise trial_git.Retained(Check.DATA.explain("Gitでロック中"))
    if trial.ref is not None:
        tip = trial_git.ref_oid(repo, trial.ref)
    else:
        tip = trial_git.registered_head(repo, trial.path) if entry is not None else None
    archive = None
    detached = ()
    omitted = frozenset()
    has_modules = False
    if entry is not None:
        name = trial_git.registered_name(repo, trial.path)
        has_modules = registry.exists(repo / "worktrees" / name / "modules")
        if tip is None:
            raise trial_git.Retained(Check.DATA.explain("試行の先端を確認できない"))
        detached = trial_git.detached_commits(record, name, tip)
        _check_archive(record, detached)
        omitted = trial_snapshot.local_submodule_commits(
            record, repo / "worktrees" / name, [], allow_dirty=discard or record.snapshot is not None
        )
        if record.snapshot is not None and not omitted <= (record.contents or frozenset()):
            raise trial_git.Retained(Check.DATA.explain("処分を決めた後にサブモジュールのコミットが変化した"))
    if tip is not None and (record.snapshot is None or record.snapshot[0] != tip or (record.discard and detached)):
        archive = trial_archive.archive_tip(file, record, tip, detached)
        if omitted:
            archive["omitted"] = "サブモジュール内の変更は控えに含まれない"
    elif discard:
        archive = trial_archive.saved(file, record, detached)
        if archive is not None and has_modules:
            archive["omitted"] = "サブモジュール内の変更は控えに含まれない"
    if entry is not None:
        force = ("--force", "--force") if entry.locked else ("--force",)
        trial_git.git(repo, "worktree", "remove", *force, "--", str(trial.path))
    if trial.ref is not None and tip is not None:
        trial_git.delete_ref(repo, trial.ref, tip)
    file.unlink()
    return Result(trial.path, True, archive=archive)


def _only_registration_left(record: registry.Record, repo: pathlib.Path) -> bool:
    return (
        record.phase == "removing"
        and record.snapshot is not None
        and _verify_entry(record, repo, allow_missing=True) is not None
        and trial_git.registered_head(repo, record.trial.path) == record.snapshot[0]
    )


def _nothing_removed(record: registry.Record, repo: pathlib.Path) -> bool:
    if not registry.exists(record.trial.path / ".git") or _verify_entry(record, repo, allow_missing=True) is None:
        return False
    return trial_snapshot.take(record, trial_git.admin_directory(record), allow_dirty=True).state == record.snapshot


def _resume_removal(file: pathlib.Path, record: registry.Record, repo: pathlib.Path, *, discard: bool) -> Result:
    trial = record.trial
    entry = _verify_entry(record, repo, allow_missing=True)
    if entry is not None:
        _ensure_unused(record)
        if entry.locked:
            raise trial_git.Retained(Check.DATA.explain("Gitでロック中"))
        name = trial_git.registered_name(repo, trial.path)
        admin = repo / "worktrees" / name
        if not _proof_matches(admin, trial):
            raise trial_git.Retained(Check.OWNER.explain("試行所有の証拠が一致しない"))
        trial_snapshot.require_no_operation(admin)
        tip = trial_git.registered_head(repo, trial.path)
        _check_archive(record, trial_git.detached_commits(record, name, tip))
        trial_snapshot.require_recorded_indexes(record, admin)
        trial_snapshot.require_recorded(record, trial_snapshot.local_submodule_commits(record, admin, [], allow_dirty=True))
        if trial.ref is not None:
            trial_git.require_private_ref(repo, trial.ref, own_admin=admin, expected_oid=tip)
    else:
        _ensure_caller_outside(trial.path)
        if reason := _external_references(trial.path):
            raise ValueError(Check.DATA.explain(reason))
        tip = trial_git.ref_oid(repo, trial.ref) if trial.ref is not None else None
    if tip is not None and (record.snapshot is None or tip != record.snapshot[0]):
        raise trial_git.Retained(Check.DATA.explain("処分を決めた後に試行の先端が変化した"))
    _restore_permissions(trial.path)
    trial_snapshot.require_recorded_leftover(record)
    removal.remove_tree(trial.path)
    record = dataclasses.replace(record, directory=None)
    registry.save(file, record)
    return _recover_missing(file, record, repo, discard=discard)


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
    if missing and record.directory is not None:
        record = dataclasses.replace(record, directory=None)
        registry.save(file, record)
    repo = _repo(record)
    if missing and (expired or discard or _only_registration_left(record, repo)):
        return _recover_missing(file, record, repo, discard=discard)
    if (
        not missing
        and record.phase == "removing"
        and record.directory == _directory_id(trial.path)
        and not _nothing_removed(record, repo)
    ):
        return _resume_removal(file, record, repo, discard=discard)
    archive = None
    entry = _verify_entry(record, repo)
    if entry is None:
        _ensure_available(record)
    if entry is not None:
        _ensure_unused(record)
        admin = trial_git.admin_directory(record)
        if record.phase == "creating":
            record = dataclasses.replace(record, hold=False)
            if entry.locked:
                trial_snapshot.take(record, admin, allow_dirty=False)
                record = _complete_creation(file, record, repo, admin)
                entry = _verify_entry(record, repo)
            elif _proof_matches(admin, trial):
                record = dataclasses.replace(record, phase="ready")
        if entry is None or not _proof_matches(admin, trial):
            raise trial_git.Retained(Check.OWNER.explain("試行所有の証拠が一致しない"))
        if record.phase == "creating":
            raise ValueError(Check.OWNER.explain("試行の作成完了を確認できない"))
        head_oid = registry.oid(trial_git.line(trial.path, "rev-parse", "--verify", "HEAD"))
        integrated = trial_git.is_integrated(repo, head_oid)
        declared = discard or record.discard
        if expired or (not record.hold and (declared or record.snapshot is not None)):
            _restore_permissions(trial.path)
            snap = trial_snapshot.take(record, admin, allow_dirty=True)
            if expired and not declared and snap.submodule_dirty:
                raise trial_git.Retained(Check.DATA.explain("サブモジュールに変更がある"))
        elif record.hold:
            if not integrated:
                raise trial_git.Retained(Check.MISTAKE.explain("試行の消費完了が明示されていない"))
            try:
                snap = trial_snapshot.take(record, admin, allow_dirty=False, allow_integrated_head=True)
            except trial_git.Retained as error:
                raise trial_git.Retained(Check.MISTAKE.explain("試行の消費完了が明示されていない")) from error
            record = dataclasses.replace(record, hold=False)
        else:
            snap = trial_snapshot.take(record, admin, allow_dirty=False, allow_integrated_head=integrated)
        snapshot, dirty = snap.state, snap.dirty
        if record.snapshot is not None:
            if record.snapshot != snapshot:
                raise trial_git.Retained(Check.DATA.explain("試行が記録した処分状態から変化した"))
            trial_snapshot.require_recorded(record, snap.contents)
        _check_archive(record, snap.detached)
        if trial.ref is not None:
            trial_git.require_private_ref(repo, trial.ref, own_admin=admin, expected_oid=snapshot[0])
        # 明示の処分は、打ち間違いや失敗の見落としから戻せるよう控えを残す。
        # 作成時の使い捨ての宣言だけなら、壊した差分が溜まらないよう残さない。
        # pyfltr: allow-comment(判断の理由)
        unsaved = discard and (
            snap.changed or snap.detached or snap.submodule_dirty or (snapshot[0] != record.initial and not integrated)
        )
        if unsaved or (expired and not declared):
            try:
                archive = trial_archive.archive(file, record, snapshot[0], snap.detached)
            except trial_git.RECOVERY_ERRORS as error:
                raise trial_git.Retained(Check.DATA.explain("試行の控えを保存できない")) from error
            if snap.submodule_dirty:
                archive["omitted"] = "サブモジュール内の変更は控えに含まれない"
        if entry.locked:
            if record.snapshot is None and declared:
                registry.save(file, dataclasses.replace(record, snapshot=snapshot, contents=snap.contents))
            raise trial_git.Retained(Check.DATA.explain("Gitでロック中"))
        directory = _directory_id(trial.path)
        if record.phase != "removing" or record.directory != directory:
            record = dataclasses.replace(
                record,
                phase="removing",
                owner=None,
                hold=False,
                snapshot=snapshot,
                directory=directory,
                contents=snap.contents,
            )
            registry.save(file, record)
        _ensure_available(record)
        current = _verify_entry(record, repo)
        if current != entry or trial_git.admin_directory(record) != admin or not _proof_matches(admin, trial):
            raise ValueError(Check.DATA.explain("処分前に試行のGit登録が変化した"))
        _ensure_unused(record)
        latest = trial_snapshot.take(record, admin, allow_dirty=True)
        if latest != snap:
            raise ValueError(Check.DATA.explain("処分直前に試行の状態が変化した"))
        if trial.ref is not None and trial_git.ref_oid(repo, trial.ref) != snapshot[0]:
            raise ValueError(Check.DATA.explain("処分直前に専用refが変化した"))
        _restore_permissions(trial.path)
        force = ("--force", "--force") if snap.has_submodules else (("--force",) if dirty else ())
        trial_git.git(repo, "worktree", "remove", *force, "--", str(trial.path))
    elif reason := _external_references(trial.path):
        raise ValueError(Check.DATA.explain(reason))
    elif not missing and record.phase == "removing":
        raise trial_git.Retained(
            Check.DATA.explain(
                f"試行のGit登録は消えたが、残ったディレクトリが試行のものかを確かめられない: {trial.path}。"
                "中身を確かめ、要らなければディレクトリを消してから、同じfinishを再実行する"
            )
        )
    if registry.exists(trial.path) or _verify_entry(record, repo) is not None:
        raise trial_git.Retained(Check.DATA.explain("試行のパスまたはGit登録が残っている"))
    if record.directory is not None and trial.ref is not None:
        record = dataclasses.replace(record, directory=None)
        registry.save(file, record)
    if record.phase == "ready":
        if trial.ref is not None and trial_git.ref_oid(repo, trial.ref) is not None:
            raise trial_git.Retained(Check.DATA.explain("Git登録がなく専用refの帰属を確認できない"))
    elif trial.ref is not None:
        trial_git.delete_ref(repo, trial.ref, record.snapshot[0] if record.snapshot is not None else record.initial)
    if archive is None and discard:
        archive = trial_archive.saved(file, record)
    file.unlink()
    return Result(trial.path, True, archive=archive)


def retry_locked(state_root: pathlib.Path, *, retained: dict[str, str] | None = None) -> list[Result]:
    results = []
    trial_archive.expire(state_root)
    for file in registry.files(state_root):
        path = file
        try:
            record = registry.load(file)
            path = record.trial.path
            results.append(_recover(file, record))
        except trial_git.RECOVERY_ERRORS as error:
            results.append(Result(path, False, str(error)))
            if retained is not None:
                retained[file.stem] = (
                    str(error) if isinstance(error, trial_git.Retained) else "利用・所有または処分条件を確認できない"
                )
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
    with sweep_lock.wait_sweep_access(root, state) as locked:
        if not locked:
            return Result(pathlib.Path(trial_id), False, _SWEEPING)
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
        except trial_git.RECOVERY_ERRORS as error:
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
    except trial_git.RECOVERY_ERRORS as error:
        print(str(error), file=sys.stderr)
    return 1
