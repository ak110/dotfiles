from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import pathlib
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
from agent_toolkit._atk import lane_cleanup as _lane_cleanup
from agent_toolkit._atk import lane_integration_input as _lane_integration_input
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._common import state_paths, worktree_hooks
from agent_toolkit._git import command as git_command
from agent_toolkit._plan import selection


def _branch_scope(repo: pathlib.Path, base_branch: str) -> str | None:
    try:
        settings = config_settings.repository_branch_settings()
        location = config_repositories.locate(repo) if settings else None
        registered = location is not None and location.repo_id in settings
    except OSError, UnicodeError, ValueError:
        registered = False
    return config_repositories.branch_slug(base_branch) if registered else None


def release_fixed(worktree: pathlib.Path, session_id: str) -> None:
    root = state_paths.state_dir() / "lanes"
    for path in sorted(root.glob("*/lane-*.json")) if root.exists() else []:
        owner = path.parent.name
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except OSError, UnicodeError, ValueError:
            continue
        if (
            owner == session_id
            or not isinstance(record, dict)
            or record.get("worktree") != str(worktree)
            or _lane_records.recovered(record)
        ):
            continue
        result = _lane_cleanup.cleanup_session(owner, only=path)
        if path.exists():
            reasons = [held["reason"] for held in result["retained"] if held["record_path"] == str(path)]
            raise ValueError(
                f"固定作成先{worktree}を別sessionの登録が保持している: {'; '.join(reasons) or '回収が未完了'}。"
                f"成果を引き継ぐ場合は--reuse-record {path}を指定し、"
                f"回収する場合は理由を解消して`atk lane delete --session-id {owner}`を実行してから再実行する"
            )


def _initial_launch_time() -> str:
    return datetime.datetime.now().astimezone().isoformat()


def prepare(record: dict[str, typing.Any], path: pathlib.Path, *, prepare_launch: bool = False) -> None:
    repo = pathlib.Path(record["repo"])
    worktree = pathlib.Path(record["worktree"])
    branch = record["branch"]
    refs = _lane_records.branches(repo)
    recovery = record.get("recovery", {})
    resuming = recovery.get("phase") == "resuming"
    if resuming and _lane_records.git(repo, "rev-parse", f"refs/heads/{branch}") != recovery["head"]:
        raise ValueError("中断した専用branchのHEADが変わっている。保存した成果を確認する")
    existing_worktrees = _lane_records.worktrees(repo)
    if str(worktree) not in existing_worktrees:
        if worktree.exists():
            raise ValueError("作成先に未登録の実体がある。登録と残った資源を確認する")
        if record.get("project_hook"):
            directory = _lane_records.hook_diagnostics(record, "WorktreeCreate")
            created = worktree_hooks.create(
                repo,
                record["hook_name"],
                record["session_id"],
                record["procedure_timeout"],
                diagnostics_directory=directory,
            )
            if str(created) in existing_worktrees:
                raise ValueError("WorktreeCreate hookが既存の作業ツリーを返した。別所有の資源を保持した")
            record["worktree"] = str(created)
            _lane_records.save(path, record)
            worktree = created
        elif record["commands"].get("create"):
            _lane_records.procedure(record, "create")
        elif branch in refs:
            if not resuming and _lane_records.git(repo, "rev-parse", f"refs/heads/{branch}") != record["initial_head"]:
                raise ValueError("作成途中のbranchが開始HEADから変わっている。成果を確認して回復する")
            _lane_records.git(repo, "worktree", "add", str(worktree), branch)
        else:
            _lane_records.git(repo, "worktree", "add", "-b", branch, str(worktree), record["initial_head"])
    registered = _lane_records.worktrees(repo).get(str(worktree))
    if _lane_records.common(worktree) != record["common_dir"]:
        raise ValueError("作成先のGit共通ディレクトリが所有記録と異なる。途中資源を保持した")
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
        raise ValueError("作成先のGit登録が入力と一致しない。記録と作成先を確認する")
    outputs = record["commands"].get("prepare_outputs", [])
    absent = lane_prepare_outputs.absent_roots(worktree, outputs)
    _lane_records.procedure(record, "prepare")
    if outputs:
        record["prepare_outputs"] = {
            "roots": outputs,
            "entries": lane_prepare_outputs.capture(worktree, absent) if record["commands"].get("prepare") else {},
        }
    record["ready"] = True
    if prepare_launch and not resuming and "lane_started_at" not in record:
        record["lane_started_at"] = _initial_launch_time()
    if resuming:
        record["resumed_head"] = recovery["head"]
        record.pop("recovery")
    _lane_records.save(path, record)


