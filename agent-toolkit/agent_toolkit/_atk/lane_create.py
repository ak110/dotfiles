from __future__ import annotations

import argparse
import contextlib
import copy
import datetime
import json
import pathlib
import subprocess
import typing

from agent_toolkit._atk import config_repositories, config_settings, lane_stage, prepare_outputs
from agent_toolkit._atk import lane_claims as _lane_claims
from agent_toolkit._atk import lane_integration_input as _lane_integration_input
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk import worktree_usage as _lane_activity
from agent_toolkit._atk.loop_state import drain
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.worktree_procedures import PROJECT_FILE, parse_commands
from agent_toolkit._common import private_notes, worktree_hooks
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.wi_layout import DATED_NAME
lazy from agent_toolkit._atk import lane_workers, lane_worktree_cleanup


def _initial_launch_time() -> str:
    return datetime.datetime.now().astimezone().isoformat()


def _record_start_if_missing(record: dict[str, typing.Any]) -> None:
    if "lane_started_at" not in record:
        record["lane_started_at"] = _initial_launch_time()


def prepare(record: dict[str, typing.Any], path: pathlib.Path) -> None:
    repo = pathlib.Path(record["repo"])
    worktree = pathlib.Path(record["worktree"])
    branch = record["branch"]
    refs = _lane_records.branches(repo)
    recovery = record.get("recovery", {})
    resuming = recovery.get("phase") == "resuming"
    if resuming and _lane_records.git(repo, "rev-parse", f"refs/heads/{branch}") != recovery["head"]:
        raise ValueError(Check.DATA.explain("中断した専用ブランチのHEADが変わっている。保存した成果を確認する"))
    existing_worktrees = _lane_records.worktrees(repo)
    if str(worktree) not in existing_worktrees:
        if worktree.exists():
            raise ValueError(Check.DATA.explain("作成先に未登録の実体がある。登録と残った資源を確認する"))
        if record.get("project_hook"):
            directory = _lane_records.hook_diagnostics(record, "WorktreeCreate")
            created = worktree_hooks.create(
                repo,
                record["hook_name"],
                _lane_records.hook_session(),
                record["procedure_timeout"],
                diagnostics_directory=directory,
            )
            if str(created) in existing_worktrees:
                raise ValueError(Check.DATA.explain("WorktreeCreateフックが既存の作業ツリーを返した。別所有の資源を保持した"))
            record["worktree"] = str(created)
            _lane_records.save(path, record)
            worktree = created
        elif record["commands"].get("create"):
            _lane_records.procedure(record, "create")
        elif branch in refs:
            if not resuming and _lane_records.git(repo, "rev-parse", f"refs/heads/{branch}") != record["initial_head"]:
                raise ValueError(Check.DATA.explain("作成途中のブランチが開始HEADから変わっている。成果を確認して回復する"))
            _lane_records.git(repo, "worktree", "add", str(worktree), branch)
        else:
            _lane_records.git(repo, "worktree", "add", "-b", branch, str(worktree), record["initial_head"])
    registered = _lane_records.worktrees(repo).get(str(worktree))
    if _lane_records.common(worktree) != record["common_dir"]:
        raise ValueError(Check.DATA.explain("作成先のGit共通ディレクトリが所有記録と異なる。途中資源を保持した"))
    if record.get("project_hook") and registered and registered != branch:
        create_args = () if resuming else ("-c",)
        _lane_records.git(worktree, "-c", "submodule.recurse=false", "switch", *create_args, branch)
        registered = _lane_records.worktrees(repo).get(str(worktree))
    if registered == "":
        branch_arguments = () if branch in refs else ("-c",)
        start_arguments = (record["initial_head"],) if branch_arguments else ()
        _lane_records.git(worktree, "-c", "submodule.recurse=false", "switch", *branch_arguments, branch, *start_arguments)
        registered = _lane_records.worktrees(repo).get(str(worktree))
    if registered != branch or _lane_records.common(worktree) != record["common_dir"]:
        raise ValueError(Check.DATA.explain("作成先のGit登録が入力と一致しない。記録と作成先を確認する"))
    outputs = record["commands"].get("prepare_outputs", [])
    absent = prepare_outputs.absent_roots(worktree, outputs)
    _lane_records.procedure(record, "prepare")
    if outputs:
        record["prepare_outputs"] = {"roots": [root.as_posix() for root in absent] if record["commands"].get("prepare") else []}
    record["ready"] = True
    _record_start_if_missing(record)
    if resuming:
        record["resumed_head"] = recovery["head"]
        record.pop("recovery")
    _lane_records.save(path, record)


def _same_target(record: dict[str, typing.Any], repo: pathlib.Path, common: str, branch: str, bounded: bool) -> bool:
    return (
        record["common_dir"] == common
        and record["base_branch"] == branch
        and (not bounded or pathlib.Path(record["repo"]) == repo)
    )


def _only_owned_branch(record: dict[str, typing.Any], state: _lane_records.ResourceState) -> bool:
    return (
        bool(record.get("ready"))
        and state.branch
        and not state.worktree_path
        and not state.worktree_registered
        and record["branch"] not in _lane_records.worktrees(pathlib.Path(record["repo"])).values()
    )


