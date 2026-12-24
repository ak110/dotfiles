"""レーン資源の安全な回収と旧所有登録の回復。"""

from __future__ import annotations

import concurrent.futures
import contextlib
import functools
import json
import os
import pathlib
import shutil
import subprocess
import time
import typing

from agent_toolkit._atk import lane_claims as _lane_claims
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk import lane_report, lane_retirement, lane_run, lane_worktree_cleanup, managed_temp, outcome
from agent_toolkit._atk import worktree_usage as _lane_activity
from agent_toolkit._atk.lane_worktree_cleanup import PROJECTION_MANIFEST as PROJECTION_MANIFEST
from agent_toolkit._atk.lane_worktree_cleanup import _hashed_output_blocker as _hashed_output_blocker
from agent_toolkit._atk.lane_worktree_cleanup import _matches_projection_file as _matches_projection_file
from agent_toolkit._atk.lane_worktree_cleanup import _projection_fingerprints as _projection_fingerprints
from agent_toolkit._atk.lane_worktree_cleanup import projection_manifest as projection_manifest
from agent_toolkit._atk.loop import retired_lane_metrics
from agent_toolkit._common import delegated_session, worktree_hooks
from agent_toolkit._common.rejection import Check


def retained_resource(path: pathlib.Path, error: BaseException) -> dict[str, str]:
    retained = {"record_path": str(path), "reason": str(error)}
    if isinstance(error, managed_temp.ManagedTempError):
        retained["next_action"] = error.next_action
    return retained


def _cleanup_state(record: dict[str, typing.Any], repo: pathlib.Path) -> _lane_records.ResourceState:
    if _lane_records.cleanup_repository(record) != repo:
        raise ValueError(Check.DATA.explain("回収直前にGitの照会先が変わった。同じ回収操作を再実行する"))
    return _lane_records.resource_state(record, lookup=repo)


def _record_discarded_head(
    path: pathlib.Path, record: dict[str, typing.Any], repo: pathlib.Path, *, force: bool = False
) -> None:
    """不要と確定したときのbranchの先端を登録へ保存し、再試行では同じ先端のときだけ処置を続ける。  pyfltr: allow-comment"""
    head = _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{record['branch']}^{{commit}}")
    saved = record.get("discarded_head")
    if saved is None or (force and saved != head):
        record["discarded_head"] = head
        _lane_records.save(path, record)
    elif saved != head:
        raise ValueError(
            Check.DATA.explain(
                f"不要と確定した後にbranchの先端が変わった（{saved}→{head}）。"
                "別の用途の成果か確かめ、不要ならそのbranchを消してから同じlane deleteを再実行する"
            )
        )


def _last_head(record: dict[str, typing.Any], repo: pathlib.Path, state: _lane_records.ResourceState) -> str | None:
    if state.branch:
        return _lane_records.git(repo, "rev-parse", f"refs/heads/{record['branch']}")
    integration = record.get("integration")
    recovery = record.get("recovery")
    if isinstance(integration, dict) and isinstance(integration.get("new_head"), str):
        return integration["new_head"]
    if isinstance(recovery, dict) and isinstance(recovery.get("head"), str):
        return recovery["head"]
    return record.get("initial_head")


def _delete_switched_branch(repo: pathlib.Path, record: dict[str, typing.Any], switched: dict[str, str | None]) -> dict | None:
    """切り替えた先のbranchは、統合先から辿れ、upstreamがなく、他のworktreeと登録が使っていないときだけ消す。

    残したら名前と先端を返す。  pyfltr: allow-comment
    """
    branch, head = switched["branch"], switched["head"]
    if not branch or branch == record["branch"]:
        return None
    kept = {"branch": branch, "head": head}
    if (
        branch == record["base_branch"]
        or branch in lane_retirement.upstream_branches(repo)
        or branch in _lane_records.worktrees(repo).values()
        or any(item["record"].get("branch") == branch for item in _lane_records.list_resources()["records"])
        or _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{branch}") != head
    ):
        return kept
    _lane_records.git(repo, "update-ref", "-d", f"refs/heads/{branch}", head)
    return None