def reuse_source(args: argparse.Namespace, session_id: str) -> tuple[pathlib.Path | None, str | None]:
    source = args.reuse_record
    if source is None:
        return None, None
    source = source.resolve()
    owner = source.parent.name
    if source != _lane_records.session_directory(owner) / f"{args.lane}.json":
        raise ValueError("reuse-recordは登録済みレーンのrecord_pathを指定する")
    if owner == session_id:
        return None, None
    return source, owner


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


def transfer(
    source: pathlib.Path, destination: pathlib.Path, args: argparse.Namespace, session_id: str, *, bounded: bool = False
) -> None:
    record = json.loads(source.read_text(encoding="utf-8"))
    if record["session_id"] not in {source.parent.name, session_id}:
        raise ValueError("再利用する登録の所有を確認できない。record_pathを確認する")
    repo = args.repo.resolve()
    worktree = pathlib.Path(record["worktree"])
    if not _same_target(record, repo, _lane_records.common(repo), args.base_branch, bounded):
        raise ValueError("再利用するrepoまたは統合先が異なる。元の入力で再実行する")
    state = _lane_records.resource_state(record)
    branch_only = bounded and _only_owned_branch(record, state)
    if not state.worktree_path and not branch_only:
        raise ValueError(
            f"再利用元のworktreeが無い。`atk lane delete --session-id {record['session_id']}`で登録を回収してから作成し直す"
        )
    if not branch_only:
        if not state.worktree_registered or _lane_records.worktrees(repo).get(str(worktree)) != record["branch"]:
            raise ValueError("再利用するworktreeの登録が異なる。資源を確認する")
        activity = _lane_activity.worktree_activity(worktree)
        if activity:
            raise ValueError(f"再利用元はまだ使用中: {activity}。担当と外部プロセスの終了を待つ")
    record.update(session_id=session_id, record_path=str(destination), selection_file=str(args.selection_file.resolve()))
    _lane_records.require_selection(record)
    if branch_only and not _has_pending(record["selection"]):
        raise ValueError("再利用する選定に未統合の割当がない。所有登録は移さない")
    _lane_records.save(source, record)
    # 本文を新所有者へ更新してからrenameする。中断しても同じreuse-recordで再開でき、二重登録を生じさせない。
    os.replace(source, destination)


def _occupied(common: str, path: pathlib.Path) -> set[str]:
    names: set[str] = set()
    for entry in _lane_records.list_resources()["records"]:
        record = entry["record"]
        if record.get("common_dir") != common or _lane_records.recovered(record) or entry["record_path"] == str(path):
            continue
        names.update(value for value in (record.get("worktree"), record.get("hook_name")) if isinstance(value, str))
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


def _free_slot(repo: pathlib.Path, scope: str | None, occupied: set[str], limit: int = 99) -> tuple[str, pathlib.Path]:
    registered = _lane_records.worktrees(repo)
    for number in range(1, min(limit, 99) + 1):
        slot = f"lane-{number:02d}"
        worktree = _lane_records.fixed_worktree(repo, slot, scope)
        if (
            str(worktree) not in occupied
            and _lane_records.resource_name(slot, scope) not in occupied
            and str(worktree) not in registered
            and not worktree.exists()
        ):
            return slot, worktree
    raise ValueError(f"上限{limit}の内側に空き番号が無い。`atk lane delete --list`で保持理由を確かめ、回収してから再実行する")


def _resume_suspended(repo: pathlib.Path, scope: str | None, record: dict[str, typing.Any], path: pathlib.Path) -> None:
    with _lane_records.placement_locked(record["common_dir"], scope):
        branch_head = _lane_records.git(repo, "rev-parse", f"refs/heads/{record['branch']}")
        if branch_head != record["recovery"]["head"]:
            raise ValueError("中断した専用branchのHEADが変わっている。保存した成果を確認する")
        limit = _lane_records.selection_lane_bound(pathlib.Path(record["selection_file"]))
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
            raise ValueError("--repoと--base-branchを一緒に指定するか、--integration-worktreeだけを指定する")
        return None
    if args.repo is not None or args.base_branch is not None:
        raise ValueError("--integration-worktreeは--repo・--base-branchと併用できない")
    if not requested.is_absolute():
        raise ValueError("--integration-worktreeに登録済みの作業ツリーの絶対パスを指定する")
    worktree = requested.resolve()
    try:
        ref = _lane_records.git(worktree, "symbolic-ref", "--quiet", "HEAD")
        branch = ref.removeprefix("refs/heads/")
        if ref == branch or _lane_records.worktrees(worktree).get(str(worktree)) != branch:
            raise ValueError("登録とチェックアウトが一致しない")
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"統合先worktreeのbranchを確定できない: {worktree}。branchをcheckoutした登録済みの作業ツリーを指定する"
        ) from exc
    return worktree, branch


