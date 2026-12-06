"""レーン資源の安全な回収と旧所有登録の回復。"""

from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import functools
import json
import os
import pathlib
import shutil
import subprocess
import time
import typing

from agent_toolkit._atk import lane_activity as _lane_activity
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk import lane_retirement, lane_worktree_cleanup, managed_temp
from agent_toolkit._atk.lane_worktree_cleanup import PROJECTION_MANIFEST as PROJECTION_MANIFEST
from agent_toolkit._atk.lane_worktree_cleanup import _hashed_output_blocker as _hashed_output_blocker
from agent_toolkit._atk.lane_worktree_cleanup import _matches_projection_file as _matches_projection_file
from agent_toolkit._atk.lane_worktree_cleanup import _projection_fingerprints as _projection_fingerprints
from agent_toolkit._atk.lane_worktree_cleanup import projection_manifest as projection_manifest
from agent_toolkit._common import worktree_hooks
from agent_toolkit._git import worktrees as git_worktrees


def retained_resource(path: pathlib.Path, error: BaseException) -> dict[str, str]:
    retained = {"record_path": str(path), "reason": str(error)}
    if isinstance(error, managed_temp.ManagedTempError):
        retained["next_action"] = error.next_action
    return retained


def _cleanup_state(record: dict[str, typing.Any], repo: pathlib.Path) -> _lane_records.ResourceState:
    if _lane_records.cleanup_repository(record) != repo:
        raise ValueError("回収直前にGitの照会先が変わった。同じ回収操作を再実行する")
    return _lane_records.resource_state(record, lookup=repo)


def _record_discarded_head(path: pathlib.Path, record: dict[str, typing.Any], repo: pathlib.Path) -> None:
    """不要と確定した時のbranchの先端を登録へ保存し、再試行では同じ先端の時だけ処置を続ける。  pyfltr: allow-comment"""
    head = _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{record['branch']}^{{commit}}")
    saved = record.get("discarded_head")
    if saved is None:
        record["discarded_head"] = head
        _lane_records.save(path, record)
    elif saved != head:
        raise ValueError(
            f"不要と確定した後にbranchの先端が変わった（{saved}→{head}）。"
            "別の用途の成果か確かめ、不要ならそのbranchを消してから同じlane deleteを再実行する"
        )


def _remove_origin_branch(repo: pathlib.Path, branch: str, head: str) -> bool:
    """レーンのbranchと同名でoriginへ送った作業branchを、レーンの先端と同じ時だけ消す。  pyfltr: allow-comment

    originへ送ったことは追跡ref（refs/remotes/origin/<branch>）で知り、無ければ通信しない。
    originの先端がレーンの先端と異なる時は、別の担当の更新か共有の用途として保持する。
    """
    tracking = f"refs/remotes/origin/{branch}"
    if not _lane_records.git(repo, "for-each-ref", "--format=%(refname)", tracking):
        return False
    listed = _lane_records.git(repo, "ls-remote", "origin", f"refs/heads/{branch}").split()
    if not listed:
        _lane_records.git(repo, "update-ref", "-d", tracking)
        return False
    if listed[0] != head:
        raise ValueError(f"originの作業branchがレーンの先端と異なる（{listed[0]}）。別の担当の更新か共有の用途か確かめる")
    _lane_records.git(repo, "push", f"--force-with-lease=refs/heads/{branch}:{head}", "origin", f":refs/heads/{branch}")
    return True