def _has_pending(current: dict[str, typing.Any]) -> bool:
    return bool(current["remaining_wis"])


def slot_records(repository: config_settings.ConfiguredRepository) -> list[tuple[pathlib.Path, dict[str, typing.Any]]]:
    """対象（リポジトリとブランチ）のレーンの番号を使っている割当の登録。読めない登録は数えない。
    pyfltr: allow-comment(判断の理由)
    """
    common = str(repository.common_dir)
    return [
        (pathlib.Path(entry["record_path"]), record)
        for entry in _lane_records.list_resources()["records"]
        if _lane_records.holds_slot(record := entry["record"], common)
        and (
            repository.branch is None
            or _lane_records.registered_branch(repository.worktree, str(record.get("base_branch") or "")) == repository.branch
        )
    ]


def _occupied(common: str, path: pathlib.Path) -> dict[str, str]:
    names: dict[str, str] = {}
    for entry in _lane_records.list_resources()["records"]:
        record = entry["record"]
        if not _lane_records.holds_slot(record, common) or entry["record_path"] == str(path):
            continue
        for value in (record.get("worktree"), record.get("hook_name")):
            if isinstance(value, str):
                names[value] = str(record.get("lane"))
    return names


def _held_by_other_allocation(common: str, worktree: pathlib.Path, lane: str) -> bool:
    for entry in _lane_records.list_resources()["records"]:
        record = entry["record"]
        if _lane_records.holds_slot(record, common) and record.get("worktree") == str(worktree) and record.get("lane") != lane:
            return True
    return False


def _slot_range(
    repo: pathlib.Path, branch: str, subscription_only: str | None, wis: typing.Collection[str]
) -> tuple[str, range]:
    prefix = _lane_records.slot_prefix(subscription_only)
    limit = (
        _lane_records.lane_limit(repo, branch)
        if subscription_only is None
        else _lane_records.lane_limit(repo, branch, surplus_wis=wis)
    )
    return prefix, range(1, limit + 1)


def _same_kind_held(common: str, path: pathlib.Path, *, surplus: bool, scope: str | None) -> list[str]:
    found: list[str] = []
    for entry in _lane_records.list_resources()["records"]:
        record = entry["record"]
        if not _lane_records.holds_slot(record, common) or entry["record_path"] == str(path):
            continue
        if scope is not None and config_repositories.branch_slug(str(record.get("base_branch") or "")) != scope:
            continue
        if (record.get("subscription_only") is not None) == surplus:
            found.append(f"{_lane_records.display_lane(record)}: {record.get('lane')}")
    return found


def _free_slot(
    repo: pathlib.Path,
    scope: str | None,
    occupied: dict[str, str],
    prefix: str,
    numbers: range,
    *,
    same_kind: list[str] | None = None,
) -> tuple[str, pathlib.Path]:
    if same_kind is not None and len(same_kind) >= len(numbers):
        raise ValueError(
            Check.OWNER.explain(
                f"上限{len(numbers)}の内側に空き番号が無い（{'; '.join(same_kind)}）。上限外の番号では作らない。"
                "`atk lane delete --list --summary`で各割当の保持理由を確かめ、"
                "使い終えた割当を`atk lane delete --lane <割当識別子>`で回収してから再実行する。"
                "取り込みを終えた割当は公開前でも回収できる"
            )
        )
    registered = _lane_records.worktrees(repo)
    held = []
    for number in numbers:
        slot = f"{prefix}-{number:02d}"
        worktree = _lane_records.fixed_worktree(repo, slot, scope)
        owner = occupied.get(str(worktree)) or occupied.get(_lane_records.resource_name(slot, scope))
        if owner is None and str(worktree) not in registered and not worktree.exists():
            return slot, worktree
        held.append(f"{slot}: {owner or '登録の無い作業ツリー'}")
    raise ValueError(
        Check.OWNER.explain(
            f"上限{len(numbers)}の内側に空き番号が無い（{'; '.join(held)}）。上限外の番号では作らない。"
            "`atk lane delete --list --summary`で各割当の保持理由を確かめ、"
            "使い終えた割当を`atk lane delete --lane <割当識別子>`で回収してから再実行する。"
            "取り込みを終えた割当は公開前でも回収できる"
        )
    )


def _resume_suspended(
    repo: pathlib.Path, scope: str | None, record: dict[str, typing.Any], path: pathlib.Path, prefix: str, numbers: range
) -> None:
    with _lane_records.placement_locked(record["common_dir"], scope):
        branch_head = _lane_records.git(repo, "rev-parse", f"refs/heads/{record['branch']}")
        if branch_head != record["recovery"]["head"]:
            raise ValueError(Check.DATA.explain("中断した専用ブランチのHEADが変わっている。保存した成果を確認する"))
        same_kind = _same_kind_held(
            record["common_dir"], path, surplus=prefix == _lane_records.slot_prefix("claude"), scope=scope
        )
        slot, worktree = _free_slot(repo, scope, _occupied(record["common_dir"], path), prefix, numbers, same_kind=same_kind)
        _lane_records.exclude_placement(_lane_records.main_worktree(repo))
        worktree.parent.mkdir(parents=True, exist_ok=True)
        record.update(
            display_lane=slot,
            worktree=str(worktree),
            hook_name=_lane_records.resource_name(slot, scope),
            ready=False,
            teardown_done=False,
        )
        record["recovery"]["phase"] = "resuming"
        _lane_records.save(path, record)


