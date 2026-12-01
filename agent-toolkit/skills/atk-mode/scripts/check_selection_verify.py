from __future__ import annotations

import json
import pathlib
import typing

import selection_contract
from agent_toolkit._agents_server import admission as _admission
from agent_toolkit._atk.wi import frontmatter as _wi_frontmatter
from agent_toolkit._git import remote as _git_remote
from agent_toolkit._plan import locations as _plan_file
from agent_toolkit._plan import selection as _selection
from agent_toolkit._plan import selection_estimate as _estimate
from check_selection_common import (
    _FIX_PRIVATE_NOTES,
    _IMPLEMENTATION_SECONDS_KEY,
    _INTEGRATION_SECONDS_KEY,
    _LANE_NONE,
    _LEGACY_SECONDS_KEYS,
    InputError,
    Violation,
    _is_integrated,
    _string_list,
)
from check_selection_decisions import (
    check_decision,
)
from check_selection_lanes import (
    _NEXT_OVERLAP_MISSING,
    _check_estimate_records,
    _check_lane_models,
    _check_lane_overlaps,
    _check_lane_stages,
    _check_resume_plan_lanes,
    _completion_estimate,
    missing_overlap_reason,
)
from check_selection_loading import (
    _check_allocation_sources,
    load_selection,
)
from check_selection_norms import (
    _check_public_write_rationales,
    check_norm_spec,
    load_norm_conditions,
    load_target_seconds,
)
from check_selection_paths import reflected_paths

_NEXT_MISSING_BODY = "`atk wi list`の出力で対象のWIファイル名を確かめ、選定の`WI`をprivate-notesにあるファイル名へ直す"


def _guide_rerecord(errors: list[Violation], pairs: dict[tuple[str, str, str], list[str]], action: str) -> list[Violation]:
    reasons = {missing_overlap_reason(*key): values for key, values in pairs.items()}
    guided: list[Violation] = []
    for error in errors:
        if error.next_action == _NEXT_OVERLAP_MISSING:
            listed = reasons.get(error.reason)
            reason = f"{error.reason}（未判定の組: {'、'.join(listed)}）" if listed else error.reason
            error = Violation(reason, next_action=action)
        guided.append(error)
    return guided