def cleanup_session(
    session_id: str | None,
    *,
    only: pathlib.Path | None = None,
    wait_release: bool = True,
    retire_integrated: bool = False,
    discard: bool = False,
) -> dict[str, typing.Any]:
    """全登録を先に判定し、安全な対象だけを回収する。結果は削除対象の外へ保持する。  pyfltr: allow-comment

    onlyを指定すると、その登録だけを同じ条件で判定・回収する。
    自動終了ではwait_release=Falseを渡し、終了資源の解放が未確認なら理由付きで保持する。
    discardは不要の明示で、未統合の成果と作業ツリーの中身を退避せずに捨てる。利用中と共有の資源は保持する。
    """
    result: dict[str, typing.Any] = {"session_id": session_id, "removed": [], "retained": [], "recovered": [], "missing": []}
    result["retire_integrated"] = retire_integrated
    result["discard"] = discard
    if session_id is None or not _lane_records.session_directory(session_id).exists():
        return result
    with _lane_records.locked(session_id) as directory, contextlib.ExitStack() as lane_locks:
        records: list[tuple[pathlib.Path, dict[str, typing.Any]]] = []
        for path in sorted(directory.glob("lane-*.json")):
            if only is not None and path != only:
                continue
            try:
                # 統合中のレーンは待たずに保持する。統合はレーン単位の排他を持ったまま所有session単位を短く取るため、
                # ここで待つと取得順が逆になる。
                lane_locks.enter_context(_lane_records.lane_locked(path, blocking=False))
                record = json.loads(path.read_text(encoding="utf-8"))
                if record["session_id"] != session_id or path.stem != record["lane"]:
                    raise ValueError("登録の所有sessionまたはlaneが異なる")
                repo = _lane_records.cleanup_repository(record)
                state = _lane_records.resource_state(record, lookup=repo)
                if _lane_records.recovered(record) and not state.absent:
                    result["recovered"].append({"record_path": str(path), **record["recovery"]})
                    continue
                held = record.get("selection")
                data = lane_worktree_cleanup.eligibility(
                    record, repo, state, wait_release=wait_release, retire_integrated=retire_integrated, discard=discard
                )
                if record.get("selection") != held:
                    _lane_records.save(path, record)
                if reason := data.reason:
                    result["retained"].append({"record_path": str(path), "reason": reason})
                else:
                    if not state.worktree_path and (repo == pathlib.Path(record["repo"]) or state.absent):
                        integration = record.get("integration")
                        recovery = record.get("recovery")
                        last_head = (
                            integration.get("new_head")
                            if isinstance(integration, dict) and isinstance(integration.get("new_head"), str)
                            else recovery.get("head")
                            if isinstance(recovery, dict) and isinstance(recovery.get("head"), str)
                            else record.get("initial_head")
                        )
                        result["missing"].append(
                            {
                                "lane": record["lane"],
                                "worktree": record["worktree"],
                                "branch": record["branch"],
                                "last_head": last_head,
                                "skipped_procedure": "delete" if record["commands"].get("delete") else None,
                            }
                        )
                    if (
                        retire_integrated
                        and not discard
                        and state.branch
                        and not _lane_records.selection_state(record)["integrated"]
                    ):
                        proof = lane_retirement.prove(record, repo)
                        result.setdefault("retirement_inputs", []).append(
                            {
                                "record_path": str(path),
                                "branch": record["branch"],
                                "worktree": record["worktree"],
                                "selection": _lane_records.selection_state(record),
                                **proof,
                            }
                        )
                    records.append((path, record))
            except _lane_records.record_errors() as error:
                result["retained"].append(retained_resource(path, error))
        result_index = directory / "cleanup-result.json"
        result_path = managed_temp.create_managed_temp("lane-cleanup") / "cleanup-result.json"
        result["result_path"] = str(result_path)
        result["pending"] = [record["lane"] for _path, record in records]
        # 保存先を確保して全登録の判定を残してから削除する。保存失敗では資源を保持する。
        _lane_records.save(result_path, result)
        _lane_records.save(result_index, {"session_id": session_id, "result_path": str(result_path)})
        for path, record in records:
            try:
                repo = _lane_records.cleanup_repository(record)
                state = _lane_records.resource_state(record, lookup=repo)
                if (
                    not state.absent
                    and repo != pathlib.Path(record["repo"])
                    and any(entry["lane"] == record["lane"] for entry in result["missing"])
                ):
                    raise ValueError("回収直前にレーンの実体が見つかった。同じ回収操作を再実行する")
                data = lane_worktree_cleanup.eligibility(
                    record, repo, state, wait_release=wait_release, retire_integrated=retire_integrated, discard=discard
                )
                if reason := data.reason:
                    raise ValueError(reason)
                if _cleanup_state(record, repo) != state:
                    raise ValueError("回収直前にレーン資源が変わった。同じ回収操作を再実行する")
                if discard and state.branch:
                    _record_discarded_head(path, record, repo)
                if not record["teardown_done"] and state.worktree_path:
                    _lane_records.procedure(record, "delete")
                    record["teardown_done"] = True
                    _lane_records.save(path, record)
                    if record["commands"].get("delete"):
                        state = _cleanup_state(record, repo)
                        data = lane_worktree_cleanup.eligibility(
                            record, repo, state, wait_release=wait_release, retire_integrated=retire_integrated, discard=discard
                        )
                        if reason := data.reason:
                            raise ValueError(reason)
                if _cleanup_state(record, repo) != state:
                    raise ValueError("回収直前にレーン資源が変わった。同じ回収操作を再実行する")
                if (
                    state.worktree_registered
                    and record.get("project_hook")
                    and state.worktree_path
                    and worktree_hooks.configured(repo, "WorktreeRemove")
                ):
                    worktree_hooks.remove(
                        repo,
                        pathlib.Path(record["worktree"]),
                        session_id,
                        record["procedure_timeout"],
                        diagnostics_directory=_lane_records.hook_diagnostics(record, "WorktreeRemove"),
                    )
                    remaining = _lane_records.resource_state(record, lookup=repo)
                    if remaining.worktree_path or remaining.worktree_registered:
                        raise ValueError("WorktreeRemove hookの後にworktreeが残っている。hookを直して同じ回収操作を再実行する")
                elif state.worktree_registered:
                    if state.worktree_path:
                        lane_worktree_cleanup.remove_registered_worktree(repo, pathlib.Path(record["worktree"]), data)
                    else:
                        _lane_records.git(repo, "worktree", "remove", "--force", record["worktree"])
                if _cleanup_state(record, repo).branch:
                    if repo != pathlib.Path(record["repo"]) and record["base_branch"] not in _lane_records.branches(repo):
                        raise ValueError("登録の統合先branchを確認できない")
                    if discard:
                        # 不要と確定した時の先端のままの時だけ消し、別用途へ進んだbranchは保持する。  # pyfltr: allow-comment
                        _record_discarded_head(path, record, repo)
                        head = record["discarded_head"]
                    else:
                        if retire_integrated and not _lane_records.selection_state(record)["integrated"]:
                            lane_retirement.prove(record, repo)
                        else:
                            _lane_records.branch_is_integrated(record, repo)
                        head = _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{record['branch']}")
                    if _remove_origin_branch(repo, record["branch"], head):
                        result.setdefault("origin_removed", []).append(record["lane"])
                    _lane_records.git(repo, "update-ref", "-d", f"refs/heads/{record['branch']}", head)
                if record["managed_temp"]:
                    managed_temp.cleanup_managed_temp(pathlib.Path(record["managed_temp"]))
                integration_directory = _lane_records.integration_directory(record)
                if integration_directory.exists():
                    # 統合の対応表と検証記録は証拠として回収結果と同じ期限付き領域へ移し、状態ディレクトリから外す。
                    moved = result_path.parent / integration_directory.name
                    shutil.move(integration_directory, moved)
                    result.setdefault("integration_materials", {})[record["lane"]] = str(moved)
                path.unlink()
                result["removed"].append(record["lane"])
            except (OSError, ValueError, KeyError, subprocess.SubprocessError, managed_temp.ManagedTempError) as error:
                result["retained"].append(retained_resource(path, error))
                result["missing"] = [entry for entry in result["missing"] if entry["lane"] != record["lane"]]
            result["pending"].remove(record["lane"])
            _lane_records.save(result_path, result)
        for retained in result["retained"]:
            retained.setdefault(
                "next_action", "理由を解消し、所有登録の入力で作成を再開するか同じlane deleteで残る回収を実行する"
            )
        _lane_records.save(result_path, result)
    return result