def _integration_input(args: argparse.Namespace) -> tuple[pathlib.Path, str] | None:
    requested = getattr(args, "integration_worktree", None)
    if requested is None:
        if args.repo is None or not args.base_branch:
            raise ValueError(
                Check.MISTAKE.explain("--repoと--base-branchを一緒に指定するか、--integration-worktreeだけを指定する")
            )
        return None
    if args.repo is not None or args.base_branch is not None:
        raise ValueError(Check.MISTAKE.explain("--integration-worktreeは--repo・--base-branchと併用できない"))
    if not requested.is_absolute():
        raise ValueError(Check.MISTAKE.explain("--integration-worktreeに登録済みの作業ツリーの絶対パスを指定する"))
    worktree = requested.resolve()
    try:
        ref = _lane_records.git(worktree, "symbolic-ref", "--quiet", "HEAD")
        branch = ref.removeprefix("refs/heads/")
        if ref == branch or _lane_records.worktrees(worktree).get(str(worktree)) != branch:
            raise ValueError(Check.DATA.explain("登録とチェックアウトが一致しない"))
    except subprocess.TimeoutExpired:
        raise
    except (OSError, ValueError) as exc:
        raise ValueError(
            Check.MISTAKE.explain(
                f"統合先worktreeのブランチを確定できない: {worktree}。"
                "ブランチをチェックアウトした登録済みの作業ツリーを指定する"
            )
        ) from exc
    return worktree, branch


def create(args: argparse.Namespace, callers: frozenset[str]) -> dict[str, typing.Any]:
    """準備の前に割当を登録し、準備済み資源を返す。失敗時も登録を保持する。 pyfltr: allow-comment(判断の理由)"""
    if target := _integration_input(args):
        worktree, branch = target
        resolved = argparse.Namespace(**(vars(args) | {"repo": worktree, "base_branch": branch}))
        result = _create(resolved, callers, bounded=True)
        return {**result, "integration_worktree": str(worktree)}
    return _create(args, callers)


def _require_toplevel(repo: pathlib.Path) -> None:
    if _lane_records.git(repo, "rev-parse", "--is-bare-repository") == "true":
        return
    top = pathlib.Path(_lane_records.git(repo, "rev-parse", "--show-toplevel")).resolve()
    if top != repo:
        raise ValueError(
            Check.MISTAKE.explain(
                f"--repoに作業ツリーの最上位を指定する: {top}（指定は{repo}）。作業ツリーの配下のディレクトリは受け付けない"
            )
        )


def _tracked_commands(repo: pathlib.Path, commit: str) -> tuple[dict[str, typing.Any], str] | None:
    """統合先に入っている手順だけを使い、作業ツリーの未コミットの内容は使わない。 pyfltr: allow-comment(判断の理由)"""
    if not _lane_records.git(repo, "ls-tree", "--name-only", commit, "--", PROJECT_FILE):
        return None
    source = f"{commit}:{PROJECT_FILE}"
    return parse_commands(_lane_records.git(repo, "show", source)), source


def _require_single_creator(project_hook: bool, commands: dict[str, typing.Any]) -> None:
    if project_hook and commands.get("create"):
        raise ValueError(Check.MISTAKE.explain("WorktreeCreateフックとcreate手順は同時に指定できない"))


def _changes_subscription(existing: dict[str, typing.Any], requested: str | None) -> bool:
    current = existing.get("subscription_only")
    if requested is None:
        return False
    if requested == "none":
        if current is None:
            return False
        _require_no_unfinished_integration(existing)
        return True
    if requested == current:
        return False
    if current is None:
        raise ActionableError(
            Check.MISTAKE.explain(f"既存の割当{existing['lane']}は通常のレーンで、--subscription-onlyを後から付けられない"),
            next_action="余った枠だけで進めるWIは、別の--laneで新しいレーンを作って割り当てる",
        )
    _require_no_unfinished_integration(existing)
    return True


