from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import shlex
import typing

import yaml

from agent_toolkit._atk import (
    config_repositories,
    config_settings,
    lane_prepare_outputs,
    selection_resume,
    selection_validation,
)
from agent_toolkit._atk import lane_activity as _lane_activity
from agent_toolkit._atk import lane_claims as _lane_claims
from agent_toolkit._atk import lane_integration_input as _lane_integration_input
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk.loop import drain
from agent_toolkit._atk.wi import deferred_merge, entries
from agent_toolkit._common import worktree_hooks
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations, selection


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
        raise ValueError(Check.DATA.explain("中断した専用branchのHEADが変わっている。保存した成果を確認する"))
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
                raise ValueError(Check.DATA.explain("WorktreeCreate hookが既存の作業ツリーを返した。別所有の資源を保持した"))
            record["worktree"] = str(created)
            _lane_records.save(path, record)
            worktree = created
        elif record["commands"].get("create"):
            _lane_records.procedure(record, "create")
        elif branch in refs:
            if not resuming and _lane_records.git(repo, "rev-parse", f"refs/heads/{branch}") != record["initial_head"]:
                raise ValueError(Check.DATA.explain("作成途中のbranchが開始HEADから変わっている。成果を確認して回復する"))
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
    absent = lane_prepare_outputs.absent_roots(worktree, outputs)
    _lane_records.procedure(record, "prepare")
    if outputs:
        record["prepare_outputs"] = {
            "roots": outputs,
            "entries": lane_prepare_outputs.capture(worktree, absent) if record["commands"].get("prepare") else {},
        }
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


def _has_pending(selection: dict[str, typing.Any]) -> bool:
    return bool(set(selection["lane_wis"]) - set(selection["processed_wis"]))


def _holds_slot(record: dict[str, typing.Any], common: str) -> bool:
    """回収していない割当は、作業ツリーと番号を持ち続ける。作成の空き番号の判定とレーン数の表示が同じ条件を使う。

    pyfltr: allow-comment
    """
    return record.get("common_dir") == common and not _lane_records.recovered(record)


def slot_records(repository: config_settings.ConfiguredRepository) -> list[tuple[pathlib.Path, dict[str, typing.Any]]]:
    """対象（リポジトリと系統）のレーンの番号を使っている割当の登録。読めない登録は数えない。  pyfltr: allow-comment"""
    common = str(repository.common_dir)
    return [
        (pathlib.Path(entry["record_path"]), record)
        for entry in _lane_records.list_resources()["records"]
        if _holds_slot(record := entry["record"], common)
        and (
            repository.branch is None
            or _lane_records.registered_branch(repository.worktree, str(record.get("base_branch") or "")) == repository.branch
        )
    ]


def _occupied(common: str, path: pathlib.Path) -> dict[str, str]:
    names: dict[str, str] = {}
    for entry in _lane_records.list_resources()["records"]:
        record = entry["record"]
        if not _holds_slot(record, common) or entry["record_path"] == str(path):
            continue
        for value in (record.get("worktree"), record.get("hook_name")):
            if isinstance(value, str):
                names[value] = str(record.get("lane"))
    return names


def _held_by_other_allocation(common: str, worktree: pathlib.Path, lane: str) -> bool:
    for entry in _lane_records.list_resources()["records"]:
        record = entry["record"]
        if (
            record.get("common_dir") == common
            and record.get("worktree") == str(worktree)
            and record.get("lane") != lane
            and not _lane_records.recovered(record)
        ):
            return True
    return False


def _require_unshared_wis(common: str, base_branch: str, path: pathlib.Path, wis: list[str]) -> None:
    """同じ統合先の他の割当が未処置のまま持つWIを、別の割当へ重ねて割り当てない。  pyfltr: allow-comment"""
    shared: dict[str, list[str]] = {}
    for entry in _lane_records.list_resources()["records"]:
        record = entry["record"]
        if entry["record_path"] == str(path) or record.get("common_dir") != common or record.get("base_branch") != base_branch:
            continue
        if overlap := (set(record.get("wis", [])) - set(record.get("processed_wis", []))) & set(wis):
            shared[str(record.get("lane"))] = sorted(overlap)
    if shared:
        held = "; ".join(f"{lane}: {', '.join(names)}" for lane, names in sorted(shared.items()))
        raise ValueError(
            Check.OWNER.explain(
                f"WIが他の割当に割り当て済み（{held}）。成果を引き継ぐなら元の割当識別子でatk lane createを実行し、"
                "元の割当を使わないなら`atk lane delete --lane <割当識別子>`で回収してから再実行する"
            )
        )