_BRANCH_CONFIG_REASON = (
    "branch固有の設定があるため回収しない。"
    "`git config --show-origin --name-only --list`で設定元を確かめ、回収してよいか手動で判断する"
)


def _has_branch_config(repo: pathlib.Path, branch: str) -> bool:
    section = f"branch.{branch}".casefold()
    keys = _lane_records.git(repo, "config", "--includes", "--name-only", "--null", "--list")
    return any(key.rpartition(".")[0].casefold() == section for key in keys.split("\0"))


def repository_at(cwd: pathlib.Path) -> pathlib.Path | None:
    if not any(os.path.lexists(path / ".git") for path in (cwd, *cwd.parents)):
        return None
    return pathlib.Path(_lane_records.git(cwd, "rev-parse", "--show-toplevel")).resolve()


def _orphan_cleanup_input(
    repo: pathlib.Path, base: str, candidate: dict[str, str | None], *, read_only: bool
) -> tuple[pathlib.Path | None, str, str, dict[str, str]]:
    path, branch = candidate["worktree"], candidate["branch"]
    worktree = pathlib.Path(path) if path else None
    if worktree is not None:
        trees = _lane_records.worktrees(repo)
        if trees.get(str(worktree)) != (branch or ""):
            raise ValueError("worktreeの登録が回収候補と異なる")
        if _lane_records.common(worktree) != _lane_records.common(repo):
            raise ValueError("worktreeのGit共通ディレクトリが異なる")
        if activity := _lane_activity.worktree_activity(worktree, wait_release=False, read_only=read_only):
            raise ValueError(activity)
        if reason := lane_worktree_cleanup.inspect_worktree(worktree, trees, read_only=read_only).reason:
            raise ValueError(reason)
    ref = f"refs/heads/{branch}" if branch else "HEAD"
    if branch and (_has_branch_config(repo, branch) or (worktree is not None and _has_branch_config(worktree, branch))):
        raise ValueError(_BRANCH_CONFIG_REASON)
    head = _lane_records.git(worktree or repo, "rev-parse", "--verify", ref)
    if worktree is not None and head != _lane_records.git(worktree, "rev-parse", "--verify", "HEAD"):
        raise ValueError("worktreeのHEADがbranchの先端と異なる")
    if ref == base:
        raise ValueError("統合先branchは回収しない")
    base_head = _lane_records.git(repo, "rev-parse", "--verify", base)
    return worktree, ref, head, lane_retirement.prove_heads(repo, head, base_head)