def _create(args: argparse.Namespace, callers: frozenset[str], *, bounded: bool = False) -> dict[str, typing.Any]:
    force = bool(getattr(args, "force", False))
    reason = (getattr(args, "reason", None) or "").strip() or None
    if not force and getattr(args, "reason", None) is not None:
        raise ValueError(Check.MISTAKE.explain("--reasonは--forceと併せて指定する"))
    if not _lane_records.LANE.fullmatch(args.lane):
        raise ValueError(Check.MISTAKE.explain("レーンはlane-NNか、新設の割当ではlane-<先頭WIのID>で指定する"))
    automatic = not _lane_records.LANE_SLOT.fullmatch(args.lane)
    if automatic and args.worktree is not None:
        raise ValueError(
            Check.MISTAKE.explain("lane-<先頭WIのID>の割当は固定作成先の空き番号を使うため、--worktreeと併用しない")
        )
    for path in (args.repo, args.worktree, args.commands_file):
        if path is not None and not path.is_absolute():
            raise ValueError(Check.MISTAKE.explain("リポジトリ・作成先・手順は絶対パスで指定する"))
    subscription_only = getattr(args, "subscription_only", None)
    repo = args.repo.resolve()
    _require_toplevel(repo)
    common = _lane_records.common(repo)
    if not args.wi or not all(DATED_NAME.fullmatch(name) for name in args.wi):
        raise ValueError(Check.MISTAKE.explain("--wiには割り当てるWIのファイル名（YYYYMMDD-HHMMSS-NNN.md）を指定する"))
    commands = _lane_records.commands(args.commands_file)
    project_hook = worktree_hooks.configured(repo)
    _require_single_creator(project_hook, commands)
    scope = _lane_records.branch_scope(repo, args.base_branch)
    limit_branch = _lane_records.registered_branch(repo, args.base_branch)
    fixed = None if args.worktree or automatic else _lane_records.fixed_worktree(repo, args.lane, scope)
    if fixed is not None and _held_by_other_allocation(common, fixed, args.lane):
        fixed, automatic = None, True
    path = _lane_records.record_path(common, args.base_branch, args.lane)
    with _lane_records.lane_locked(path, operation="`atk lane create`") as lock:
        if path.exists():
            existing = json.loads(path.read_text(encoding="utf-8"))
            if not _same_target(existing, repo, common, args.base_branch, bounded):
                raise ValueError(Check.MISTAKE.explain("既存レーンのリポジトリか統合先が入力と異なる。登録の値で再実行する"))
            moves = _changes_subscription(existing, subscription_only)
            _lane_records.drop_selection_file(existing)
            previous_wis = list(existing.get("wis", []))
            active = _lane_claims.active(existing)
            if set(args.wi) != set(previous_wis):
                _require_no_unfinished_integration(existing)
            removed_foreign: list[str] = []
            if _is_wi_shrink(existing, args):
                wis_only = _validate_wi_shrink(existing, args, callers, active, force=force, removed_foreign=removed_foreign)
            elif force:
                raise ValueError(
                    Check.MISTAKE.explain("--forceは、同一ホストの他の会話が所有するWIを割当から外す--wiの縮小でのみ指定できる")
                )
            else:
                _lane_records.require_writable({**existing, "wis": sorted(active)}, callers)
                wis_only = _adds_wis_only(existing, args)
            if moves and existing.get("ready") and not existing.get("recovery") and pathlib.Path(existing["worktree"]).is_dir():
                # 途中の成果を引き継ぐため、ブランチを統合先へ進めない。 pyfltr: allow-comment(判断の理由)
                wis_only = True
            existing["wis"] = sorted(set(args.wi))
            existing.pop(_lane_records.RETURNED_KEY, None)
            drain.require_assignable(set(existing["wis"]) - set(previous_wis))
            # 担当の起動と再開も同じ予約を取るため、元の製品の担当が動き出すのと重ならない。 pyfltr: allow-comment(判断の理由)
            vacant = lane_workers.vacate(lane_workers.Lane(path, existing)) if moves else contextlib.nullcontext()
            with vacant, _lane_records.placement_locked(common, scope):
                reopened = _restarted(existing, callers)
                _reopen(existing, reopened)
                _forget_removed(existing)
                current = _lane_records.allocation(existing)
                _lane_records.require_unshared_wis(common, args.base_branch, path, current["lane_wis"])
                original = json.loads(path.read_text(encoding="utf-8"))
                saved = copy.deepcopy(original)
                saved["wis"] = existing["wis"]
                for key in ("selection_file", _lane_records.RETURNED_KEY):
                    saved.pop(key, None)
                if set(existing["wis"]) - set(previous_wis):
                    saved[_lane_records.ASSIGNED_BY] = existing[_lane_records.ASSIGNED_BY] = sorted(callers)
                if moves:
                    if subscription_only == "none":
                        saved.pop("subscription_only", None)
                        existing.pop("subscription_only", None)
                    else:
                        saved["subscription_only"] = existing["subscription_only"] = subscription_only
                _reopen(saved, reopened)
                _forget_removed(saved)
                changed = {"wis"} | {key for key in original | saved if original.get(key) != saved.get(key)}
                _lane_records.save(path, saved)
            try:
                claims = _claim(callers, existing, requested=set(current["lane_wis"]) - set(previous_wis))
            except BaseException as error:
                if note := _restore_allocation(common, scope, path, original, changed, existing["wis"]):
                    raise ValueError(f"{str(error).rstrip('。')}。{note}") from error
                raise
            if _drop_taken(existing, claims):
                saved["wis"] = existing["wis"]
                _lane_records.save(path, saved)
                current = _lane_records.allocation(existing)
            if _take_back(existing, claims):
                saved["handoff"] = existing["handoff"]
                changed.add("handoff")
                _lane_records.save(path, saved)
            # 担当を終えたWIを戻すと、別のレーンが処理中のWIを、ほかの場所が二重に着手する。 pyfltr: allow-comment(判断の理由)
            removed = active - set(current["lane_wis"])
            if wis_only:
                result = dict(saved, record_path=str(path), reused=True, **claims.result())
                result["returned_wis"] = _lane_claims.release(removed, callers)
                if removed_foreign:
                    result["removed_foreign_wis"] = removed_foreign
                    if reason:
                        result["removal_reason"] = reason
                return result
            try:
                result = _reuse(
                    args,
                    callers,
                    existing,
                    current,
                    path,
                    repo=repo,
                    scope=scope,
                    limit_branch=limit_branch,
                    bounded=bounded,
                    commands=commands,
                )
            except BaseException as error:
                _lane_claims.release(claims.started, callers)
                if _placed_without_worktree(existing, original):
                    changed |= _PLACEMENT_KEYS
                notes = [_restore_allocation(common, scope, path, original, changed, existing["wis"])]
                if not set(previous_wis) <= set(args.wi):
                    notes.append(
                        f"既存の割当（{len(previous_wis)}件）を全て--wiへ含めて足すと、ブランチを動かさずに割当だけを増やせる"
                    )
                if isinstance(error, ValueError):
                    reason = "。".join([str(error).rstrip("。"), *filter(None, notes)])
                    if isinstance(error, ActionableError):
                        raise ActionableError(reason, next_action=error.next_action) from error
                    raise ValueError(reason) from error
                raise
            returned = _lane_claims.release(removed, callers)
            return {**result, **claims.result(), "returned_wis": returned}
        if force:
            raise ValueError(Check.MISTAKE.explain("--forceは既存レーンの--wi縮小でのみ指定できる"))
        drain.require_new_lane()
        new_subscription_only = None if subscription_only == "none" else subscription_only
        prefix, numbers = _slot_range(repo, limit_branch, new_subscription_only, args.wi)
        initial_head = _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{args.base_branch}")
        commands_source = None if args.commands_file is None else str(args.commands_file)
        if commands_source is None and (tracked := _tracked_commands(repo, initial_head)) is not None:
            commands, commands_source = tracked
            _require_single_creator(project_hook, commands)
        branch_lane = (
            f"improvement-{args.lane}"
            if new_subscription_only is not None and not args.lane.startswith("improvement-")
            else args.lane
        )
        branch = args.branch or _lane_records.resource_name(branch_lane, config_repositories.branch_slug(args.base_branch))
        _lane_records.git(repo, "check-ref-format", "--branch", branch)
        if branch in _lane_records.branches(repo):
            raise ValueError(
                Check.DATA.explain(f"専用ブランチが既にある: {branch}。登録のあるレーンを再利用するか別名を指定する")
            )
        with _lane_records.placement_locked(common, scope):
            display = args.lane
            occupied = _occupied(common, path)
            same_kind = _same_kind_held(common, path, surplus=new_subscription_only is not None, scope=scope)
            parts = _lane_records.slot_parts(display)
            if not automatic and (parts is None or parts[0] != prefix or parts[1] not in numbers):
                if args.worktree is not None:
                    raise ValueError(
                        Check.MISTAKE.explain(
                            f"指定番号{display}はレーン数の上限{len(numbers)}の範囲外。"
                            f"{prefix}-{numbers.start:02d}から始まる上限内の番号を指定する"
                        )
                    )
                fixed, automatic = None, True
            if automatic:
                display, worktree = _free_slot(repo, scope, occupied, prefix, numbers, same_kind=same_kind)
            elif len(same_kind) >= len(numbers):
                _free_slot(repo, scope, occupied, prefix, numbers, same_kind=same_kind)
                raise AssertionError
            elif fixed is None:
                worktree = args.worktree.resolve()
                if worktree.exists():
                    raise ValueError(Check.DATA.explain(f"作成先が既にある: {worktree}。未使用の作成先を指定する"))
                if _lane_records.resource_name(display, scope) in occupied or str(worktree) in occupied:
                    raise ValueError(
                        Check.DATA.explain(
                            f"指定番号{display}または作成先は使用中。`atk lane delete --list --summary`で保持理由を確かめる"
                        )
                    )
            else:
                worktree = fixed
                if str(worktree) in occupied or _lane_records.resource_name(display, scope) in occupied:
                    display, worktree = _free_slot(repo, scope, occupied, prefix, numbers, same_kind=same_kind)
                elif worktree.exists() or str(worktree) in _lane_records.worktrees(repo):
                    raise ValueError(
                        Check.DATA.explain(
                            f"固定作成先に登録の無い資源がある: {worktree}。"
                            "内容とGit登録を確認し、成果を保存してから移動または削除して再実行する"
                        )
                    )
            if fixed is not None or automatic:
                _lane_records.exclude_placement(_lane_records.main_worktree(repo))
                worktree.parent.mkdir(parents=True, exist_ok=True)
            record: dict[str, typing.Any] = {
                "lane": args.lane,
                "display_lane": display,
                "repo": str(repo),
                "common_dir": common,
                "base_branch": args.base_branch,
                "branch": branch,
                "worktree": str(worktree),
                "managed_temp": None,
                "wis": sorted(set(args.wi)),
                _lane_records.ASSIGNED_BY: sorted(callers),
                "commands": commands,
                **({} if commands_source is None else {"commands_source": commands_source}),
                "procedure_timeout": args.timeout,
                "initial_head": initial_head,
                "record_path": str(path),
                "ready": False,
                "teardown_done": False,
                "project_hook": project_hook,
                "hook_name": _lane_records.resource_name(display, scope),
                **({} if new_subscription_only is None else {"subscription_only": new_subscription_only}),
            }
            allocated = _lane_records.allocation(record)["lane_wis"]
            _lane_records.require_unshared_wis(common, args.base_branch, path, allocated)
            _lane_records.save(path, record)
        try:
            claims = _claim(callers, record, requested=set(allocated))
        except BaseException:
            _lane_records.retire_record(path, lock)
            raise
        if _drop_taken(record, claims):
            _lane_records.save(path, record)
        try:
            prepare(record, path)
        except BaseException:
            _lane_claims.release(claims.started, callers)
            raise
        return dict(record, record_path=str(path), reused=False, **claims.result())