def _require_current_merge_work(repo: pathlib.Path, base_branch: str, wis: set[str]) -> None:
    if not wis:
        return
    notes = locations.private_notes_root()
    if not notes.is_dir():
        return
    found, _ = entries.read_named_entries(notes, [(wi, wi) for wi in sorted(wis)], target_repo=None)
    if not found:
        return
    target = git_remote.resolve_repo_identifier(str(repo))
    obsolete = [
        path.name
        for path, repo_id, text, state, kind in found
        if repo_id == target and deferred_merge.obsolete(repo, text, state, kind, base_branch=base_branch, local=True)
    ]
    if obsolete:
        raise ValueError(
            Check.MISTAKE.explain(f"統合済みで観測だけが残るWI（{', '.join(obsolete)}）。観測は元の担当で続け、選定を更新する")
        )


def _free_slot(repo: pathlib.Path, scope: str | None, occupied: dict[str, str], limit: int) -> tuple[str, pathlib.Path]:
    registered = _lane_records.worktrees(repo)
    held = []
    for number in range(1, limit + 1):
        slot = f"lane-{number:02d}"
        worktree = _lane_records.fixed_worktree(repo, slot, scope)
        owner = occupied.get(str(worktree)) or occupied.get(_lane_records.resource_name(slot, scope))
        if owner is None and str(worktree) not in registered and not worktree.exists():
            return slot, worktree
        held.append(f"{slot}: {owner or '登録の無い作業ツリー'}")
    raise ValueError(
        Check.OWNER.explain(
            f"上限{limit}の内側に空き番号が無い（{'; '.join(held)}）。上限外の番号では作らない。"
            "`atk lane delete --list --summary`で各割当の保持理由を確かめ、"
            "使い終えた割当を`atk lane delete --lane <割当識別子>`で回収してから再実行する。"
            "統合を最終化した割当は公開前でも回収できる。"
            "延期adoptだけが残る最終化済みの割当は、先に延期のWIへ観測担当を記録する"
            "（選定原本が無ければ`atk lane delete --lane <割当識別子> --handoff-observation <WI>`で記録と回収を1回で行い、"
            "あれば`pick-wi-check --handoff-observation <WI> --output <選定原本>`の後に回収する）"
        )
    )