def cleanup(
    callers: frozenset[str],
    *,
    target: pathlib.Path | None = None,
    wait_release: bool = True,
    early: bool = False,
    discard: bool = False,
    force: bool = False,
    reason: str | None = None,
) -> dict[str, typing.Any]:
    """すべての割当の登録を先に判定し、安全な対象だけを回収する。結果は削除対象の外へ保持する。  pyfltr: allow-comment

    持ち主の会話に依らず、割当のWIの処理状態とGitの事実で判定するため、終了した会話の割当も回収できる。
    targetを指定すると、その1つの登録だけを同じ条件で判定・回収する。
    自動終了ではwait_release=Falseを渡し、終了資源の解放が未確認なら理由付きで保持する。
    discardは不要の明示で、未統合の成果と作業ツリーの中身を退避せずに捨てる。利用中と共有の資源は保持する。
    forceは誤検出・破損登録などで回収が停止したときのバイパス。硬い制約（主・統合先worktree、共有branch、他会話リース）は維持する。
    """
    result: dict[str, typing.Any] = {"removed": [], "retained": [], "recovered": [], "missing": [], "discard": discard}
    judge = functools.partial(
        lane_worktree_cleanup.eligibility,
        wait_release=wait_release,
        early=early,
        callers=callers,
        discard=discard,
        force=force,
    )
    bypass_warnings: list[str] = []
    paths = (
        [target]
        if target is not None
        else [pathlib.Path(entry["record_path"]) for entry in _lane_records.list_resources()["records"]]
    )
    with contextlib.ExitStack() as lane_locks:
        records: list[tuple[pathlib.Path, dict[str, typing.Any], _lane_records.LaneLock]] = []
        for path in paths:
            try:
                # 統合中のレーンは待たずに保持する。  # pyfltr: allow-comment
                lock = lane_locks.enter_context(_lane_records.lane_locked(path, blocking=False))
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(record, dict) or not isinstance(record.get("lane"), str):
                        raise ValueError(Check.OWNER.explain("所有登録に有効なlaneが無い"))
                except (OSError, ValueError) as parse_error:
                    if force and target is not None:
                        _lane_records.retire_record(path, lock)
                        result["removed"].append(path.stem)
                        bypass_warnings.append(
                            f"破損した所有登録ファイル（{path}）をworktree・branchに触れず解放した（{parse_error}）"
                        )
                        continue
                    raise
                if path.stem != record["lane"]:
                    if force and target is not None:
                        _lane_records.retire_record(path, lock)
                        result["removed"].append(path.stem)
                        bypass_warnings.append(
                            f"ファイル名と割当識別子が不一致の所有登録（{path}）をworktree・branchに触れず解放した"
                        )
                        continue
                    raise ValueError(Check.MISTAKE.explain("登録のファイル名と割当識別子が異なる"))
                if not early and _lane_records.repository_gone(record):
                    records.append((path, record, lock))
                    continue
                repo = _lane_records.cleanup_repository(record)
                state = _lane_records.resource_state(record, lookup=repo)
                data = judge(record, repo, state, record_path=path)
                bypass_warnings.extend(data.bypass_warnings)
                # 中断した割当は保持の理由がある間だけ再開を待ち、なくなれば回収する。  # pyfltr: allow-comment
                if _lane_records.recovered(record) and not state.absent and data.reason:
                    result["recovered"].append({"record_path": str(path), **record["recovery"], "reason": data.reason})
                    continue
                if reason_text := data.reason:
                    result["retained"].append({"record_path": str(path), "lane": record["lane"], "reason": reason_text})
                    continue
                if (
                    not early
                    and not _lane_records.recovered(record)
                    and not state.worktree_path
                    and (repo == pathlib.Path(record["repo"]) or state.absent)
                ):
                    result["missing"].append(
                        {
                            "lane": record["lane"],
                            "worktree": record["worktree"],
                            "branch": record["branch"],
                            "last_head": _last_head(record, repo, state),
                            "skipped_procedure": "delete" if record["commands"].get("delete") else None,
                        }
                    )
                records.append((path, record, lock))
            except _lane_records.record_errors() as error:
                result["retained"].append(retained_resource(path, error))
        result_path = managed_temp.create_managed_temp("lane-cleanup") / "cleanup-result.json"
        result["result_path"] = str(result_path)
        result["pending"] = [record["lane"] for _path, record, _lock in records]
        # 保存先を確保して全登録の判定を残してから削除する。保存失敗では資源を保持する。
        _lane_records.save(result_path, result)
        metrics = retired_lane_metrics.prepare([(path, record) for path, record, _lock in records], time.time())
        assigned = {path: _lane_records.allocation(dict(record)) for path, record, _lock in records if discard or force}
        for path, record, lock in records:
            try:
                _remove(
                    path,
                    record,
                    lock,
                    result,
                    judge=judge,
                    metrics=metrics.get(path),
                    discard=discard,
                    force=force,
                )
            except (OSError, ValueError, KeyError, subprocess.SubprocessError, managed_temp.ManagedTempError) as error:
                result["retained"].append(retained_resource(path, error))
                result["missing"] = [entry for entry in result["missing"] if entry["lane"] != record["lane"]]
            result["pending"].remove(record["lane"])
            _lane_records.save(result_path, result)
        for retained in result["retained"]:
            retained.setdefault("next_action", "理由を解消し、同じlane deleteを再実行する")
        if bypass_warnings:
            result["bypass_warnings"] = bypass_warnings
            if reason is not None:
                result["bypass_reason"] = reason
        _lane_records.save(result_path, result)
    _lane_records.sweep()
    retired_lane_metrics.prune(time.time())
    # 担当がいなくなる割り当てのWIを処理中のまま残さない。登録の排他を解いてからWIを変える。  # pyfltr: allow-comment
    abandoned = {name for path, current in assigned.items() if not path.exists() for name in current["remaining_wis"]}
    if abandoned:
        result["returned_wis"] = _lane_claims.release(abandoned, callers)
        _lane_records.save(result_path, result)
    return result