def _claim(callers: frozenset[str], record: dict[str, typing.Any], *, requested: set[str]) -> _lane_claims.Claims:
    """割り当ての未処置のWIに着手する。 pyfltr: allow-comment(判断の理由)"""
    pending = set(_lane_records.allocation(record)["remaining_wis"])
    return _lane_claims.claim(pending, callers, requested=requested & pending, handed=_lane_claims.handed_off(record))


def _restarted(record: dict[str, typing.Any], callers: frozenset[str]) -> set[str]:
    """処置を終えた後に、操作する会話が着手し直して処理中にしているWIを返す。

    着手していないWIは、WIを足すために割当の全件を並べただけの場合があるため含めない。
    pyfltr: allow-comment(判断の理由)
    """
    current = _lane_records.allocation(record)
    settled = set(current["lane_wis"]) - set(current["remaining_wis"])
    held = _lease.current_leases(private_notes.default_private_notes(), sorted(settled)).keys()
    return held - _lane_records.foreign_holders(settled, callers).keys()


def _reopen(record: dict[str, typing.Any], names: set[str]) -> None:
    """着手し直したWIを未処置へ戻す（保存は呼び出し側が行う）。 pyfltr: allow-comment(判断の理由)"""
    _lane_records.allocation(record)
    for name in names:
        del record["treatments"][name]