def _require_orphan_branch_idle(repo: pathlib.Path, branch: str, ref: str) -> None:
    if branch in lane_retirement.upstream_branches(repo):
        raise ValueError("upstreamを設定したbranchを回収しない")
    if branch in _lane_records.worktrees(repo).values():
        raise ValueError("branchがworktreeで使用中")
    if ref in lane_retirement.operation_branches(repo):
        raise ValueError("branchが中断中のGit操作で使用中")
    if ref in lane_retirement.symbolic_branches(repo):
        raise ValueError("シンボリックrefを回収しない")


def _worktree_age(path: str | None, now: float) -> int | None:
    if path is None:
        return None
    worktree = pathlib.Path(path)
    try:
        stat = (worktree / ".git").stat()
    except FileNotFoundError, NotADirectoryError:
        return None
    # 作成時刻が無い場合はGit登録時に作る.gitファイルを使い、内容編集で古さが変わるworktree本体を使わない。pyfltr: allow-comment
    return int(max(0, now - getattr(stat, "st_birthtime", stat.st_mtime)))


@dataclasses.dataclass(frozen=True)
class _ReadOnlyOrphanBatch:
    base: str
    common: str
    base_head: str
    config_sections: frozenset[str]
    local_config: bool
    parents: frozenset[pathlib.Path]
    activity: _lane_activity.ReadOnlyActivityInspection

    @classmethod
    def observe(cls, repo: pathlib.Path, base: str) -> _ReadOnlyOrphanBatch:
        keys = _lane_records.git(repo, "config", "--includes", "--name-only", "--null", "--list").casefold().split("\0")
        local_config = any(key.startswith("includeif.") or key == "extensions.worktreeconfig" for key in keys)
        activity = _lane_activity.observe_read_only_activity(git_worktrees.list_worktrees(repo, timeout=_lane_records.TIMEOUT))
        return cls(
            base,
            _lane_records.common(repo),
            _lane_records.git(repo, "rev-parse", "--verify", base),
            frozenset(key.rpartition(".")[0] for key in keys),
            local_config,
            frozenset(parent for path in activity.owners for parent in path.parents),
            activity,
        )

    def worktree_head(self, worktree: pathlib.Path, branch: str | None) -> str:
        registered = self.activity.owners.get(worktree)
        if registered is None or registered.branch != branch:
            raise ValueError("worktreeの登録が回収候補と異なる")
        reply = (worktree / ".git").read_text(encoding="utf-8", errors="surrogateescape").rstrip("\n")
        if not reply.startswith("gitdir: "):
            raise _UseSingleWorktreeInspection
        gitdir = (worktree / reply.removeprefix("gitdir: ")).resolve()
        link = (gitdir / "commondir").read_text(encoding="utf-8", errors="surrogateescape").rstrip("\n")
        if (gitdir / link).resolve() != pathlib.Path(self.common).resolve():
            raise ValueError("worktreeのGit共通ディレクトリが異なる")
        if activity := _lane_activity.worktree_activity(worktree, wait_release=False, read_only=True, inspection=self.activity):
            raise ValueError(activity)
        status = _lane_records.git(
            worktree,
            "--no-optional-locks",
            "status",
            "--porcelain=v2",
            "--branch",
            "--ignored=matching",
            "--untracked-files=normal",
            "--ignore-submodules=none",
            "-z",
        ).split("\0")
        protected_paths = (str(path) for path in self.activity.owners) if worktree in self.parents else ()
        if reason := lane_worktree_cleanup.inspect_worktree(
            worktree, protected_paths, read_only=True, gitdir=gitdir, status=status
        ).reason:
            raise ValueError(reason)
        if branch and (
            f"branch.{branch}".casefold() in self.config_sections
            or (self.local_config and _has_branch_config(worktree, branch))
        ):
            raise ValueError(_BRANCH_CONFIG_REASON)
        current = next((entry.removeprefix("# branch.head ") for entry in status if entry.startswith("# branch.head ")), None)
        head = next((entry.removeprefix("# branch.oid ") for entry in status if entry.startswith("# branch.oid ")), None)
        if current != (branch or "(detached)") or head is None or head == "(initial)":
            raise _UseSingleWorktreeInspection
        if branch and f"refs/heads/{branch}" == self.base:
            raise ValueError("統合先branchは回収しない")
        return head