def _remove(
    path: pathlib.Path,
    record: dict[str, typing.Any],
    lock: _lane_records.LaneLock,
    result: dict[str, typing.Any],
    *,
    judge: functools.partial[lane_worktree_cleanup.WorktreeData],
    metrics: retired_lane_metrics.Capture | None = None,
    discard: bool,
    force: bool = False,
) -> None:
    if _lane_records.repository_gone(record):
        result.setdefault("repository_gone", []).append({"lane": record["lane"], "repo": record["repo"]})
        _finish(path, record, lock, result, metrics)
        return
    repo = _lane_records.cleanup_repository(record)
    state = _lane_records.resource_state(record, lookup=repo)
    if (
        not state.absent
        and repo != pathlib.Path(record["repo"])
        and any(entry["lane"] == record["lane"] for entry in result["missing"])
    ):
        raise ValueError(Check.DATA.explain("回収直前にレーンの実体が見つかった。同じ回収操作を再実行する"))

    def judged() -> lane_worktree_cleanup.WorktreeData:
        data = judge(record, repo, state, record_path=path)
        if reason := data.reason:
            raise ValueError(Check.DATA.explain(reason))
        return data

    data = judged()
    if _cleanup_state(record, repo) != state:
        raise ValueError(Check.DATA.explain("回収直前にレーン資源が変わった。同じ回収操作を再実行する"))
    if data.detached:
        _detach(path, record, lock, result, repo, metrics=metrics, discard=discard, force=force)
        return
    if discard and state.branch:
        _record_discarded_head(path, record, repo, force=force)
    if not record["teardown_done"] and state.worktree_path:
        _lane_records.procedure(record, "delete")
        record["teardown_done"] = True
        _lane_records.save(path, record)
        if record["commands"].get("delete"):
            state = _cleanup_state(record, repo)
            data = judged()
    if _cleanup_state(record, repo) != state:
        raise ValueError(Check.DATA.explain("回収直前にレーン資源が変わった。同じ回収操作を再実行する"))
    if (
        state.worktree_registered
        and record.get("project_hook")
        and state.worktree_path
        and worktree_hooks.configured(repo, "WorktreeRemove")
    ):
        worktree_hooks.remove(
            repo,
            pathlib.Path(record["worktree"]),
            _lane_records.hook_session(),
            record["procedure_timeout"],
            diagnostics_directory=_lane_records.hook_diagnostics(record, "WorktreeRemove"),
        )
        remaining = _lane_records.resource_state(record, lookup=repo)
        if remaining.worktree_path or remaining.worktree_registered:
            raise ValueError("WorktreeRemove hookの後にworktreeが残っている。hookを直して同じ回収操作を再実行する")
    elif state.worktree_registered:
        if state.worktree_path:
            lane_worktree_cleanup.remove_registered_worktree(repo, pathlib.Path(record["worktree"]), data)
            if data.early_head is not None:
                record["early_removed_head"] = data.early_head
                _lane_records.save(path, record)
        else:
            _lane_records.git(repo, "worktree", "remove", "--force", record["worktree"])
    if data.switched is not None and (kept := _delete_switched_branch(repo, record, data.switched)):
        result.setdefault("kept_branches", []).append({"lane": record["lane"], **kept})
    remaining = _cleanup_state(record, repo)
    if "early_removed_head" in record and (remaining.worktree_registered or remaining.worktree_path):
        raise ValueError(Check.DATA.explain("早期回収の途中で作業ツリーが再出現した"))
    if remaining.branch:
        if repo != pathlib.Path(record["repo"]) and record["base_branch"] not in _lane_records.branches(repo):
            raise ValueError(Check.DATA.explain("登録の統合先branchを確認できない"))
        if discard:
            # 不要と確定したときの先端のままのときだけ消し、別用途へ進んだbranchは保持する。  # pyfltr: allow-comment
            _record_discarded_head(path, record, repo, force=force)
            head = record["discarded_head"]
        else:
            proof = lane_retirement.prove(record, repo)
            result.setdefault("proofs", {})[record["lane"]] = proof
            head = proof["head"]
            if "early_removed_head" in record and record["early_removed_head"] != head:
                raise ValueError(Check.DATA.explain("早期回収の途中でbranchの先端が変わった"))
        if record["branch"] in _lane_records.worktrees(repo).values():
            raise ValueError(Check.DATA.explain(lane_worktree_cleanup.CHECKED_OUT_REASON))
        _lane_records.git(repo, "update-ref", "-d", f"refs/heads/{record['branch']}", head)
        if "early_removed_head" in record:
            record["early_removed_head"] = None
            _lane_records.save(path, record)
    _finish(path, record, lock, result, metrics)