def _forget_removed(record: dict[str, typing.Any]) -> None:
    """割当から外したWIの処置を消し、足し直した時に処置済みと数えないようにする（保存は呼び出し側が行う）。
    pyfltr: allow-comment(判断の理由)
    """
    for name in record.get("treatments", {}).keys() - set(record["wis"]):
        del record["treatments"][name]


def _drop_taken(record: dict[str, typing.Any], claims: _lane_claims.Claims) -> bool:
    """別の会話か場所が所有するWIを割り当てから外し、外したかを返す（保存は呼び出し側が行う）。
    pyfltr: allow-comment(判断の理由)
    """
    taken = {name for name, _reason in claims.taken}
    if taken:
        record["wis"] = [name for name in record["wis"] if name not in taken]
    return bool(taken)


def _take_back(record: dict[str, typing.Any], claims: _lane_claims.Claims) -> bool:
    """前の受け渡しで手放し、着手し直したWIを受け渡しから外し、外したかを返す（保存は呼び出し側が行う）。
    pyfltr: allow-comment(判断の理由)
    """
    handoff = record.get("handoff") or {}
    waiting = {name for name, _reason in (*claims.not_started, *claims.taken)}
    left = [name for name in handoff.get("unfinished", []) if name in waiting or name not in record["wis"]]
    if left == handoff.get("unfinished", []):
        return False
    record["handoff"] = handoff | {"unfinished": left}
    return True