def check(
    selection_file: pathlib.Path,
    work_dir: pathlib.Path,
    private_notes: pathlib.Path,
    body_wis: set[str] | None = None,
    *,
    selection: dict[str, object] | None = None,
    validate_execution: bool = True,
    state_update: bool = False,
    merged_wis: frozenset[str] = frozenset(),
) -> list[Violation]:
    if selection is None:
        selection = load_selection(selection_file)
    items = typing.cast(list[dict[str, object]], _selection.decisions(selection))
    costs = typing.cast(list[dict[str, object]], _selection.lane_costs(selection))
    unknown = (body_wis or set()) - {str(item[_selection.WI_KEY]) for item in items}
    if unknown:
        raise InputError(
            f"`--body-wi`に選定結果に無いWIがある: {', '.join(sorted(unknown))}",
            next_action="`--body-wi`へ全体YAMLに含まれる追加WIのファイル名を指定して再実行する",
        )
    if items and not private_notes.is_dir():
        raise InputError(f"private-notesが実在しない: {private_notes}", next_action=_FIX_PRIVATE_NOTES)
    integrated_lanes = _selection.integrated_lanes(selection)

    pending = [item for item in items if not _is_integrated(item, integrated_lanes)]
    conditions = load_norm_conditions(work_dir) if any(_needs_body_check(item, body_wis) for item in pending) else []
    errors: list[Violation] = []
    work_repo: str | None = None
    for decision in items:
        awi = typing.cast(str, decision[_selection.WI_KEY])
        needs_body_check = _needs_body_check(decision, body_wis)
        checks_new_assignment = (
            awi in merged_wis and decision[_selection.LANE_KEY] != _LANE_NONE and not _is_integrated(decision, integrated_lanes)
        )
        if not (needs_body_check or checks_new_assignment):
            continue
        write_files = _string_list(decision, _selection.WRITE_FILES_KEY)
        public_write_files = _string_list(decision, _selection.PUBLIC_WRITE_FILES_KEY)
        excluded_paths = _string_list(decision, _selection.EXCLUDED_PATHS_KEY)
        try:
            source = _plan_file.find_wi_source(awi, private_notes)
        except OSError as error:
            raise InputError(
                f"private-notesを走査できない: {private_notes}: {error}", next_action=_FIX_PRIVATE_NOTES
            ) from error
        if source is None:
            errors.append(
                Violation(
                    f"{awi}: 本文を特定できない: private-notes（{private_notes}）の状態ディレクトリに無い",
                    next_action=_NEXT_MISSING_BODY,
                )
            )
            continue
        try:
            body = source.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise InputError(f"WI本文を読み込めない: {source}: {error}", next_action=_FIX_PRIVATE_NOTES) from error
        parsed = _wi_frontmatter.parse_frontmatter(body)
        state = parsed[0].get("state", source.parent.name) if parsed else source.parent.name
        if checks_new_assignment and state == "inbox":
            errors.append(
                Violation(
                    f"{awi}: 追加割当の処理開始が未完了（inbox）",
                    next_action=f"`atk wi start-processing {awi}`で処理を開始して同じ追加選定を再実行する",
                )
            )
            continue
        if not needs_body_check:
            continue
        saved_repo = parsed[0].get("target_repo") if parsed else None
        if isinstance(saved_repo, str):
            if work_repo is None:
                origin = _git_remote.origin_url(work_dir, timeout=60)
                work_repo = _git_remote.resolve_repo_identifier(origin) if origin else None
                if work_repo is None:
                    raise InputError(
                        f"`--work-dir`のoriginの識別子を解決できない: {work_dir}: origin={origin!r}",
                        next_action="対象worktreeと`git remote get-url origin`を確かめ、同じ検査を再実行する",
                    )
            if _git_remote.resolve_repo_identifier(saved_repo) != work_repo:
                errors.append(
                    Violation(
                        f"{awi}: target_repoとworktreeのoriginが一致しない: 保存値={saved_repo}、"
                        f"worktree={work_dir}、originの識別子={work_repo}",
                        next_action=(
                            "ユーザーの明示指定か移転・別名対応の記録で所属を確かめ、移転が確定したWIは"
                            "start-processing前に`atk wi edit <WIファイル名> --target-repo=<保存済みtarget_repo> "
                            "--body-file <原稿>`でtarget_repoと"
                            "本文中の操作先を揃え、worktree指定の一覧と同じ選定検査を再実行する。"
                            "同じOIDだけでは移転と判定しない"
                        ),
                    )
                )
        if _is_integrated(decision, integrated_lanes):
            continue
        declared_paths = frozenset([*write_files, *public_write_files, *excluded_paths])
        reflected = reflected_paths(body, work_dir, declared_paths=declared_paths)
        errors.extend(
            check_decision(
                awi,
                reflected,
                write_files,
                public_write_files,
                excluded_paths,
                work_dir,
                typing.cast(list[dict[str, str]], decision.get(_selection.DERIVED_NEW_PATHS_KEY, [])),
                allow_committed_deletions=state_update,
            )
        )
        errors.extend(check_norm_spec(awi, decision, conditions))
    errors.extend(_check_lane_models(items))
    errors.extend(_check_resume_plan_lanes(items))
    errors.extend(_check_lane_stages(items, costs))
    errors.extend(
        _check_lane_overlaps(
            items,
            costs,
            typing.cast(list[dict[str, object]], selection.get(_selection.LANE_OVERLAPS_KEY, [])),
            integrated_lanes,
        )
    )
    errors.extend(_check_public_write_rationales(pending, work_dir))
    if _selection.LANE_ORDER_KEY not in selection:
        errors.extend(
            _check_estimate_records(selection, costs, load_target_seconds(work_dir), validate_execution=validate_execution)
        )
    if _selection.INITIAL_ALLOCATION_KEY in selection:
        errors.extend(selection_contract.allocation_errors(selection))
        errors.extend(_check_allocation_sources(selection, private_notes))
    return errors


def _needs_body_check(decision: dict[str, object], body_wis: set[str] | None) -> bool:
    return decision[_selection.LANE_KEY] != _LANE_NONE and (body_wis is None or decision[_selection.WI_KEY] in body_wis)