def _resume_suspended(
    repo: pathlib.Path, scope: str | None, record: dict[str, typing.Any], path: pathlib.Path, limit: int
) -> None:
    with _lane_records.placement_locked(record["common_dir"], scope):
        branch_head = _lane_records.git(repo, "rev-parse", f"refs/heads/{record['branch']}")
        if branch_head != record["recovery"]["head"]:
            raise ValueError(Check.DATA.explain("中断した専用branchのHEADが変わっている。保存した成果を確認する"))
        slot, worktree = _free_slot(repo, scope, _occupied(record["common_dir"], path), limit)
        _lane_records.exclude_placement(_lane_records.main_worktree(repo))
        worktree.parent.mkdir(parents=True, exist_ok=True)
        record.update(
            display_lane=slot, worktree=str(worktree), hook_name=_lane_records.resource_name(slot, scope), ready=False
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
    except (OSError, ValueError) as exc:
        raise ValueError(
            Check.MISTAKE.explain(
                f"統合先worktreeのbranchを確定できない: {worktree}。branchをcheckoutした登録済みの作業ツリーを指定する"
            )
        ) from exc
    return worktree, branch


def create(args: argparse.Namespace, callers: frozenset[str]) -> dict[str, typing.Any]:
    """準備の前に割当を登録し、準備済み資源を返す。失敗時も登録を保持する。  pyfltr: allow-comment"""
    if target := _integration_input(args):
        worktree, branch = target
        limit_branch = _lane_records.registered_branch(worktree, branch)
        resolved = argparse.Namespace(**(vars(args) | {"repo": worktree, "base_branch": branch, "limit_branch": limit_branch}))
        result = _create(resolved, callers, bounded=True)
        return {**result, "integration_worktree": str(worktree)}
    return _create(args, callers)


def _command_with_procedure(args: argparse.Namespace, procedure: pathlib.Path) -> str:
    argv = ["atk", "lane", "create"]
    for name in (
        "repo",
        "integration_worktree",
        "base_branch",
        "lane",
        "selection_file",
        "wi",
        "branch",
        "worktree",
        "session_id",
    ):
        value = getattr(args, name, None)
        for item in value if isinstance(value, list) else [value]:
            if item is not None:
                argv += [f"--{name.replace('_', '-')}", str(item)]
    if args.timeout != _lane_records.DEFAULT_TIMEOUT:
        argv += ["--timeout", f"{args.timeout:g}"]
    return shlex.join([*argv, "--commands-file", str(procedure)])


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


def _validate_selection(args: argparse.Namespace) -> None:
    path = args.selection_file
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise ValueError(f"選定原本を読み込めない: {path}: {error}") from error
    selection_validation.drop_deprecated_fields(document)
    errors, model_errors = selection_validation.saved_structure_errors(document, require_bound=False)
    if not (errors or model_errors) and isinstance(document, dict):
        items = typing.cast(list[dict[str, object]], selection.decisions(document) or [])
        rows = selection.lane_costs(document) or []
        errors.extend(error.reason for error in selection_resume.resume_plan_errors(items, check_plan_body=False))
        errors.extend(error.reason for error in selection_validation.lane_stage_errors(document, items, rows))
        if selection.INITIAL_ALLOCATION_KEY in document:
            errors.extend(error.reason for error in selection_validation.allocation_errors(document))
    if errors or model_errors:
        details = "\n".join([*model_errors, *errors])
        raise ValueError(
            Check.MISTAKE.explain(f"選定結果の内容が不正: {path}\n{details}\n原本を直して、pick-wi-checkで検査する")
        )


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
    for path in (args.repo, args.selection_file, args.worktree, args.commands_file):
        if path is not None and not path.is_absolute():
            raise ValueError(Check.MISTAKE.explain("repo・選定・作成先・手順は絶対パスで指定する"))
    repo = args.repo.resolve()
    _require_toplevel(repo)
    common = _lane_records.common(repo)
    if args.selection_file is not None:
        _validate_selection(args)
    elif not args.wi or not all(DATED_NAME.fullmatch(name) for name in args.wi):
        raise ValueError(Check.MISTAKE.explain("--wiには割り当てるWIのファイル名（YYYYMMDD-HHMMSS-NNN.md）を指定する"))
    commands = _lane_records.commands(args.commands_file)
    project_hook = worktree_hooks.configured(repo)
    if project_hook and commands.get("create"):
        raise ValueError(Check.MISTAKE.explain("WorktreeCreate hookとcreate手順は同時に指定できない"))
    scope = _lane_records.branch_scope(repo, args.base_branch)
    limit = _lane_records.lane_limit(repo, getattr(args, "limit_branch", None) or args.base_branch)
    fixed = None if args.worktree or automatic else _lane_records.fixed_worktree(repo, args.lane, scope)
    if fixed is not None and _held_by_other_allocation(common, fixed, args.lane):
        # 番号を引き継いだ新しい割当が使用中なら、元の割当を保ったまま空き番号で準備し直す。  # pyfltr: allow-comment
        fixed, automatic = None, True
    path = _lane_records.record_path(common, args.base_branch, args.lane)
    with _lane_records.lane_locked(path) as lock:
        if path.exists():
            existing = json.loads(path.read_text(encoding="utf-8"))
            if not _same_target(existing, repo, common, args.base_branch, bounded):
                raise ValueError(Check.DATA.explain("既存レーンのrepoまたは統合先が入力と異なる。登録の入力で再実行する"))
            previous_wis = list(existing.get("wis", []))
            allocated_before = set(previous_wis)
            if existing.get("selection_file") and drain.refusing() is not None:
                allocated_before |= set(_lane_records.allocation(existing)["lane_wis"])
            bypass_warnings: list[str] = []
            if _is_wi_shrink(existing, args):
                wis_only = _validate_wi_shrink(existing, args, callers, force=force, reason=reason, warnings=bypass_warnings)
            elif force:
                raise ValueError(
                    Check.MISTAKE.explain("--forceは、同一ホストの他の会話が所有するWIを割当から外す--wiの縮小でのみ指定できる")
                )
            else:
                _lane_records.require_writable(existing, callers)
                wis_only = _adds_wis_only(existing, args)
            selection_file = None if args.selection_file is None else str(args.selection_file.resolve())
            new_run = selection_file != existing.get("selection_file")
            existing["selection_file"] = selection_file
            if args.wi:
                existing["wis"] = sorted(set(args.wi))
            # 再開した割当のWIは再び担当するため、前の回の返却を回収の根拠に残さない。  # pyfltr: allow-comment
            existing.pop(_lane_records.RETURNED_KEY, None)
            current = _lane_records.allocation(existing)
            drain.require_assignable(set(current["lane_wis"]) - allocated_before)
            saved = existing
            with _lane_records.placement_locked(common, scope):
                _require_current_merge_work(repo, args.base_branch, set(current["lane_wis"]) - set(previous_wis))
                _require_unshared_wis(common, args.base_branch, path, current["lane_wis"])
                if args.wi:
                    # 他の作成が同じWIを重ねないよう、割当のWIだけを排他の中で先に保存する。  # pyfltr: allow-comment
                    saved = json.loads(path.read_text(encoding="utf-8"))
                    saved["wis"] = existing["wis"]
                    saved.pop(_lane_records.RETURNED_KEY, None)
                    _lane_records.save(path, saved)
            try:
                claims = _claim(args, callers, current, requested=set(current["lane_wis"]) - set(previous_wis))
            except BaseException as error:
                if args.wi and (note := _restore_wis(common, scope, path, previous_wis, existing["wis"])):
                    raise ValueError(f"{str(error).rstrip('。')}。{note}") from error
                raise
            if _drop_taken(existing, claims):
                saved["wis"] = existing["wis"]
                _lane_records.save(path, saved)
                current = _lane_records.allocation(existing)
            removed = set(previous_wis) - set(current["lane_wis"])
            if wis_only:
                result = dict(_lane_records.record_summary(saved), record_path=str(path), reused=True, **claims.result())
                result["returned_wis"] = _lane_claims.release(removed, callers)
                if bypass_warnings:
                    result["bypass_warnings"] = bypass_warnings
                    if reason:
                        result["bypass_reason"] = reason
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
                    limit=limit,
                    bounded=bounded,
                    new_run=new_run,
                    commands=commands,
                )
            except BaseException as error:
                _lane_claims.release(claims.started, callers)
                if not args.wi:
                    raise
                notes = [_restore_wis(common, scope, path, previous_wis, existing["wis"])]
                if not set(previous_wis) <= set(args.wi) and args.selection_file is None:
                    notes.append(
                        f"既存の割当（{len(previous_wis)}件）を全て--wiへ含めて足すと、branchを動かさずに割当だけを増やせる"
                    )
                if isinstance(error, ValueError):
                    raise ValueError("。".join([str(error).rstrip("。"), *filter(None, notes)])) from error
                raise
            returned = _lane_claims.release(removed, callers)
            return {**result, **claims.result(), "returned_wis": returned}
        if force:
            raise ValueError(Check.MISTAKE.explain("--forceは既存レーンの--wi縮小でのみ指定できる"))
        drain.require_new_lane()
        initial_head = _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{args.base_branch}")
        procedure = "scripts/lane-commands.json"
        if args.commands_file is None and _lane_records.git(repo, "ls-tree", "--name-only", initial_head, "--", procedure):
            raise ValueError(
                Check.MISTAKE.explain(
                    f"統合先の基点に{procedure}がある。対象の開発手順を確認し、次のコマンドで再実行する: "
                    + _command_with_procedure(args, repo / procedure)
                )
            )
        branch = args.branch or _lane_records.resource_name(args.lane, config_repositories.branch_slug(args.base_branch))
        _lane_records.git(repo, "check-ref-format", "--branch", branch)
        if branch in _lane_records.branches(repo):
            raise ValueError(
                Check.DATA.explain(f"専用branchが既にある: {branch}。登録のあるレーンを再利用するか別名を指定する")
            )
        # 同時の作成要求が同じ番号を選ばないよう、登録の保存までを排他する。  # pyfltr: allow-comment
        with _lane_records.placement_locked(common, scope):
            display = args.lane
            occupied = _occupied(common, path)
            if not automatic and not 1 <= int(display[5:]) <= limit:
                if args.worktree is not None:
                    raise ValueError(
                        Check.MISTAKE.explain(f"指定番号{display}はレーン数の上限{limit}の範囲外。上限内の番号を指定する")
                    )
                fixed, automatic = None, True
            if automatic:
                display, worktree = _free_slot(repo, scope, occupied, limit)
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
                    display, worktree = _free_slot(repo, scope, occupied, limit)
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
                "selection_file": None if args.selection_file is None else str(args.selection_file.resolve()),
                "wis": sorted(set(args.wi or [])),
                "commands": commands,
                "procedure_timeout": args.timeout,
                "initial_head": initial_head,
                "record_path": str(path),
                "ready": False,
                "teardown_done": False,
                "project_hook": project_hook,
                "hook_name": _lane_records.resource_name(display, scope),
            }
            allocated = _lane_records.allocation(record)["lane_wis"]
            _require_current_merge_work(repo, args.base_branch, set(allocated))
            _require_unshared_wis(common, args.base_branch, path, allocated)
            _lane_records.save(path, record)
        try:
            claims = _claim(args, callers, _lane_records.allocation(record), requested=set(allocated))
        except BaseException:
            # 着手できない割り当ての登録を残すと、番号と作成先を占有し続ける。  # pyfltr: allow-comment
            _lane_records.retire_record(path, lock)
            raise
        if _drop_taken(record, claims):
            _lane_records.save(path, record)
        try:
            prepare(record, path)
        except BaseException:
            _lane_claims.release(claims.started, callers)
            raise
        return dict(_lane_records.record_summary(record), record_path=str(path), reused=False, **claims.result())