def create(args: argparse.Namespace, session_id: str) -> dict[str, typing.Any]:
    """準備の前に所有を登録し、準備済み資源を返す。失敗時も登録を保持する。"""
    if target := _integration_input(args):
        from agent_toolkit._atk.wi import process_loop_log, process_loop_schedule  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

        worktree, branch = target
        resolved = argparse.Namespace(**(vars(args) | {"repo": worktree, "base_branch": branch}))
        result = _create(resolved, session_id, bounded=True)
        try:
            process_loop_schedule.record_integration_checkout(worktree, branch, args.selection_file)
        except (OSError, UnicodeError, ValueError) as error:
            process_loop_log.append("schedule_integration_checkout_failed", worktree=str(worktree), error=str(error))
        return {**result, "integration_worktree": str(worktree)}
    return _create(args, session_id)


def _validate_selection(args: argparse.Namespace, session_id: str, repo: pathlib.Path, common: str, *, bounded: bool) -> None:
    path = args.selection_file
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as error:
        raise ValueError(f"選定原本を読み込めない: {path}: {error}") from error
    selection_validation.drop_deprecated_fields(document)
    errors, model_errors = selection_validation.saved_structure_errors(document, require_bound=True)
    if isinstance(document, dict) and selection.LANE_ORDER_KEY in document and selection.active_lane_bound(document) is None:
        # 準備済みの資源の再利用では上限を再計算しない。  # pyfltr: allow-comment
        without_bound = {**document, selection.LANE_CANDIDATE_COUNT_KEY: 0}
        shape_errors, shape_models = selection_validation.saved_structure_errors(without_bound, require_bound=True)
        if not (shape_errors or shape_models):
            if _reuses_ready_lane(args, session_id, repo, common, bounded):
                errors = shape_errors
            else:
                _lane_records.selection_lane_bound(path)
    if not (errors or model_errors) and isinstance(document, dict):
        items = typing.cast(list[dict[str, object]], selection.decisions(document) or [])
        rows = selection.lane_costs(document) or []
        errors.extend(error.reason for error in selection_resume.resume_plan_errors(items, check_plan_body=False))
        errors.extend(error.reason for error in selection_validation.lane_stage_errors(document, items, rows))
        if selection.INITIAL_ALLOCATION_KEY in document:
            errors.extend(error.reason for error in selection_validation.allocation_errors(document))
    if errors or model_errors:
        details = "\n".join([*model_errors, *errors])
        raise ValueError(f"選定結果の内容が不正: {path}\n{details}\n原本を直して、pick-wi-checkで検査する")


def _reuses_ready_lane(args: argparse.Namespace, session_id: str, repo: pathlib.Path, common: str, bounded: bool) -> bool:
    target = _lane_records.session_directory(session_id) / f"{args.lane}.json"
    if args.reuse_record is not None or not target.is_file():
        return False
    record = json.loads(target.read_text(encoding="utf-8"))
    return (
        record.get("ready") is True
        and not record.get("recovery")
        and record.get("selection_file") == str(args.selection_file.resolve())
        and _same_target(record, repo, common, args.base_branch, bounded)
        and _lane_records.worktrees(repo).get(record["worktree"]) == record["branch"]
    )