def _reuse(
    args: argparse.Namespace,
    callers: frozenset[str],
    existing: dict[str, typing.Any],
    current: dict[str, typing.Any],
    path: pathlib.Path,
    *,
    repo: pathlib.Path,
    scope: str | None,
    limit_branch: str,
    bounded: bool,
    commands: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    if args.commands_file is not None:
        existing.update(commands=commands, commands_source=str(args.commands_file))
    elif not existing.get("ready") and str(existing.get("commands_source")).endswith(f":{PROJECT_FILE}"):
        # 準備に失敗した手順を統合先で直した後は、直した手順でやり直す。 pyfltr: allow-comment(判断の理由)
        base = _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{existing['base_branch']}")
        if (tracked := _tracked_commands(repo, base)) is not None:
            _require_single_creator(bool(existing.get("project_hook")), tracked[0])
            existing.update(commands=tracked[0], commands_source=tracked[1])
    recovery = existing.get("recovery", {})
    if recovery.get("suspended") and recovery.get("phase") == "started":
        raise ValueError("中断でworktreeの解放が未完了。同じ`atk lane delete --suspend`を再実行する")
    registered = _lane_records.worktrees(repo).get(existing["worktree"])
    # 中断したレーンの番号は別のレーンが使っていることがあり、その登録は外さない。 pyfltr: allow-comment(判断の理由)
    if (
        registered is not None
        and not _lane_records.recovered(existing)
        and _lane_records.path_absent(pathlib.Path(existing["worktree"]))
    ):
        lane_worktree_cleanup.require_saved_commits(repo, existing)
        _lane_records.git(repo, "worktree", "remove", "--force", existing["worktree"])
        registered = None
    lost_worktree = (
        registered is None
        and not recovery
        and _has_pending(current)
        and _only_owned_branch(existing, _lane_records.resource_state(existing))
    )
    if lost_worktree:
        head = _lane_records.git(repo, "rev-parse", f"refs/heads/{existing['branch']}")
        existing["recovery"] = {"phase": "done", "head": head}
    if _lane_records.recovered(existing):
        if not bounded and not lost_worktree:
            raise ValueError(Check.MISTAKE.explain("中断したレーンは--integration-worktreeで再開する"))
        prefix, numbers = _slot_range(repo, limit_branch, existing.get("subscription_only"), current["remaining_wis"])
        _resume_suspended(repo, scope, existing, path, prefix, numbers)
    if not existing.get("ready"):
        prepare(existing, path)
        return dict(existing, record_path=str(path), reused=True)
    if not pathlib.Path(existing["worktree"]).is_dir():
        raise ValueError(
            f"再利用元のworktreeが無い: {existing['worktree']}。"
            f"`atk lane delete --lane {existing['lane']}`で登録を回収してから再実行する"
        )
    if registered == existing["branch"]:
        refresh_finalized_lane(existing, current, callers)
        _record_start_if_missing(existing)
        _lane_records.save(path, existing)
        return dict(existing, record_path=str(path), reused=True)
    raise ValueError(f"レーンの作成が未完了: {path}。記録と残った資源を確認して回復する")


_PLACEMENT_KEYS = frozenset({"display_lane", "worktree", "hook_name", "ready", "teardown_done", "recovery"})


def _placed_without_worktree(record: dict[str, typing.Any], original: dict[str, typing.Any]) -> bool:
    """中断したレーンへ番号を割り当てた後、作業ツリーができる前に失敗したか。
    作業ツリーが残る失敗では、番号を戻すと、残った作業ツリーがブランチを使い続けて次の再開も失敗する。
    作業ツリーを失っただけのレーンは元の登録が番号を持つため、戻すと、その間に番号を取った別のレーンと重なる。
    pyfltr: allow-comment(判断の理由)
    """
    if record.get("recovery", {}).get("phase") != "resuming" or not _lane_records.recovered(original):
        return False
    try:
        state = _lane_records.resource_state(record)
    except OSError, ValueError, subprocess.SubprocessError:
        return False
    return not (state.worktree_path or state.worktree_registered)


def _require_no_unfinished_integration(existing: dict[str, typing.Any]) -> None:
    if lane_stage.stage(existing) is lane_stage.Stage.INTEGRATING:
        raise ValueError(
            Check.OWNER.explain(
                f"取り込みの途中（{existing['integration'].get('phase')}）のレーンのWIは変えられない。取り込みの完了後に同じ指定で再実行する"
            )
        )


def _is_wi_shrink(existing: dict[str, typing.Any], args: argparse.Namespace) -> bool:
    """既存の割当からWIを外す縮小の指定かを返す。 pyfltr: allow-comment(判断の理由)"""
    if args.commands_file is not None:
        return False
    return set(args.wi) < set(existing.get("wis", []))


def _validate_wi_shrink(
    existing: dict[str, typing.Any],
    args: argparse.Namespace,
    callers: frozenset[str],
    active: set[str],
    *,
    force: bool,
    removed_foreign: list[str],
) -> bool:
    """WI縮小の可否を検証し、ブランチを動かさずにwisだけを更新してよいかを返す。

    外すWIのうち、このレーンが今も担当するもの（`active`）のすべてが他会話の所有中の場合だけブランチ非移動の縮小（True）とし、
    通常WIを含む縮小は既存の再利用経路（False）へ渡す。 pyfltr: allow-comment(判断の理由)
    """
    if remaining_foreign := _lane_records.foreign_leases_for_wis(active & set(args.wi), callers, local_only=False):
        raise ValueError(
            Check.OWNER.explain(
                f"縮小後の割当に、別の会話が所有するWIが残る: {', '.join(remaining_foreign)}。そのWIを--wiから外して再実行する"
            )
        )
    removed = sorted(active - set(args.wi))
    if not removed or len(_lane_records.foreign_leases_for_wis(removed, callers, local_only=False)) != len(removed):
        if force:
            raise ValueError(
                Check.MISTAKE.explain("--forceは、同一ホストの他の会話が所有するWIを割当から外す--wiの縮小でのみ指定できる")
            )
        _lane_records.require_writable({**existing, "wis": sorted(active)}, callers)
        return False
    if local_foreign := _lane_records.foreign_leases_for_wis(removed, callers, local_only=True):
        if not force:
            raise ValueError(
                Check.OWNER.explain(
                    f"割当{existing['lane']}から外すWIは、同一ホストの別の会話が所有して処理中: {', '.join(local_foreign)}。"
                    "作業ツリーに稼働中の担当がないことを確認し、`--force`を付けて再実行する"
                )
            )
        worktree = pathlib.Path(existing["worktree"])
        if worktree.is_dir() and (activity := _lane_activity.worktree_activity(worktree, wait_release=False, own=callers)):
            raise ValueError(
                Check.OWNER.explain(
                    f"作業ツリーが稼働中のため、同一ホストの他の会話が所有するWIを外せない: {activity}。"
                    "稼働の終了後に再実行する"
                )
            )
        removed_foreign.extend(local_foreign)
    worktree = pathlib.Path(existing["worktree"])
    integrating = lane_stage.stage(existing) is lane_stage.Stage.INTEGRATING
    return bool(existing.get("ready") and not existing.get("recovery") and worktree.is_dir() and not integrating)


def _adds_wis_only(existing: dict[str, typing.Any], args: argparse.Namespace) -> bool:
    """既存の割当をすべて含めてWIを足すだけの指定かを返す。

    取り込み準備中のレーンへ、ブランチを統合先へ進めずに割当だけを足すためにある（再開の経路はfast-forwardを試みる）。
    pyfltr: allow-comment(判断の理由)
    """
    if args.commands_file is not None:
        return False
    return set(existing.get("wis", [])) < set(args.wi) and _keeps_branch(existing)


def _keeps_branch(existing: dict[str, typing.Any]) -> bool:
    """WIを足す時に、ブランチを統合先へ進めずに済むか。 pyfltr: allow-comment(判断の理由)"""
    worktree = pathlib.Path(existing["worktree"])
    if not existing.get("ready") or existing.get("recovery") or not worktree.is_dir():
        return False
    if not existing.get("integration"):
        return True
    head = _lane_records.git(worktree, "rev-parse", "HEAD")
    base = _lane_records.git(pathlib.Path(existing["repo"]), "rev-parse", f"refs/heads/{existing['base_branch']}")
    return not _lane_records.is_ancestor(worktree, head, base)


def _restore_allocation(
    common: str, scope: str | None, path: pathlib.Path, original: dict[str, typing.Any], changed: set[str], attempted: list[str]
) -> str | None:
    """失敗した作成が先に保存した割当の項目を戻し、戻せなければ理由を返す。 pyfltr: allow-comment(判断の理由)"""
    with _lane_records.placement_locked(common, scope):
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            return f"割当のWIを実行前へ戻せない（登録を読めない: {error}）"
        if saved.get("wis") != attempted:
            return f"割当のWIは他の操作が書き換えたため戻していない（現在: {saved.get('wis')}）"
        for key in changed:
            if key in original:
                saved[key] = original[key]
            else:
                saved.pop(key, None)
        _lane_records.save(path, saved)
    return None


def require_addable(record: dict[str, typing.Any], callers: frozenset[str]) -> None:
    """準備を終えたレーンへWIを足せなければ、`atk lane create`と同じ条件で断る。 pyfltr: allow-comment(判断の理由)"""
    _require_no_unfinished_integration(record)
    if _keeps_branch(record):
        return
    if _lane_records.worktrees(pathlib.Path(record["repo"])).get(record["worktree"]) != record["branch"]:
        raise ValueError(Check.DATA.explain(f"レーンの作業ツリーが登録と一致しない: {record['worktree']}"))
    _forward_base(record, _lane_records.allocation(dict(record)), callers)


def refresh_finalized_lane(record: dict[str, typing.Any], current: dict[str, typing.Any], callers: frozenset[str]) -> None:
    if (base := _forward_base(record, current, callers)) is not None:
        _lane_records.git(pathlib.Path(record["worktree"]), "-c", "submodule.recurse=false", "merge", "--ff-only", base)


def _forward_base(record: dict[str, typing.Any], current: dict[str, typing.Any], callers: frozenset[str]) -> str | None:
    """最終化したレーンをfast-forwardする先の統合先のコミット。fast-forwardが要らなければNoneを返す。
    pyfltr: allow-comment(判断の理由)
    """
    if lane_stage.finalized(record) is None or not current["remaining_wis"]:
        return None
    worktree = pathlib.Path(record["worktree"])
    head = _lane_records.git(worktree, "rev-parse", "HEAD")
    base = _lane_records.git(pathlib.Path(record["repo"]), "rev-parse", f"refs/heads/{record['base_branch']}")
    if _lane_integration_input.has_worktree_changes(worktree):
        raise ValueError(
            Check.DATA.explain("再開するレーンに取り込みの後の成果か未コミット変更がある。現在の担当へ戻して成果を検収する")
        )
    if head == base:
        return None
    writers = _lane_activity.unowned_writers((worktree,), _lane_activity.caller_chain() | callers)
    if writers:
        raise ValueError(
            Check.OWNER.explain(
                f"再開するレーンを別の担当が使用中: {[writer.session_id for writer in writers]}。終了を待って再実行する"
            )
        )
    if not _lane_records.is_ancestor(worktree, head, base):
        if head == record.get("resumed_head") and _has_pending(current):
            return None
        raise ValueError(
            Check.DATA.explain(
                "統合先と再開レーンをfast-forwardで対応付けられない。保存済み成果と履歴を検収し、元レーンの資源を再準備する"
            )
        )
    return base