def _finish(
    path: pathlib.Path,
    record: dict[str, typing.Any],
    lock: _lane_records.LaneLock,
    result: dict[str, typing.Any],
    metrics: retired_lane_metrics.Capture | None,
) -> None:
    """Gitの資源を片付けた後の、専用の一時領域・統合の証拠・登録の後始末。  pyfltr: allow-comment"""
    if record["managed_temp"]:
        managed_temp.cleanup_managed_temp(pathlib.Path(record["managed_temp"]))
    integration = record.get("integration")
    if not record.get("ready") or (isinstance(integration, dict) and integration.get("phase") != "finalized"):
        result.setdefault("unfinalized", []).append(
            {
                "lane": record["lane"],
                "phase": integration.get("phase") if isinstance(integration, dict) else "not-ready",
                "wis": _lane_records.allocation(record)["lane_wis"],
            }
        )
    # 回収後に読めなくなる証拠を、移動と登録の削除より先に保存する。  # pyfltr: allow-comment
    receipt = retired_lane_metrics.stage(path, metrics)
    integration_directory = _lane_records.integration_directory(record)
    if integration_directory.exists():
        # 統合の対応表と検証記録は証拠として回収結果と同じ期限付き領域へ移し、状態ディレクトリから外す。
        moved = pathlib.Path(result["result_path"]).parent / integration_directory.name
        shutil.move(integration_directory, moved)
        result.setdefault("integration_materials", {})[record["lane"]] = str(moved)
    reports = sorted(lane_report.reports_directory(path).glob(f"{record['lane']}-*.json"))
    if reports:
        # 相の報告も証拠として回収結果と同じ期限付き領域へ移す。  # pyfltr: allow-comment
        moved_reports = pathlib.Path(result["result_path"]).parent / f"{record['lane']}-reports"
        moved_reports.mkdir(parents=True, exist_ok=True)
        for report in reports:
            shutil.move(report, moved_reports / report.name)
        result.setdefault("reports", {})[record["lane"]] = str(moved_reports)
    _retire(path, lock, result, record["lane"], metrics, receipt)


def _retire(
    path: pathlib.Path,
    lock: _lane_records.LaneLock,
    result: dict[str, typing.Any],
    lane: str,
    metrics: retired_lane_metrics.Capture | None,
    receipt: pathlib.Path | None,
) -> None:
    if receipt is None:
        _lane_records.retire_record(path, lock)
    else:
        _lane_records.retire_record(path, lock, receipt=receipt)
    result["removed"].append(lane)
    try:
        retired_lane_metrics.complete(path, metrics)
    except (OSError, ValueError) as error:
        result.setdefault("metrics_issues", []).append({"lane": lane, "reason": str(error)})