def _create(args: argparse.Namespace, session_id: str, *, bounded: bool = False) -> dict[str, typing.Any]:
    prepare_launch = getattr(args, "prepare_launch", False)
    if not _lane_records.LANE.fullmatch(args.lane):
        raise ValueError("レーンはlane-NNか、新設の割当ではlane-<先頭WIのID>で指定する")
    automatic = not _lane_records.LANE_SLOT.fullmatch(args.lane)
    if automatic and args.worktree is not None:
        raise ValueError("lane-<先頭WIのID>の割当は固定作成先の空き番号を使うため、--worktreeと併用しない")
    for path in (args.repo, args.selection_file, args.worktree, args.commands_file, args.reuse_record):
        if path is not None and not path.is_absolute():
            raise ValueError("repo・選定・作成先・手順・再利用記録は絶対パスで指定する")
    repo = args.repo.resolve()
    common = _lane_records.common(repo)
    _validate_selection(args, session_id, repo, common, bounded=bounded)
    commands = _lane_records.commands(args.commands_file)
    project_hook = worktree_hooks.configured(repo)
    if project_hook and commands.get("create"):
        raise ValueError("WorktreeCreate hookとcreate手順は同時に指定できない")
    source, source_owner = reuse_source(args, session_id)
    scope = _branch_scope(repo, args.base_branch)
    fixed = None if args.worktree or automatic else _lane_records.fixed_worktree(repo, args.lane, scope)
    if fixed is not None and _held_by_other_allocation(common, fixed, args.lane):
        # 番号を引き継いだ新しい割当が使用中なら、元の割当を保ったまま空き番号で準備し直す。  # pyfltr: allow-comment
        fixed, automatic = None, True
    if (
        not bounded
        and fixed is not None
        and source is None
        and not (_lane_records.session_directory(session_id) / f"{args.lane}.json").exists()
    ):
        # 別sessionの所有ロックを取るため、自sessionのロックより前に前回資源を回収する。
        if project_hook:
            for entry in _lane_records.list_resources()["records"]:
                previous = entry["record"]
                if (
                    previous.get("common_dir") == common
                    and previous.get("lane") == args.lane
                    and previous.get("session_id") != session_id
                    and (scope is None or previous.get("base_branch") == args.base_branch)
                ):
                    release_fixed(pathlib.Path(previous["worktree"]), session_id)
        release_fixed(fixed, session_id)
    owners = {session_id}
    if source_owner is not None:
        owners.add(source_owner)
    with contextlib.ExitStack() as stack:
        # 統合中の同じレーンの登録を書き換えないよう、レーン単位の排他を所有session単位より先に取る。
        lane_records: set[pathlib.Path] = {_lane_records.session_directory(session_id) / f"{args.lane}.json"}
        if source is not None:
            lane_records.add(source)
        for lane_record in sorted(lane_records):
            stack.enter_context(_lane_records.lane_locked(lane_record))
        directories = {owner: stack.enter_context(_lane_records.locked(owner)) for owner in sorted(owners)}
        directory = directories[session_id]
        path = directory / f"{args.lane}.json"
        if not path.exists() and source is not None:
            transfer(source, path, args, session_id, bounded=bounded)
        if path.exists():
            existing = json.loads(path.read_text(encoding="utf-8"))
            if not _same_target(existing, repo, common, args.base_branch, bounded):
                raise ValueError("既存レーンのrepoまたは統合先が入力と異なる。登録の入力で再実行する")
            selection_file = str(args.selection_file.resolve())
            new_run = args.reuse_record is None and selection_file != existing.get("selection_file")
            existing["selection_file"] = selection_file
            _lane_records.require_selection(existing)
            if args.commands_file is not None:
                existing["commands"] = commands
            recovery = existing.get("recovery", {})
            if recovery.get("suspended") and recovery.get("phase") == "started":
                raise ValueError("中断でworktreeの解放が未完了。同じlane recover --suspendを再実行する")
            registered = _lane_records.worktrees(repo).get(existing["worktree"])
            if (
                bounded
                and registered is None
                and not recovery
                and existing.get("ready")
                and _has_pending(existing["selection"])
            ):
                state = _lane_records.resource_state(existing)
                if _only_owned_branch(existing, state):
                    head = _lane_records.git(repo, "rev-parse", f"refs/heads/{existing['branch']}")
                    existing["recovery"] = {"phase": "done", "head": head}
            if _lane_records.recovered(existing):
                if bounded:
                    _resume_suspended(repo, scope, existing, path)
                elif recovery.get("suspended"):
                    raise ValueError("中断した巡回レーンは--integration-worktreeで再開する")
            if not existing.get("ready"):
                prepare(existing, path, prepare_launch=prepare_launch and args.reuse_record is None)
                return dict(_lane_records.record_summary(existing), record_path=str(path), reused=True)
            if registered == existing["branch"]:
                refresh_finalized_lane(existing)
                if (
                    new_run
                    and existing.get("integration", {}).get("phase") == "finalized"
                    and not existing["selection"]["integrated"]
                ):
                    existing["previous_integration"] = _lane_records.integration_receipt(existing.pop("integration"))
                    if prepare_launch:
                        existing["lane_started_at"] = _initial_launch_time()
                    else:
                        existing.pop("lane_started_at", None)
                    existing["initial_head"] = _lane_records.git(pathlib.Path(existing["worktree"]), "rev-parse", "HEAD")
                _lane_records.save(path, existing)
                return dict(_lane_records.record_summary(existing), record_path=str(path), reused=True)
            raise ValueError(f"レーンの作成が未完了: {path}。記録と残った資源を確認して回復する")
        initial_head = _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{args.base_branch}")
        branch = args.branch or f"process-wi-{session_id}-{args.lane}"
        _lane_records.git(repo, "check-ref-format", "--branch", branch)
        if branch in _lane_records.branches(repo):
            raise ValueError(f"専用branchが既にある: {branch}。所有登録のあるレーンを再利用するか別名を指定する")
        # 同時の作成要求が同じ番号を選ばないよう、所有登録の保存までを排他する。  # pyfltr: allow-comment
        with _lane_records.placement_locked(common, scope):
            display = args.lane
            limit = _lane_records.selection_lane_bound(args.selection_file) if bounded else 99
            if bounded and _lane_records.LANE_SLOT.fullmatch(display) and not 1 <= int(display[5:]) <= limit:
                allocation = _lane_records.read_selection({"lane": args.lane, "selection_file": str(args.selection_file)})
                if not allocation or not _has_pending(allocation) or args.worktree is not None:
                    raise ValueError(f"指定番号{display}は選定上限{limit}の範囲外。上限内の番号を指定する")
                automatic = True
            occupied = _occupied(common, path)
            if automatic:
                display, worktree = _free_slot(repo, scope, occupied, limit) if bounded else _free_slot(repo, scope, occupied)
            elif fixed is None:
                worktree = args.worktree.resolve()
                if worktree.exists():
                    raise ValueError(f"作成先が既にある: {worktree}。未使用の作成先を指定する")
                if bounded and (_lane_records.resource_name(display, scope) in occupied or str(worktree) in occupied):
                    raise ValueError(f"指定番号{display}または作成先は使用中。`atk lane delete --list`で保持理由を確かめる")
            else:
                worktree = fixed
                if str(worktree) in occupied or (bounded and _lane_records.resource_name(display, scope) in occupied):
                    display, worktree = (
                        _free_slot(repo, scope, occupied, limit) if bounded else _free_slot(repo, scope, occupied)
                    )
                elif worktree.exists() or str(worktree) in _lane_records.worktrees(repo):
                    raise ValueError(
                        f"固定作成先に所有登録の無い資源がある: {worktree}。"
                        "内容とGit登録を確認し、成果を保存してから移動または削除して再実行する"
                    )
            if fixed is not None or automatic:
                _lane_records.exclude_placement(_lane_records.main_worktree(repo))
                worktree.parent.mkdir(parents=True, exist_ok=True)
            record: dict[str, typing.Any] = {
                "session_id": session_id,
                "lane": args.lane,
                "display_lane": display,
                "repo": str(repo),
                "common_dir": common,
                "base_branch": args.base_branch,
                "branch": branch,
                "worktree": str(worktree),
                "managed_temp": None,
                "selection_file": str(args.selection_file.resolve()),
                "commands": commands,
                "procedure_timeout": args.timeout,
                "initial_head": initial_head,
                "record_path": str(path),
                "ready": False,
                "teardown_done": False,
                "project_hook": project_hook,
                "hook_name": _lane_records.resource_name(display, scope),
            }
            _lane_records.require_selection(record)
            _lane_records.save(path, record)
        prepare(record, path, prepare_launch=prepare_launch)
        return dict(_lane_records.record_summary(record), record_path=str(path), reused=False)