def summary_lines(
    selection: dict[str, object],
    body_wis: set[str] | None = None,
    target_seconds: float | None = None,
    *,
    history: bool = False,
) -> list[str]:
    items = typing.cast(list[dict[str, object]], _selection.decisions(selection) or [])
    costs = {
        row[_selection.LANE_KEY]: row
        for row in typing.cast(list[dict[str, object]], _selection.lane_costs(selection) or [])
        if isinstance(row.get(_selection.LANE_KEY), str)
    }
    lanes: dict[str, list[str]] = {}
    unassigned: list[str] = []
    for item in items:
        awi, lane = str(item[_selection.WI_KEY]), str(item[_selection.LANE_KEY])
        if lane == _LANE_NONE:
            unassigned.append(awi)
        else:
            lanes.setdefault(lane, []).append(awi)
    lines = [f"WI総数: {len(items)}", f"通常レーン数: {len(lanes)}"]
    if not history:
        integrated = _selection.integrated_lanes(selection)
        ready: list[str] = []
        waiting: dict[str, list[str]] = {}
        for lane in lanes:
            if lane in integrated:
                continue
            dependencies = typing.cast(list[str], costs.get(lane, {}).get(_selection.START_DEPENDENCIES_KEY, []))
            pending = [dependency for dependency in dependencies if dependency not in integrated]
            if pending:
                waiting[lane] = pending
            else:
                ready.append(lane)
        lines.append(f"着手条件を満たすレーン: {json.dumps(ready, ensure_ascii=False)}")
        lines.append(f"着手に必要な成果を待つレーン: {json.dumps(waiting, ensure_ascii=False)}")
    plan = selection.get(_selection.PROCESS_ESTIMATE_KEY)
    correction = selection.get(_selection.ESTIMATE_CORRECTION_KEY)
    if plan is not None:
        result = _estimate.forecast(plan, machine_limit=_admission.configured_limit().value)
        total = "未確認" if result.total_seconds is None else f"{result.total_seconds:g}"
        normal = "未確認" if result.normal_seconds is None else f"{result.normal_seconds:g}"
        lines.extend(
            (
                f"全工程の壁時計見込み秒数: {total}",
                f"通常対象の完了見込み秒数: {normal}",
                f"承認済み巨大WI: {json.dumps(list(result.excluded_wis), ensure_ascii=False)}",
                f"モデル仕事・共有検証等の処理秒数: {json.dumps(result.resource_work_seconds, ensure_ascii=False)}",
                f"資源待ち秒数（全体へ再加算しない）: {json.dumps(result.resource_wait_seconds, ensure_ascii=False)}",
            )
        )
        if result.issues:
            lines.append(f"実行可能性の未確認: {json.dumps(list(result.issues), ensure_ascii=False)}")
        if target_seconds is not None:
            difference = "未確認" if result.normal_seconds is None else f"{result.normal_seconds - target_seconds:g}"
            lines.append(f"目標所要秒数: {target_seconds:g}（通常対象との差 {difference}）")
    elif isinstance(correction, dict) and _selection.SHARED_WAIT_SECONDS_KEY in correction:
        wait = typing.cast(float, correction[_selection.SHARED_WAIT_SECONDS_KEY])
        estimate = _completion_estimate(list(costs.values()), wait)
        lines.append(f"履歴の局所見込み秒数: {estimate}（共有待ち秒数 {wait}を1回含む、全工程は未確認）")
    if _selection.SINGLE_STAGE_ESTIMATE_KEY in selection:
        lines.append(f"{_selection.SINGLE_STAGE_ESTIMATE_KEY}: {selection[_selection.SINGLE_STAGE_ESTIMATE_KEY]}")
    if _selection.STAGED_ESTIMATE_KEY in selection:
        lines.append(f"{_selection.STAGED_ESTIMATE_KEY}: {selection[_selection.STAGED_ESTIMATE_KEY]}")
    for lane, names in lanes.items():
        row = costs.get(lane, {})
        seconds = [
            row.get(key, row.get(next(name for name, current in _LEGACY_SECONDS_KEYS.items() if current == key)))
            for key in (_IMPLEMENTATION_SECONDS_KEY, _INTEGRATION_SECONDS_KEY)
        ]
        prior = json.dumps(row.get(_selection.PRIOR_LANES_KEY, []), ensure_ascii=False)
        timing = f"実装秒数 {seconds[0]}、統合秒数 {seconds[1]}、" if _selection.LANE_ORDER_KEY not in selection else ""
        lines.append(
            f"{lane}: WI {len(names)}件、段階 {row.get(_selection.STAGE_KEY, 1)}、先行レーン {prior}、"
            f"{timing}WI {json.dumps(names, ensure_ascii=False)}"
        )
    if unplaced := selection.get("未割当"):
        lines.append(f"先行の割当・完了待ち: {json.dumps(unplaced, ensure_ascii=False)}")
    if publication_waiting := selection.get("公開待ち"):
        lines.append(f"先行の公開待ち: {json.dumps(publication_waiting, ensure_ascii=False)}")
    lines.append(f"レーン: なし: {json.dumps(unassigned, ensure_ascii=False)}")
    checked = [
        str(item[_selection.WI_KEY])
        for item in items
        if item[_selection.LANE_KEY] != _LANE_NONE and (body_wis is None or str(item[_selection.WI_KEY]) in body_wis)
    ]
    lines.append(f"本文検査対象: {json.dumps(checked, ensure_ascii=False)}")
    if history:
        lines.append("履歴表示: これから実行する配分の目標内成立は検収していない。")
    lines.append("形式・書込予定の妥当性と全体の関係を確認した。分類と配分の意味はWIの元本文と限定調査の結果で検収する。")
    if plan is not None:
        lines.append("資源・費用の根拠と巨大WIの承認は原記録から意味を検収する。数値の計算成功だけで保証しない。")
    return lines