def _detach(
    path: pathlib.Path,
    record: dict[str, typing.Any],
    lock: _lane_records.LaneLock,
    result: dict[str, typing.Any],
    repo: pathlib.Path,
    *,
    metrics: retired_lane_metrics.Capture | None,
    discard: bool = False,
    force: bool = False,
) -> None:
    """別の登録と資源を共有する不要な登録を、worktreeとbranchに触れずに外す。  pyfltr: allow-comment

    branchは、discardが指定され、どのworktreeもcheckoutせず他の登録も指さないときだけ捨てる。
    """
    shared = set(lane_worktree_cleanup.sharing_records(record, path, ignore_errors=force))
    branch_shared = any(
        json.loads(pathlib.Path(other).read_text(encoding="utf-8")).get("branch") == record["branch"] for other in shared
    )
    if (
        discard
        and record["branch"] in _lane_records.branches(repo)
        and not branch_shared
        and record["branch"] not in _lane_records.worktrees(repo).values()
    ):
        _record_discarded_head(path, record, repo, force=force)
        _lane_records.git(repo, "update-ref", "-d", f"refs/heads/{record['branch']}", record["discarded_head"])
    if record["managed_temp"]:
        managed_temp.cleanup_managed_temp(pathlib.Path(record["managed_temp"]))
    receipt = retired_lane_metrics.stage(path, metrics)
    result.setdefault("detached", []).append({"lane": record["lane"], "shared_with": sorted(shared)})
    _retire(path, lock, result, record["lane"], metrics, receipt)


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
            raise ValueError(Check.DATA.explain("worktreeの登録が回収候補と異なる"))
        if _lane_records.common(worktree) != _lane_records.common(repo):
            raise ValueError(Check.DATA.explain("worktreeのGit共通ディレクトリが異なる"))
        if activity := _lane_activity.worktree_activity(worktree, wait_release=False, read_only=read_only):
            raise ValueError(Check.OWNER.explain(activity))
        if reason := lane_worktree_cleanup.inspect_worktree(worktree, trees, read_only=read_only).reason:
            raise ValueError(Check.DATA.explain(reason))
    ref = f"refs/heads/{branch}" if branch else "HEAD"
    if branch and (_has_branch_config(repo, branch) or (worktree is not None and _has_branch_config(worktree, branch))):
        raise ValueError(Check.DATA.explain(_BRANCH_CONFIG_REASON))
    head = _lane_records.git(worktree or repo, "rev-parse", "--verify", ref)
    if worktree is not None and head != _lane_records.git(worktree, "rev-parse", "--verify", "HEAD"):
        raise ValueError(Check.DATA.explain("worktreeのHEADがbranchの先端と異なる"))
    if ref == base:
        raise ValueError(Check.DATA.explain("統合先branchは回収しない"))
    base_head = _lane_records.git(repo, "rev-parse", "--verify", base)
    return worktree, ref, head, lane_retirement.prove_heads(repo, head, base_head)


def _require_orphan_branch_idle(repo: pathlib.Path, branch: str, ref: str) -> None:
    if branch in lane_retirement.upstream_branches(repo):
        raise ValueError(Check.DATA.explain("upstreamを設定したbranchを回収しない"))
    if branch in _lane_records.worktrees(repo).values():
        raise ValueError(Check.DATA.explain("branchがworktreeで使用中"))
    if ref in lane_retirement.operation_branches(repo):
        raise ValueError(Check.DATA.explain("branchが中断中のGit操作で使用中"))
    if ref in lane_retirement.symbolic_branches(repo):
        raise ValueError(Check.DATA.explain("シンボリックrefを回収しない"))


def _worktree_age(path: str | None, now: float) -> int | None:
    if path is None:
        return None
    worktree = pathlib.Path(path)
    try:
        stat = (worktree / ".git").stat()
    except FileNotFoundError, NotADirectoryError:
        return None
    # 作成時刻がない場合はGit登録時に作る.gitファイルを使い、内容編集で古さが変わるworktree本体を使わない。pyfltr: allow-comment
    return int(max(0, now - getattr(stat, "st_birthtime", stat.st_mtime)))


def classify_orphans(
    repo: pathlib.Path, registered: list[dict[str, typing.Any]], *, caller: pathlib.Path, now: float | None = None
) -> list[dict[str, typing.Any]]:
    """登録外の候補を、回収と同じ判定（読み取りだけ）で分類する。  pyfltr: allow-comment"""
    candidates = lane_retirement.orphan_candidates(repo, registered, caller=caller)
    if not candidates:
        return []
    base_branch = _lane_records.git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    observed_at = time.time() if now is None else now
    base = f"refs/heads/{base_branch}"

    def classify(candidate: dict[str, str | None]) -> dict[str, typing.Any]:
        reason = candidate["reason"]
        age = None
        try:
            age = _worktree_age(candidate["worktree"], observed_at)
            if not reason:
                if base_branch == "HEAD":
                    raise ValueError(Check.DATA.explain("統合先のbranchを確認できない"))
                worktree, ref, _head, _proof = _orphan_cleanup_input(repo, base, candidate, read_only=True)
                if worktree is None and (branch := candidate["branch"]):
                    _require_orphan_branch_idle(repo, branch, ref)
        except _lane_records.record_errors() as error:
            reason = reason or str(error)
        return {**candidate, "reason": reason, "removable": not reason, "age_seconds": age}

    if len(candidates) < 4:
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