def refresh_finalized_lane(record: dict[str, typing.Any]) -> None:
    integration = record.get("integration", {})
    if integration.get("phase") != "finalized" or record["selection"]["integrated"]:
        return
    worktree = pathlib.Path(record["worktree"])
    current = _lane_records.git(worktree, "rev-parse", "HEAD")
    base = _lane_records.git(pathlib.Path(record["repo"]), "rev-parse", f"refs/heads/{record['base_branch']}")
    if _lane_integration_input.has_worktree_changes(worktree):
        raise ValueError("再開するレーンに最終化後の成果か未コミット変更がある。現在の担当へ戻して成果を検収する")
    if current == base:
        return
    writers = _lane_activity.unowned_writers((worktree,), _lane_activity.caller_chain() | {record["session_id"]})
    if writers:
        raise ValueError(
            f"再開するレーンを別の担当が使用中: {[writer.session_id for writer in writers]}。終了を待って再実行する"
        )
    result = git_command.run(["merge-base", "--is-ancestor", current, base], worktree, check=False)
    if result.returncode:
        if result.returncode == 1 and current == record.get("resumed_head") and _has_pending(record["selection"]):
            return
        raise ValueError(
            "統合先と再開レーンをfast-forwardで対応付けられない。保存済み成果と履歴を検収し、元レーンの資源を再準備する"
        )
    _lane_records.git(worktree, "-c", "submodule.recurse=false", "merge", "--ff-only", base)