class _UseSingleWorktreeInspection(Exception):
    pass


def classify_orphans(
    repo: pathlib.Path, registered: list[dict[str, typing.Any]], *, caller: pathlib.Path, now: float | None = None
) -> list[dict[str, typing.Any]]:
    candidates = lane_retirement.orphan_candidates(repo, registered, caller=caller)
    if not candidates:
        return []
    base_branch = _lane_records.git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    observed_at = time.time() if now is None else now
    base = f"refs/heads/{base_branch}"
    inspection = None
    if base_branch != "HEAD" and any(candidate["worktree"] and not candidate["reason"] for candidate in candidates):
        try:
            inspection = _ReadOnlyOrphanBatch.observe(repo, base)
        except _lane_records.record_errors():
            inspection = None

    @functools.cache
    def absence_reason(head: str) -> str | None:
        assert inspection is not None
        try:
            lane_retirement.prove_heads(repo, head, inspection.base_head)
        except _lane_records.record_errors() as error:
            return str(error)
        return None

    def classify(candidate: dict[str, str | None]) -> dict[str, typing.Any]:
        reason = candidate["reason"]
        age = None
        try:
            age = _worktree_age(candidate["worktree"], observed_at)
            if not reason:
                if base_branch == "HEAD":
                    raise ValueError("統合先のbranchを確認できない")
                if inspection is not None and (path := candidate["worktree"]):
                    try:
                        head = inspection.worktree_head(pathlib.Path(path), candidate["branch"])
                    except _UseSingleWorktreeInspection, OSError:
                        pass
                    else:
                        reason = absence_reason(head)
                        return {**candidate, "reason": reason, "removable": not reason, "age_seconds": age}
                worktree, ref, _head, _proof = _orphan_cleanup_input(repo, base, candidate, read_only=True)
                if worktree is None and (branch := candidate["branch"]):
                    _require_orphan_branch_idle(repo, branch, ref)
        except _lane_records.record_errors() as error:
            reason = reason or str(error)
        return {**candidate, "reason": reason, "removable": not reason, "age_seconds": age}

    if inspection is None or len(candidates) < 4:
        return [classify(candidate) for candidate in candidates]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(classify, candidates))