def exit_orphan_target(explicit: pathlib.Path | None) -> tuple[pathlib.Path, str] | None:
    """終了時に登録外資源を回収する統合先。

    明示がなければ、呼出元の作業ツリーが統合先branchを持つときだけ使う。  pyfltr: allow-comment
    """
    repo = repository_at(pathlib.Path.cwd() if explicit is None else explicit.resolve(strict=True))
    if repo is None:
        if explicit is not None:
            raise ValueError(Check.MISTAKE.explain("--repoには確認済みの統合先worktreeのルートを指定する"))
        return None
    if explicit is not None and repo != explicit.resolve():
        raise ValueError(Check.MISTAKE.explain("--repoには確認済みの統合先worktreeのルートを指定する"))
    try:
        base = _lane_records.git(repo, "symbolic-ref", "HEAD")
    except ValueError:
        # branchを持たない呼出元は統合先でないため、明示がなければ対象外とする。  pyfltr: allow-comment
        if explicit is None:
            return None
        raise
    if not base.startswith("refs/heads/"):
        raise ValueError(Check.MISTAKE.explain("--repoの統合先ブランチを確認できない"))
    if explicit is None and not any(
        entry["record"].get("common_dir") == _lane_records.common(repo)
        and entry["record"].get("base_branch") == base.removeprefix("refs/heads/")
        for entry in _lane_records.list_resources()["records"]
    ):
        return None
    _lane_records.git(repo, "rev-parse", "--verify", f"{base}^{{commit}}")
    return repo, base


def suspend_record(record: dict[str, typing.Any], path: pathlib.Path) -> None:
    """部分統合済みの割当の成果と登録を保ち作業ツリーを外す。  pyfltr: allow-comment"""
    if record.get("recovery") is None:
        current = _lane_records.allocation(record)
        finalized = record.get("integration", {}).get("phase") == "finalized"
        if not finalized or current["remaining_wis"] == current["lane_wis"] or current["integrated"]:
            raise ValueError(Check.MISTAKE.explain("一部の統合を最終化し、未処置WIが残るレーンだけを中断できる"))
    repo = pathlib.Path(record["repo"])
    worktree = pathlib.Path(record["worktree"])
    if _lane_records.common(repo) != record["common_dir"]:
        raise ValueError(Check.DATA.explain("repoのGit共通ディレクトリが所有記録と異なる"))
    trees = _lane_records.worktrees(repo)
    registered = str(worktree) in trees
    use_remove_hook = False
    data = lane_worktree_cleanup.WorktreeData()
    if registered:
        if lane_worktree_cleanup.protected_worktree(repo, worktree):
            raise ValueError(Check.DATA.explain("主・呼出元・統合先のworktreeを中断で撤去しない"))
        if trees[str(worktree)] != record["branch"]:
            raise ValueError(Check.DATA.explain("worktreeの登録が所有記録と異なる"))
        if os.path.lexists(worktree):
            if worktree.is_symlink() or worktree.is_junction() or _lane_records.common(worktree) != record["common_dir"]:
                raise ValueError(Check.DATA.explain("worktreeのGit共通ディレクトリが所有記録と異なる"))
            activity = _lane_activity.worktree_activity(worktree)
            if activity:
                raise ValueError(Check.OWNER.explain(activity))
            use_remove_hook = bool(record.get("project_hook") and worktree_hooks.configured(repo, "WorktreeRemove"))
            data = lane_worktree_cleanup.inspect_registered_worktree(
                record, worktree, trees, inspect_ignored=not use_remove_hook
            )
            if reason := data.reason:
                raise ValueError(Check.DATA.explain(reason))
    elif os.path.lexists(worktree):
        raise ValueError(Check.DATA.explain("登録の無いworktreeが残っている。内容とGit登録を確認する"))
    if record["branch"] not in _lane_records.branches(repo):
        raise ValueError(Check.DATA.explain(f"元のbranchが無い: {record['branch']}。成果の所在を確認する"))
    head = _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{record['branch']}")
    recovery = record.setdefault("recovery", {"phase": "started", "branch": record["branch"], "head": head})
    recovery["suspended"] = True
    if recovery["head"] != head:
        raise ValueError(Check.DATA.explain("中断の開始後に元branchのHEADが変わった。成果を確認して同じ操作を再実行する"))
    _lane_records.save(path, record)
    if registered:
        if not record["teardown_done"] and os.path.lexists(worktree) and record["commands"].get("delete"):
            _lane_records.procedure(record, "delete")
            record["teardown_done"] = True
            _lane_records.save(path, record)
            trees = _lane_records.worktrees(repo)
            if str(worktree) in trees and os.path.lexists(worktree):
                data = lane_worktree_cleanup.inspect_registered_worktree(
                    record, worktree, trees, inspect_ignored=not use_remove_hook
                )
                if reason := data.reason:
                    raise ValueError(Check.DATA.explain(reason))
        if use_remove_hook:
            worktree_hooks.remove(
                repo,
                worktree,
                _lane_records.hook_session(),
                record["procedure_timeout"],
                diagnostics_directory=_lane_records.hook_diagnostics(record, "WorktreeRemove"),
            )
            remaining = _lane_records.resource_state(record)
            if remaining.worktree_path or remaining.worktree_registered:
                raise ValueError("WorktreeRemove hookの後にworktreeが残っている。hookを直して同じ操作を再実行する")
        elif worktree.exists():
            lane_worktree_cleanup.remove_registered_worktree(repo, worktree, data)
        else:
            _lane_records.git(repo, "worktree", "remove", "--force", str(worktree))
    recovery["phase"] = "done"
    _lane_records.save(path, record)