def _claim(
    args: argparse.Namespace, callers: frozenset[str], current: dict[str, typing.Any], *, requested: set[str]
) -> _lane_claims.Claims:
    """割り当ての未処置のWIに着手する。選定原本は書き換えられないため、外すWIがあれば失敗させる。  pyfltr: allow-comment"""
    pending = set(current["lane_wis"]) - set(current["processed_wis"])
    return _lane_claims.claim(pending, callers, requested=requested & pending, partial=args.selection_file is None)


def _drop_taken(record: dict[str, typing.Any], claims: _lane_claims.Claims) -> bool:
    """別の会話か場所が所有するWIを割り当てから外し、外したかを返す（保存は呼び出し側が行う）。  pyfltr: allow-comment"""
    taken = {name for name, _reason in claims.taken}
    if taken:
        record["wis"] = [name for name in record["wis"] if name not in taken]
    return bool(taken)


def _reuse(
    args: argparse.Namespace,
    callers: frozenset[str],
    existing: dict[str, typing.Any],
    current: dict[str, typing.Any],
    path: pathlib.Path,
    *,
    repo: pathlib.Path,
    scope: str | None,
    limit: int,
    bounded: bool,
    new_run: bool,
    commands: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    if args.commands_file is not None:
        existing["commands"] = commands
    recovery = existing.get("recovery", {})
    if recovery.get("suspended") and recovery.get("phase") == "started":
        raise ValueError("中断でworktreeの解放が未完了。同じlane recoverを再実行する")
    registered = _lane_records.worktrees(repo).get(existing["worktree"])
    if bounded and registered is None and not recovery and existing.get("ready") and _has_pending(current):
        state = _lane_records.resource_state(existing)
        if _only_owned_branch(existing, state):
            head = _lane_records.git(repo, "rev-parse", f"refs/heads/{existing['branch']}")
            existing["recovery"] = {"phase": "done", "head": head}
    if _lane_records.recovered(existing):
        if not bounded:
            raise ValueError(Check.MISTAKE.explain("中断したレーンは--integration-worktreeで再開する"))
        _resume_suspended(repo, scope, existing, path, limit)
    if not existing.get("ready"):
        prepare(existing, path)
        return dict(_lane_records.record_summary(existing), record_path=str(path), reused=True)
    if not pathlib.Path(existing["worktree"]).is_dir():
        raise ValueError(
            f"再利用元のworktreeが無い: {existing['worktree']}。"
            f"`atk lane delete --lane {existing['lane']}`で登録を回収してから再実行する"
        )
    if registered == existing["branch"]:
        refresh_finalized_lane(existing, current, callers)
        if new_run and existing.get("integration", {}).get("phase") == "finalized" and not current["integrated"]:
            existing["previous_integration"] = _lane_records.integration_receipt(existing.pop("integration"))
            existing.pop("lane_started_at", None)
            existing["initial_head"] = _lane_records.git(pathlib.Path(existing["worktree"]), "rev-parse", "HEAD")
        _record_start_if_missing(existing)
        _lane_records.save(path, existing)
        return dict(_lane_records.record_summary(existing), record_path=str(path), reused=True)
    raise ValueError(f"レーンの作成が未完了: {path}。記録と残った資源を確認して回復する")


_UNFINISHED_INTEGRATION = frozenset({"prepared", "merging", "verified", "git-integrated"})


def _is_wi_shrink(existing: dict[str, typing.Any], args: argparse.Namespace) -> bool:
    """選定YAMLを使わない既存割当からWIを外す縮小の指定かを返す。  pyfltr: allow-comment"""
    if not args.wi or args.selection_file is not None or existing.get("selection_file") or args.commands_file is not None:
        return False
    return set(args.wi) < set(existing.get("wis", []))


def _validate_wi_shrink(
    existing: dict[str, typing.Any],
    args: argparse.Namespace,
    callers: frozenset[str],
    *,
    force: bool,
    reason: str | None,
    warnings: list[str],
) -> bool:
    """WI縮小の可否を検証し、branchを動かさずにwisだけを更新してよいかを返す。

    外すWIのすべてが他会話リース中の場合だけbranch非移動の縮小（True）とし、
    通常WIを含む縮小は既存の再利用経路（False）へ渡す。  pyfltr: allow-comment
    """
    if remaining_foreign := _lane_records.foreign_leases_for_wis(args.wi, callers, local_only=False):
        raise ValueError(
            Check.OWNER.explain(
                f"縮小後の割当に、別の会話が所有するWIが残る: {', '.join(remaining_foreign)}。そのWIを--wiから外して再実行する"
            )
        )
    removed = sorted(set(existing.get("wis", [])) - set(args.wi))
    if len(_lane_records.foreign_leases_for_wis(removed, callers, local_only=False)) != len(removed):
        if force:
            raise ValueError(
                Check.MISTAKE.explain("--forceは、同一ホストの他の会話が所有するWIを割当から外す--wiの縮小でのみ指定できる")
            )
        _lane_records.require_writable(existing, callers)
        return False
    phase = existing.get("integration", {}).get("phase")
    if phase in _UNFINISHED_INTEGRATION:
        raise ValueError(
            Check.OWNER.explain(f"統合の途中（{phase}）のレーンからはWIを外せない。統合の完了後に同じ指定で再実行する")
        )
    if local_foreign := _lane_records.foreign_leases_for_wis(removed, callers, local_only=True):
        if not force:
            raise ValueError(
                Check.OWNER.explain(
                    f"割当{existing['lane']}から外すWIは、同一ホストの別の会話が所有して処理中: {', '.join(local_foreign)}。"
                    "作業ツリーに稼働中の担当がないことを確認し、`--force`を付けて再実行する"
                )
            )
        worktree = pathlib.Path(existing["worktree"])
        if worktree.is_dir() and (activity := _lane_activity.worktree_activity(worktree, wait_release=False)):
            raise ValueError(
                Check.OWNER.explain(
                    f"作業ツリーが稼働中のため、同一ホストの他の会話が所有するWIを外せない: {activity}。"
                    "稼働の終了後に再実行する"
                )
            )
        warnings.append(f"同一ホストの別の会話が所有するWI（{', '.join(local_foreign)}）を--forceにより割当から外した")
    worktree = pathlib.Path(existing["worktree"])
    return bool(existing.get("ready") and not existing.get("recovery") and worktree.is_dir() and phase in (None, "finalized"))


def _adds_wis_only(existing: dict[str, typing.Any], args: argparse.Namespace) -> bool:
    """既存の割当をすべて含めてWIを足すだけの指定かを返す。

    統合準備中のレーンへ、branchを統合先へ進めずに割当だけを足すためにある（再開の経路は早送りを試みる）。
    `atk lane integrate`が入力を保存してから最終化するまでの間は、統合の集合が変わるため足さずに止める。
    pyfltr: allow-comment
    """
    if not args.wi or args.selection_file is not None or existing.get("selection_file") or args.commands_file is not None:
        return False
    return set(existing.get("wis", [])) < set(args.wi) and _keeps_branch(existing)


def _keeps_branch(existing: dict[str, typing.Any]) -> bool:
    """WIを足す時に、branchを統合先へ進めずに済むか。統合の途中なら断る。  pyfltr: allow-comment"""
    phase = existing.get("integration", {}).get("phase")
    if phase in _UNFINISHED_INTEGRATION:
        raise ValueError(
            Check.OWNER.explain(f"統合の途中（{phase}）のレーンへはWIを足せない。統合の完了後に同じ指定で再実行する")
        )
    worktree = pathlib.Path(existing["worktree"])
    if not existing.get("ready") or existing.get("recovery") or not worktree.is_dir():
        return False
    if phase is None:
        return True
    head = _lane_records.git(worktree, "rev-parse", "HEAD")
    base = _lane_records.git(pathlib.Path(existing["repo"]), "rev-parse", f"refs/heads/{existing['base_branch']}")
    return not _lane_records.is_ancestor(worktree, head, base)


def _restore_wis(common: str, scope: str | None, path: pathlib.Path, previous: list[str], attempted: list[str]) -> str | None:
    """失敗した作成が先に保存した割当のWIを戻し、戻せなければ理由を返す。  pyfltr: allow-comment"""
    with _lane_records.placement_locked(common, scope):
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            return f"割当のWIを実行前へ戻せない（登録を読めない: {error}）"
        if saved.get("wis") != attempted:
            return f"割当のWIは他の操作が書き換えたため戻していない（現在: {saved.get('wis')}）"
        saved["wis"] = previous
        _lane_records.save(path, saved)
    return None


def require_addable(record: dict[str, typing.Any], callers: frozenset[str]) -> None:
    """準備を終えたレーンへWIを足せなければ、`atk lane create`と同じ条件で断る。  pyfltr: allow-comment"""
    if _keeps_branch(record):
        return
    if _lane_records.worktrees(pathlib.Path(record["repo"])).get(record["worktree"]) != record["branch"]:
        raise ValueError(Check.DATA.explain(f"レーンの作業ツリーが登録と一致しない: {record['worktree']}"))
    _forward_base(record, _lane_records.allocation(dict(record)), callers)


def refresh_finalized_lane(record: dict[str, typing.Any], current: dict[str, typing.Any], callers: frozenset[str]) -> None:
    if (base := _forward_base(record, current, callers)) is not None:
        _lane_records.git(pathlib.Path(record["worktree"]), "-c", "submodule.recurse=false", "merge", "--ff-only", base)


def _forward_base(record: dict[str, typing.Any], current: dict[str, typing.Any], callers: frozenset[str]) -> str | None:
    """最終化したレーンを早送りする先の統合先のcommit。早送りが要らなければNoneを返す。  pyfltr: allow-comment"""
    integration = record.get("integration", {})
    if integration.get("phase") != "finalized" or current["integrated"]:
        return None
    worktree = pathlib.Path(record["worktree"])
    head = _lane_records.git(worktree, "rev-parse", "HEAD")
    base = _lane_records.git(pathlib.Path(record["repo"]), "rev-parse", f"refs/heads/{record['base_branch']}")
    if _lane_integration_input.has_worktree_changes(worktree):
        raise ValueError(
            Check.DATA.explain("再開するレーンに最終化後の成果か未コミット変更がある。現在の担当へ戻して成果を検収する")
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