def cleanup_orphans(repo: pathlib.Path, base: str, caller: pathlib.Path) -> dict[str, typing.Any]:
    result: dict[str, typing.Any] = {"removed": [], "retained": [], "user_confirmation": []}
    registered = _lane_records.list_resources()
    if registered["errors"]:
        result["retained"].extend(registered["errors"])
        return result
    candidates = lane_retirement.orphan_candidates(repo, registered["records"], caller=caller)
    for candidate in candidates:
        branch = candidate["branch"]
        reason = candidate["reason"]
        if reason:
            key = "user_confirmation" if candidate["origin"] == "unknown" else "retained"
            result[key].append(candidate)
            continue
        try:
            worktree, ref, head, proof = _orphan_cleanup_input(repo, base, candidate, read_only=False)
            if worktree is not None:
                _lane_records.git(repo, "worktree", "remove", str(worktree))
                result["removed"].append({**candidate, **proof, "resource": "worktree"})
            if branch:
                _require_orphan_branch_idle(repo, branch, ref)
                _lane_records.git(repo, "update-ref", "--no-deref", "-d", ref, head)
                result["removed"].append({**candidate, **proof, "resource": "branch"})
        except _lane_records.record_errors() as error:
            result["retained"].append({**candidate, "reason": str(error)})
    return result


def exit_orphan_target(session_id: str, explicit: pathlib.Path | None) -> tuple[pathlib.Path, str] | None:
    if explicit is not None:
        repo = explicit.resolve(strict=True)
        if repository_at(repo) != repo:
            raise ValueError("--repoには確認済みの統合先worktreeのルートを指定する")
        base = _lane_records.git(repo, "symbolic-ref", "HEAD")
        if not base.startswith("refs/heads/"):
            raise ValueError("--repoの統合先ブランチを確認できない")
    else:
        resources = _lane_records.list_resources(session_id)
        if resources["errors"]:
            raise ValueError(f"レーンの所有登録を確認できない: {resources['errors'][0]['record_path']}")
        records = [entry["record"] for entry in resources["records"]]
        if not records:
            return None
        if any(record["session_id"] != session_id for record in records):
            raise ValueError("レーンの所有sessionが異なる")
        targets = {(record["repo"], record["base_branch"], record["common_dir"]) for record in records}
        if len(targets) != 1:
            raise ValueError("同じ所有sessionの統合先が複数あり、1つに確定できない")
        [(path, branch, common)] = targets
        repo = pathlib.Path(path)
        if not repo.is_absolute() or _lane_records.common(repo) != common:
            raise ValueError("レーンの統合先が所有登録のGit共通ディレクトリと異なる")
        base = f"refs/heads/{branch}"
    _lane_records.git(repo, "rev-parse", "--verify", f"{base}^{{commit}}")
    return repo, base


def cleanup_exit_orphans(
    session_id: str, target: tuple[pathlib.Path, str], caller: pathlib.Path, cleanup: dict[str, typing.Any]
) -> None:
    repo, base = target
    with _lane_records.locked(session_id) as directory:
        saved_path = cleanup.get("result_path")
        if not saved_path:
            result_path = managed_temp.create_managed_temp("lane-cleanup") / "cleanup-result.json"
            cleanup["result_path"] = saved_path = str(result_path)
            _lane_records.save(result_path, cleanup)
            _lane_records.save(directory / "cleanup-result.json", {"session_id": session_id, "result_path": saved_path})
        cleanup["orphans"] = cleanup_orphans(repo, base, caller)
        _lane_records.save(pathlib.Path(saved_path), cleanup)