def summarize_resources(
    callers: frozenset[str], *, repo: pathlib.Path | None = None
) -> tuple[list[dict[str, typing.Any]], bool]:
    """全所有登録を資源を変えずに読み取りだけで判定し、1割当1件の要約と判定不能の有無を返す。

    登録の排他を取ると、その間の回収と差し戻しの記録が断られる。登録は置き換えで書かれ、排他なしでも途中の内容は読まない。
    pyfltr: allow-comment
    """
    listed = _lane_records.list_resources()
    target_repo = None if repo is None else repo.resolve()
    entries: list[dict[str, typing.Any]] = []
    has_indeterminate = False

    for error_item in listed["errors"]:
        has_indeterminate = True
        entries.append(
            {
                "lane": pathlib.Path(error_item["record_path"]).stem,
                "display_lane": None,
                "repo": None,
                "base_branch": None,
                "wis_count": None,
                "processed_count": None,
                "integration_phase": None,
                "recovered": False,
                "delete_action": "indeterminate",
                "reason": str(error_item["reason"]),
                "next_action": "所有登録のファイルの内容と読取権限を確認する",
                "record_path": str(error_item["record_path"]),
            }
        )

    for item in listed["records"]:
        path = pathlib.Path(item["record_path"])
        raw = item["record"]
        rec_repo = raw.get("repo")
        if target_repo is not None and (not isinstance(rec_repo, str) or pathlib.Path(rec_repo).resolve() != target_repo):
            continue
        alloc = _lane_records.allocation(dict(raw)) if isinstance(raw.get("lane"), str) else None
        integration = raw.get("integration")
        phase = integration.get("phase") if isinstance(integration, dict) else None
        is_recovered = _lane_records.recovered(raw)
        base_entry: dict[str, typing.Any] = {
            "lane": raw.get("lane") or path.stem,
            "display_lane": _lane_records.display_lane(raw) if isinstance(raw.get("lane"), str) else None,
            "repo": rec_repo,
            "base_branch": raw.get("base_branch"),
            "remaining_wis": alloc["remaining_wis"] if alloc else [],
            "delegate_sessions": _lane_records.delegate_sessions(alloc["lane_wis"]) if alloc else [],
            "wis_count": len(alloc["lane_wis"]) if alloc is not None else None,
            "processed_count": len(alloc["lane_wis"]) - len(alloc["remaining_wis"]) if alloc is not None else None,
            "integration_phase": phase,
            "recovered": is_recovered,
            "record_path": str(path),
        }
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict) or not isinstance(record.get("lane"), str):
                raise ValueError(Check.OWNER.explain("所有登録に有効なlaneが無い"))
            if path.stem != record["lane"]:
                raise ValueError(Check.MISTAKE.explain("登録のファイル名と割当識別子が異なる"))
            if _lane_records.repository_gone(record):
                entries.append({**base_entry, "delete_action": "removable"})
                continue
            lookup = _lane_records.cleanup_repository(record)
            state = _lane_records.resource_state(record, lookup=lookup)
            data = lane_worktree_cleanup.eligibility(
                record,
                lookup,
                state,
                record_path=path,
                wait_release=False,
                callers=callers,
                read_only=True,
            )
            worker_running = (
                data.reason is not None
                and state.worktree_path
                and (
                    lane_run.is_running(path, record) or bool(_lane_activity.running_sessions(pathlib.Path(record["worktree"])))
                )
            )
        except _lane_records.record_errors() as error:
            if not path.exists():
                continue
            has_indeterminate = True
            next_action = (
                error.next_action
                if isinstance(error, managed_temp.ManagedTempError)
                else "リポジトリ・登録の状態を確認してから再実行する"
            )
            entries.append({**base_entry, "delete_action": "indeterminate", "reason": str(error), "next_action": next_action})
            continue

        if not path.exists():
            # 読む間に回収されたレーン。  # pyfltr: allow-comment
            continue
        if is_recovered and state.absent:
            entries.append({**base_entry, "delete_action": "recovered_absent"})
        elif is_recovered and not state.absent and data.reason:
            entries.append({**base_entry, "delete_action": "recovered_waiting", "reason": data.reason})
        elif data.reason:
            entry: dict[str, typing.Any] = {
                **base_entry,
                "delete_action": "retained",
                "reason": data.reason,
                "worker_running": worker_running,
            }
            if (
                not is_recovered
                and phase == "finalized"
                and alloc is not None
                and alloc["remaining_wis"] != alloc["lane_wis"]
                and not alloc["integrated"]
            ):
                entry["can_recover"] = True
            entries.append(entry)
        else:
            entries.append({**base_entry, "delete_action": "removable"})
    return entries, has_indeterminate