def recover_record(record: dict[str, typing.Any], path: pathlib.Path, *, suspend: bool = False) -> None:
    if suspend and record.get("recovery") is None:
        selection = _lane_records.read_selection(record)
        if (
            selection is None
            or selection["integrated"]
            or not selection["processed_wis"]
            or record.get("integration", {}).get("phase") != "finalized"
        ):
            raise ValueError("一部の統合と計画保存を終え、未処置WIが残るレーンだけを中断できる")
    if (
        record.get("recovery") is None
        and (_lane_records.read_selection(record) is not None or record.get("selection") is not None)
        and not suspend
    ):
        raise ValueError("選定情報が残る登録は回復の対象外。統合と`atk lane delete`か、--reuse-recordによる再利用で扱う")
    repo = pathlib.Path(record["repo"])
    worktree = pathlib.Path(record["worktree"])
    if _lane_records.common(repo) != record["common_dir"]:
        raise ValueError("repoのGit共通ディレクトリが所有記録と異なる")
    trees = _lane_records.worktrees(repo)
    registered = str(worktree) in trees
    use_remove_hook = False
    data = lane_worktree_cleanup.WorktreeData()
    if registered:
        if lane_worktree_cleanup.protected_worktree(repo, worktree, record["common_dir"]):
            raise ValueError("主・呼出元・統合先のworktreeを回復で撤去しない")
        if trees[str(worktree)] != record["branch"]:
            raise ValueError("worktreeの登録が所有記録と異なる")
        if os.path.lexists(worktree):
            if worktree.is_symlink() or worktree.is_junction() or _lane_records.common(worktree) != record["common_dir"]:
                raise ValueError("worktreeのGit共通ディレクトリが所有記録と異なる")
            activity = _lane_activity.worktree_activity(worktree)
            if activity:
                raise ValueError(activity)
            use_remove_hook = bool(record.get("project_hook") and worktree_hooks.configured(repo, "WorktreeRemove"))
            data = lane_worktree_cleanup.inspect_registered_worktree(
                record, worktree, trees, inspect_ignored=not use_remove_hook
            )
            if reason := data.reason:
                raise ValueError(reason)
    elif os.path.lexists(worktree):
        raise ValueError("登録の無いworktreeが残っている。内容とGit登録を確認する")
    if record["branch"] not in _lane_records.branches(repo):
        raise ValueError(f"元のbranchが無い: {record['branch']}。成果の所在を確認する")
    head = _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{record['branch']}")
    recovery = record.setdefault("recovery", {"phase": "started", "branch": record["branch"], "head": head})
    if suspend:
        recovery["suspended"] = True
    if recovery["head"] != head:
        raise ValueError("回復の開始後に元branchのHEADが変わった。成果を確認して同じ操作を再実行する")
    _lane_records.save(path, record)
    if registered:
        if use_remove_hook:
            worktree_hooks.remove(
                repo,
                worktree,
                record["session_id"],
                record["procedure_timeout"],
                diagnostics_directory=_lane_records.hook_diagnostics(record, "WorktreeRemove"),
            )
            remaining = _lane_records.resource_state(record)
            if remaining.worktree_path or remaining.worktree_registered:
                raise ValueError("WorktreeRemove hookの後にworktreeが残っている。hookを直して同じ回復操作を再実行する")
        elif worktree.exists():
            lane_worktree_cleanup.remove_registered_worktree(repo, worktree, data)
        else:
            _lane_records.git(repo, "worktree", "remove", "--force", str(worktree))
    recovery["phase"] = "done"
    _lane_records.save(path, record)


def recover(session_id: str, lanes: list[str] | None = None, *, suspend: bool = False) -> dict[str, typing.Any]:
    if suspend and (lanes is None or len(lanes) != 1):
        raise ValueError("--suspendでは対象レーンを--laneで1件だけ指定する")
    for lane_id in lanes or []:
        if not _lane_records.LANE.fullmatch(lane_id):
            raise ValueError("レーンは割当識別子（lane-NNかlane-<先頭WIのID>）で指定する")
    directory = _lane_records.session_directory(session_id)
    if not directory.is_dir():
        raise ValueError(f"所有sessionの登録が無い: {session_id}。`atk lane delete --list`で所有sessionを確認する")
    result: dict[str, typing.Any] = {"session_id": session_id, "recovered": [], "removed": [], "retained": []}
    with _lane_records.locked(session_id):
        paths = sorted(directory.glob("lane-*.json"))
        if lanes:
            missing = sorted(set(lanes) - {path.stem for path in paths})
            if missing:
                raise ValueError(f"指定したレーンの登録が無い: {', '.join(missing)}")
            paths = [path for path in paths if path.stem in lanes]
        for path in paths:
            try:
                with _lane_records.lane_locked(path, blocking=False):
                    record = json.loads(path.read_text(encoding="utf-8"))
                    if record["session_id"] != session_id or path.stem != record["lane"]:
                        raise ValueError("登録の所有sessionまたはlaneが異なる")
                    if _lane_records.resource_state(record).absent:
                        if suspend:
                            raise ValueError("中断時に保持する元のbranchを確認できない")
                        path.unlink()
                        result["removed"].append(record["lane"])
                        continue
                    if not _lane_records.recovered(record):
                        recover_record(record, path, suspend=suspend)
                    result["recovered"].append({"record_path": str(path), "worktree": record["worktree"], **record["recovery"]})
            except _lane_records.record_errors() as error:
                result["retained"].append(retained_resource(path, error))
    return result