def recover(callers: frozenset[str], lane: str, repo: pathlib.Path | None = None) -> dict[str, typing.Any]:
    """部分統合済みの1割当を中断して番号を空ける。

    再開は`atk lane create --integration-worktree`で行う。  pyfltr: allow-comment
    """
    path = _lane_records.find_lane(lane, repo)
    result: dict[str, typing.Any] = {"recovered": [], "retained": []}
    try:
        with _lane_records.lane_locked(path, blocking=False):
            value = json.loads(path.read_text(encoding="utf-8"))
            if path.stem != value["lane"]:
                raise ValueError(Check.MISTAKE.explain("登録のファイル名と割当識別子が異なる"))
            _lane_records.require_writable(value, callers)
            if not _lane_records.recovered(value):
                suspend_record(value, path)
            result["recovered"].append({"record_path": str(path), "worktree": value["worktree"], **value["recovery"]})
    except _lane_records.record_errors() as error:
        result["retained"].append(retained_resource(path, error))
    return result


def cleanup_for_exit(repo: pathlib.Path | None) -> dict[str, typing.Any]:
    """主の会話の終了時に、使い終えた割当のレーン資源と登録外資源を回収する。

    委譲先の終了では回収しない。  pyfltr: allow-comment
    """
    if delegated_session.is_delegated(os.environ):
        return {"removed": [], "retained": [], "recovered": [], "missing": []}
    orphan_target = None
    orphan_error = None
    try:
        orphan_target = exit_orphan_target(repo)
    except _lane_records.record_errors() as error:
        orphan_error = str(error)
    result = cleanup(_lane_records.caller_sessions(), wait_release=False)
    if orphan_target is not None:
        try:
            result["orphans"] = cleanup_orphans(*orphan_target, pathlib.Path.cwd())
            _lane_records.save(pathlib.Path(result["result_path"]), result)
        except _lane_records.record_errors() as error:
            orphan_error = str(error)
    if orphan_error is not None:
        result["orphan_cleanup_error"] = orphan_error
        outcome.report_warning(
            f"終了時に登録外資源の回収を確認できない: {orphan_error}",
            next_action="`atk lane delete --list --repo <統合先worktree>`で残る資源と理由を確認してください",
        )
    if result["retained"]:
        outcome.report_warning(
            "終了時に回収できない登録済みレーン資源を保持した",
            next_action=f"{result.get('result_path')}の理由を解消し、`atk lane delete`を実行してください",
        )
    if result.get("orphans", {}).get("retained"):
        outcome.report_warning(
            "終了時に回収できない登録外資源を保持した",
            next_action="`atk lane delete --list --repo <統合先worktree>`で保持理由と残る資源を確認してください",
        )
    return result
