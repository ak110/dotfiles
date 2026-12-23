from __future__ import annotations

import math
import typing
from collections import Counter
from collections.abc import Sequence

from agent_toolkit._atk import config as _model_config
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.rejection import Check
from agent_toolkit._plan import selection as _selection
from agent_toolkit._plan import selection_estimate as _estimate
from agent_toolkit._plan.selection import lane_bound

EXCLUSION_CONFIRMATION_KEY = "除外確認"
EXCLUSION_RECORDS_KEY = "除外記録"

LANE_NONE = "なし"
STALENESS_KEY = "鮮度"
UPSTREAM_TARGETS_KEY = "上流投入先"
IMPLEMENTATION_SECONDS_KEY = "実装秒数"
INTEGRATION_SECONDS_KEY = "統合秒数"
_BLOCKERS_KEY = "続行できない理由"
URGENT_DELAY_KEY = "優先着手できない理由"
_DECISION_STRING_KEYS = ("再開位置", "プロジェクト固有の公開後の操作の順序", "上流投入", "上流要求")
_DECISION_KEYS = frozenset(
    {
        _selection.WI_KEY,
        _selection.LANE_KEY,
        STALENESS_KEY,
        _selection.MODEL_TYPES_KEY,
        _selection.INTEGRATION_STATE_KEY,
        _selection.OBSERVATION_OWNER_KEY,
        _selection.PRIORITY_PUBLICATION_KEY,
        _selection.TRANSFERRED_FROM_KEY,
        UPSTREAM_TARGETS_KEY,
        URGENT_DELAY_KEY,
        *_DECISION_STRING_KEYS,
    }
)
_DECISION_REQUIRED_KEYS = (_selection.WI_KEY, _selection.LANE_KEY, STALENESS_KEY)
# 別の版が保存した英字欄のうち、lane_costsが正規化しない欄も読み取る。  # pyfltr: allow-comment
_LEGACY_SECONDS_KEYS = {"implementation_seconds": IMPLEMENTATION_SECONDS_KEY, "integration_seconds": INTEGRATION_SECONDS_KEY}
_LANE_COST_KEYS = frozenset(
    {
        _selection.LANE_KEY,
        _selection.STAGE_KEY,
        _selection.PRIOR_LANES_KEY,
        _selection.START_DEPENDENCIES_KEY,
        IMPLEMENTATION_SECONDS_KEY,
        INTEGRATION_SECONDS_KEY,
        _selection.UNCORRECTED_IMPLEMENTATION_KEY,
        _selection.UNCORRECTED_INTEGRATION_KEY,
        _selection.RATIONALE_KEY,
        _selection.INTEGRATION_STATE_KEY,
        "after_lanes",
        *_LEGACY_SECONDS_KEYS,
    }
)
TOP_LEVEL_KEYS = frozenset(
    {
        _selection.DECISIONS_KEY,
        "decisions",
        _selection.LANE_ORDER_KEY,
        _selection.LANE_CANDIDATE_COUNT_KEY,
        _selection.LANE_COSTS_KEY,
        "lane_costs",
        _BLOCKERS_KEY,
        _selection.SINGLE_STAGE_ESTIMATE_KEY,
        _selection.STAGED_ESTIMATE_KEY,
        _selection.ESTIMATE_CORRECTION_KEY,
        _selection.TARGET_OVERRUN_COMPARISON_KEY,
        _selection.PROCESS_ESTIMATE_KEY,
        _selection.INITIAL_ALLOCATION_KEY,
        _selection.ADDED_WIS_KEY,
        _selection.ADDITION_ALLOCATIONS_KEY,
        _selection.OLDER_DEFERRALS_KEY,
        EXCLUSION_RECORDS_KEY,
        "未割当",
        "公開待ち",
    }
)
MODEL_ROLES = ("実装担当", "実行レビュー担当")
_NEXT_ALLOCATION_SETS = "`初回配分`の`候補WI`・`レーン割当`と`追加WI`を、初回の元候補と初回確定後の追加の区分へ直す"
_NEXT_SELECTED_SET = "初回割当にあるWIの項目を`選定`に残し、初回確定後に加えたWIを`追加WI`へ記録する"
_NEXT_INITIAL_LANE = "初回割当を保ち、未着手WIを移すときは--transfer-wiを使う"
_NEXT_COMPONENT_COVER = "`不可分成分`が初回の実施対象WIを過不足なく1回ずつ覆うよう、初回選定の結合条件の記録から直す"
_NEXT_EDGE_PAIR = "結合条件の`WI1`・`WI2`を、同じ不可分成分の異なる構成WIへ直す"
_NEXT_EDGE_FAILURE = "診断行が示す条件を直す。依存と再開計画は根拠を元のWIのfrontmatterと`再開位置`の値へそろえる"
_NEXT_COMPONENT_LINK = "不可分成分の構成WIを有効な結合条件で連結させるか、初回選定の記録から成分を分け直す"
_NEXT_COMPONENT_LANE = "不可分成分の全WIを同じ初回レーンへ割り当てる"
_NEXT_LANE_BOUND = (
    "メインの直接作業・別のサブエージェント・既存レーンへの合流を品質・費用・時間で比較し、"
    "診断が示す時点の上限内のレーンへまとめ、複数成分は同じレーンで順に扱う。"
    "担当者の選択とレーンという資源の数を区別し、"
    "`agent-toolkit:process-wi/references/selection.md`「レーン分けと配分」の基準に従う"
)


def _explicit_model(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        candidates = _model_config.parse_stage_model_candidates(value)
    except ValueError:
        return False
    if len(candidates) != 1:
        return False
    engine, model, effort = candidates[0]
    return value == f"{engine}:{model}/{effort}" or engine == "opencode" and value == f"{engine}:{model}@{effort}"


def has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_exclusion_record(record: object) -> bool:
    if not isinstance(record, dict) or set(record) != {"照合値", "理由", "WI", "例外"}:
        return False
    names, reasons = record["WI"], record["例外"]
    return bool(
        has_text(record["照合値"])
        and has_text(record["理由"])
        and is_string_list(names)
        and names
        and len(names) == len(set(names))
        and isinstance(reasons, dict)
        and not (set(reasons) - set(names))
        and all(has_text(value) for value in reasons.values())
    )


def connected_members(links: dict[str, set[str]], start: str) -> set[str]:
    pending = [start]
    visited: set[str] = set()
    while pending:
        name = pending.pop()
        if name not in visited:
            visited.add(name)
            pending.extend(links[name] - visited)
    return visited


def decision_metadata_errors(item: dict[str, object], label: str) -> tuple[list[str], list[str]]:
    errors = [f"{label}: 未知の欄: {key}" for key in item if key not in _DECISION_KEYS]
    model_errors: list[str] = []
    errors.extend(
        f"{label}: `{key}`が文字列ではない: {item[key]!r}"
        for key in _DECISION_STRING_KEYS
        if key in item and not isinstance(item[key], str)
    )
    if URGENT_DELAY_KEY in item and not has_text(item[URGENT_DELAY_KEY]):
        errors.append(f"{label}: `{URGENT_DELAY_KEY}`には空でない理由を指定する")
    state = item.get(_selection.INTEGRATION_STATE_KEY, _selection.NOT_INTEGRATED)
    if state not in (_selection.NOT_INTEGRATED, _selection.INTEGRATED):
        errors.append(f"{label}: 統合状態は未統合か統合済みを指定する: {state!r}")
    if _selection.OBSERVATION_OWNER_KEY in item and (
        item[_selection.OBSERVATION_OWNER_KEY] != _selection.OBSERVATION_OWNER_MAIN
        or item.get(_selection.LANE_KEY) == LANE_NONE
        or state == _selection.INTEGRATED
    ):
        errors.append(f"{label}: 公開後の観測担当は、統合済みでないレーン所属項目に統括を指定する")
    if _selection.PRIORITY_PUBLICATION_KEY in item and (
        _selection.priority_target(item[_selection.PRIORITY_PUBLICATION_KEY]) is None
        or item.get(_selection.LANE_KEY) == LANE_NONE
    ):
        errors.append(f"{label}: 先行公開はレーン所属のWIに対象リポジトリと公開先系統を指定する")
    if STALENESS_KEY in item and not isinstance(item[STALENESS_KEY], dict):
        errors.append(f"{label}: `{STALENESS_KEY}`が写像ではない: {item[STALENESS_KEY]!r}")
    if _selection.TRANSFERRED_FROM_KEY in item and not is_string_list(item[_selection.TRANSFERRED_FROM_KEY]):
        errors.append(
            f"{label}: `{_selection.TRANSFERRED_FROM_KEY}`が文字列の列ではない: {item[_selection.TRANSFERRED_FROM_KEY]!r}"
        )
    upstream_targets = item.get(UPSTREAM_TARGETS_KEY, LANE_NONE)
    if upstream_targets != LANE_NONE and not is_string_list(upstream_targets):
        errors.append(f"{label}: `{UPSTREAM_TARGETS_KEY}`が文字列の列ではない: {upstream_targets!r}")
    model_types = item.get(_selection.MODEL_TYPES_KEY, {})
    if not isinstance(model_types, dict) or any(
        role not in MODEL_ROLES or not _explicit_model(value) for role, value in model_types.items()
    ):
        model_errors.append(
            f"{label}: `{_selection.MODEL_TYPES_KEY}`が担当別のengine:model/effortではない"
            f"（opencodeはprovider/model@effort）: {model_types!r}"
        )
    return errors, model_errors


def start_dependencies_error(start: object, label: str) -> str | None:
    if not is_string_list(start) or len(set(start)) != len(start):
        return f"{label}: `{_selection.START_DEPENDENCIES_KEY}`が重複のない文字列の列ではない: {start!r}"
    return None


def saved_structure_errors(selection: object, *, require_bound: bool) -> tuple[list[str], list[str]]:
    errors, model_errors = structure_errors(selection)
    if isinstance(selection, dict):
        if _selection.LANE_ORDER_KEY in selection:
            if require_bound and _selection.LANE_CANDIDATE_COUNT_KEY not in selection:
                errors.append(f"必須の欄がない: {_selection.LANE_CANDIDATE_COUNT_KEY}")
        elif _selection.INITIAL_ALLOCATION_KEY not in selection:
            errors.append(
                "初回配分がない。初回候補WI・レーン割当・不可分成分の構成WIと結合条件を、"
                "元候補と初回選定の記録から補って再実行する"
            )
    return errors, model_errors


def structure_errors(selection: object) -> tuple[list[str], list[str]]:
    if not isinstance(selection, dict):
        return ["最上位が写像ではない"], []
    errors = [f"未知の欄: {key}" for key in selection if key not in TOP_LEVEL_KEYS]
    if error := older_deferrals_error(selection.get(_selection.OLDER_DEFERRALS_KEY, {}), saved=True):
        errors.append(error)
    count_key = _selection.LANE_CANDIDATE_COUNT_KEY
    if count_key in selection and _selection.compact_lane_candidate_count(selection) is None:
        errors.append(f"`{count_key}`は現形式の選定にだけ、0以上の整数で保存する")
    comparison = _selection.SINGLE_STAGE_ESTIMATE_KEY
    if comparison in selection and not is_non_negative_number(selection[comparison]):
        errors.append(f"`{comparison}`の型はbool以外の0以上の数値とする: {selection[comparison]!r}")
    exclusion_records = selection.get(EXCLUSION_RECORDS_KEY, [])
    if not isinstance(exclusion_records, list) or not all(_valid_exclusion_record(row) for row in exclusion_records):
        errors.append("除外記録は照合値、理由、WI一覧、例外の対応を持つ列とする")
    model_errors: list[str] = []
    staged = _selection.STAGED_ESTIMATE_KEY
    if staged in selection and selection[staged] != _selection.NO_STAGED_PLAN and not is_non_negative_number(selection[staged]):
        errors.append(f"`{staged}`はbool以外の0以上の数値か`{_selection.NO_STAGED_PLAN}`とする")
    overrun = _selection.TARGET_OVERRUN_COMPARISON_KEY
    if overrun in selection and (not isinstance(selection[overrun], str) or not selection[overrun].strip()):
        errors.append(f"`{overrun}`は空でない文字列とする")
    if _selection.ESTIMATE_CORRECTION_KEY in selection:
        errors.extend(_correction_structure_errors(selection[_selection.ESTIMATE_CORRECTION_KEY]))
    if _selection.PROCESS_ESTIMATE_KEY in selection:
        errors.extend(_estimate.structure_errors(selection[_selection.PROCESS_ESTIMATE_KEY]))
    items = _selection.decisions(selection)
    if items is None:
        errors.append(f"`{_selection.DECISIONS_KEY}`の列がない")
        items = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            errors.append(f"`{_selection.DECISIONS_KEY}`の{index}件目が写像ではない")
            continue
        label = item.get(_selection.WI_KEY) if isinstance(item.get(_selection.WI_KEY), str) else f"{index}件目"
        errors.extend(f"{label}: 必須の欄がない: {key}" for key in _DECISION_REQUIRED_KEYS if key not in item)
        errors.extend(
            f"{label}: `{key}`が文字列ではない: {item[key]!r}"
            for key in (_selection.WI_KEY, _selection.LANE_KEY)
            if key in item and not isinstance(item[key], str)
        )
        row_errors, row_model_errors = decision_metadata_errors(item, str(label))
        errors.extend(row_errors)
        model_errors.extend(row_model_errors)
    compact = _selection.LANE_ORDER_KEY in selection
    costs = _selection.lane_costs(selection)
    if costs is None:
        errors.append(f"`{_selection.LANE_COSTS_KEY}`の列がない")
        costs = []
    for index, row in enumerate(costs, start=1):
        if not isinstance(row, dict):
            errors.append(f"`{_selection.LANE_COSTS_KEY}`の{index}件目が写像ではない")
            continue
        label = row.get(_selection.LANE_KEY) if isinstance(row.get(_selection.LANE_KEY), str) else f"{index}件目"
        errors.extend(f"{label}: 未知の欄: {key}" for key in row if key not in _LANE_COST_KEYS)
        if not isinstance(row.get(_selection.LANE_KEY), str):
            errors.append(f"{label}: `{_selection.LANE_KEY}`が文字列ではない")
        stage = row.get(_selection.STAGE_KEY, 1)
        if not isinstance(stage, int) or isinstance(stage, bool) or stage < 1:
            errors.append(f"{label}: `{_selection.STAGE_KEY}`が1以上の整数ではない: {stage!r}")
        prior = row.get(_selection.PRIOR_LANES_KEY, [])
        if not is_string_list(prior) or len(prior) != len(set(prior)):
            errors.append(f"{label}: `{_selection.PRIOR_LANES_KEY}`が重複のない文字列の列ではない: {prior!r}")
        start = row.get(_selection.START_DEPENDENCIES_KEY, [])
        if error := start_dependencies_error(start, str(label)):
            errors.append(error)
        elif _selection.PRIOR_LANES_KEY in row and isinstance(prior, list) and any(item not in prior for item in start):
            errors.append(f"{label}: `{_selection.START_DEPENDENCIES_KEY}`は`{_selection.PRIOR_LANES_KEY}`の部分集合にする")
        if _selection.lane_has_self_dependency(row):
            errors.append(f"{label}: 自身を先行レーンには指定できない")
        for key in () if compact else (IMPLEMENTATION_SECONDS_KEY, INTEGRATION_SECONDS_KEY):
            legacy = next(name for name, current in _LEGACY_SECONDS_KEYS.items() if current == key)
            value = row.get(key, row.get(legacy))
            if not is_non_negative_number(value):
                errors.append(f"{label}: `{key}`が0以上の数値ではない: {value!r}")
        rationale = row.get(_selection.RATIONALE_KEY)
        for key in (_selection.UNCORRECTED_IMPLEMENTATION_KEY, _selection.UNCORRECTED_INTEGRATION_KEY):
            if key in row and not is_non_negative_number(row[key]):
                errors.append(f"{label}: `{key}`が0以上の数値ではない: {row[key]!r}")
        if _selection.RATIONALE_KEY in row and (not isinstance(rationale, str) or not rationale.strip()):
            errors.append(f"{label}: `{_selection.RATIONALE_KEY}`が空でない文字列ではない: {rationale!r}")
        state = row.get(_selection.INTEGRATION_STATE_KEY, _selection.NOT_INTEGRATED)
        if state not in (_selection.NOT_INTEGRATED, _selection.INTEGRATED):
            errors.append(f"{label}: 統合状態は未統合か統合済みを指定する: {state!r}")
    declared_lanes = Counter(
        row[_selection.LANE_KEY] for row in costs if isinstance(row, dict) and isinstance(row.get(_selection.LANE_KEY), str)
    )
    if duplicates := sorted(lane for lane, count in declared_lanes.items() if count > 1):
        errors.append(f"レーンの記録が重複している: {duplicates}")
    assigned_lanes = {
        item[_selection.LANE_KEY] for item in items if isinstance(item, dict) and isinstance(item.get(_selection.LANE_KEY), str)
    } - {LANE_NONE}
    if missing_lanes := sorted(assigned_lanes - declared_lanes.keys()):
        errors.append(f"割当先のレーンの記録がない: {missing_lanes}")
    blockers = selection.get(_BLOCKERS_KEY, [])
    if not is_string_list(blockers):
        errors.append(f"`{_BLOCKERS_KEY}`が文字列の列ではない: {blockers!r}")
    if _selection.INITIAL_ALLOCATION_KEY in selection:
        errors.extend(_allocation_structure_errors(selection[_selection.INITIAL_ALLOCATION_KEY]))
    added = selection.get(_selection.ADDED_WIS_KEY, [])
    if not is_string_list(added) or len(added) != len(set(added)):
        errors.append("追加WIは重複のないWIファイル名の列にする")
    allocations = selection.get(_selection.ADDITION_ALLOCATIONS_KEY, [])
    if not isinstance(allocations, list) or any(
        not isinstance(row, dict)
        or any(not isinstance(name, str) or not name or not isinstance(lane, str) or not lane for name, lane in row.items())
        for row in allocations
    ):
        errors.append("追加時の配分は、追加時点ごとの未終了WIファイル名からレーン名への写像の列にする")
    return errors, model_errors


def older_deferrals_error(value: object, *, saved: bool = False) -> str | None:
    def valid_reason(reason: object) -> bool:
        if saved:
            return isinstance(reason, list) and bool(reason) and all(has_text(item) for item in reason)
        return has_text(reason)

    if not isinstance(value, dict) or any(
        not isinstance(name, str) or not name.endswith(".md") or "/" in name or "\\" in name or not valid_reason(reason)
        for name, reason in value.items()
    ):
        contents = "空でない理由の列" if saved else "空でない理由"
        return f"`{_selection.OLDER_DEFERRALS_KEY}`はWIファイル名から{contents}への写像にする"
    return None


_NEXT_STAGE_SEQUENCE = "`レーンの所要時間`の`段階`を1から欠番なく連続する値へ直す"
_NEXT_PRIOR_MISSING = "段階2以上のレーンの`先行レーン`へ、先に統合する前段のレーンを挙げる"
_NEXT_PRIOR_INVALID = "`先行レーン`を、選定に存在し自レーンより前の段階にあるレーンへ直す"


def lane_stage_errors(
    selection: dict[str, object], items: Sequence[object], costs: Sequence[object]
) -> list[_next_action.ActionableError]:
    lanes = {
        item[_selection.LANE_KEY]
        for item in items
        if isinstance(item, dict) and isinstance(item.get(_selection.LANE_KEY), str) and item[_selection.LANE_KEY] != LANE_NONE
    }
    rows: dict[str, tuple[int, list[str]]] = {}
    integrated = _selection.integrated_lanes(selection)
    decisions = [item for item in items if isinstance(item, dict)]
    sources = _selection.transfer_source_lanes(decisions)
    work = {
        str(lane): {str(item[_selection.WI_KEY]) for item in _selection.lane_remaining_wis(decisions, lane, integrated)}
        for lane in lanes
    }
    errors: list[_next_action.ActionableError] = []
    for row in costs:
        if not isinstance(row, dict) or not isinstance(row.get(_selection.LANE_KEY), str):
            continue
        lane = row[_selection.LANE_KEY]
        rows[lane] = (
            typing.cast(int, row.get(_selection.STAGE_KEY, 1)),
            typing.cast(list[str], row.get(_selection.PRIOR_LANES_KEY, [])),
        )
    last_pending_stage = max((stage for lane, (stage, _) in rows.items() if work.get(lane)), default=0)
    # 完了済みの前段は元配分の連番を保つため残す。  # pyfltr: allow-comment
    ordered_stages = sorted({stage for stage, _ in rows.values() if stage <= last_pending_stage})
    for expected, stage in enumerate(ordered_stages, start=1):
        if stage != expected:
            errors.append(
                _next_action.ActionableError(
                    Check.MISTAKE.explain(f"段階が1から連続しない: 段階{expected}がない"), next_action=_NEXT_STAGE_SEQUENCE
                )
            )
            break
    for lane, (stage, prior) in rows.items():
        if work.get(lane) and stage > 1 and not prior:
            errors.append(
                _next_action.ActionableError(
                    Check.MISTAKE.explain(f"{lane}: 段階{stage}の後段に先行レーンがない"), next_action=_NEXT_PRIOR_MISSING
                )
            )
        for predecessor in prior:
            if (predecessor not in lanes or predecessor not in rows) and predecessor not in sources:
                errors.append(
                    _next_action.ActionableError(
                        Check.MISTAKE.explain(f"{lane}: 先行レーン{predecessor}が選定に無いか、前の段階のレーンではない"),
                        next_action=_NEXT_PRIOR_INVALID,
                    )
                )
        if work.get(lane):
            try:
                dependencies = _selection.start_dependency_lanes(selection, lane, work[lane], prior)
            except ValueError as error:
                errors.append(_next_action.ActionableError(Check.MISTAKE.explain(str(error)), next_action=_NEXT_PRIOR_INVALID))
            else:
                for predecessor in dependencies:
                    if work.get(predecessor) and rows.get(predecessor, (0, []))[0] >= stage:
                        errors.append(
                            _next_action.ActionableError(
                                Check.MISTAKE.explain(f"{lane}: 先行レーン{predecessor}が前の段階のレーンではない"),
                                next_action=_NEXT_PRIOR_INVALID,
                            )
                        )
    return errors


def _allocation_structure_errors(value: object) -> list[str]:
    if not isinstance(value, dict) or set(value) != {"候補WI", "レーン割当", "不可分成分"}:
        return ["初回配分には候補WI・レーン割当・不可分成分の3欄を指定する"]
    errors: list[str] = []
    candidates, assignments, components = (value[key] for key in ("候補WI", "レーン割当", "不可分成分"))
    if not is_string_list(candidates) or len(candidates) != len(set(candidates)):
        errors.append("初回配分の候補WIは重複のないWIファイル名の列にする")
    if not isinstance(assignments, dict) or any(
        not isinstance(key, str) or not isinstance(lane, str) or not lane.strip() for key, lane in assignments.items()
    ):
        errors.append("初回配分のレーン割当はWIから空でないレーン名への写像にする")
    if not isinstance(components, list):
        return [*errors, "初回配分の不可分成分は列にする"]
    for index, component in enumerate(components, 1):
        label = f"初回配分の不可分成分{index}"
        keys = {"WI", "結合条件"}
        if not isinstance(component, dict) or set(component) != keys:
            errors.append(f"{label}: 欄を{', '.join(sorted(keys))}へそろえ、成分別の実装秒数・統合秒数を除く")
            continue
        names = component["WI"]
        if not is_string_list(names) or not names or len(names) != len(set(names)):
            errors.append(f"{label}: WIは空でない重複のない文字列の列にする")
        edges = component["結合条件"]
        if not isinstance(edges, list):
            errors.append(f"{label}: 結合条件は列にする")
            continue
        for edge in edges:
            if not isinstance(edge, dict) or set(edge) != {"WI1", "WI2", "種別", "根拠"}:
                errors.append(f"{label}: 結合条件にはWI1・WI2・種別・根拠を指定する")
            elif (
                not all(isinstance(edge[key], str) and edge[key].strip() for key in ("WI1", "WI2"))
                or edge["種別"] not in ("依存", "再開計画")
                or not isinstance(edge["根拠"], dict)
            ):
                errors.append(f"{label}: 結合条件のWI・種別・構造化した根拠を直す")
    return errors


def addition_exceeds_lane_bound(lanes: set[str], existing_lanes: set[str], count: int) -> bool:
    return bool(lanes - existing_lanes) and len(lanes) > lane_bound(count)


def _lanes_before_latest_addition(
    assignments: dict[str, str], allocations: list[dict[str, str]], items: list[dict[str, typing.Any]]
) -> set[str]:
    past = (assignments, *allocations[:-1])
    past_wis = {name for allocation in past for name in allocation}
    added = allocations[-1].keys() - past_wis
    return (
        {lane for allocation in past for lane in allocation.values()}
        | {lane for item in items for lane in item.get(_selection.TRANSFERRED_FROM_KEY, [])}
        | {item[_selection.LANE_KEY] for item in items if item[_selection.WI_KEY] not in added}
    )


def allocation_errors(selection: dict[str, object]) -> list[_next_action.ActionableError]:
    """初回・各追加時点を別々に検査し、再配分で過去の上限違反を隠さない。  pyfltr: allow-comment"""
    data = typing.cast(dict[str, typing.Any], selection[_selection.INITIAL_ALLOCATION_KEY])
    assignments: dict[str, str] = data["レーン割当"]
    candidates = set(data["候補WI"])
    items = typing.cast(list[dict[str, typing.Any]], _selection.decisions(selection))
    selected = {item[_selection.WI_KEY] for item in items}
    added = set(typing.cast(list[str], selection.get(_selection.ADDED_WIS_KEY, [])))
    errors: list[_next_action.ActionableError] = []
    violation = _next_action.ActionableError
    if not set(assignments) <= candidates or set(assignments) & added:
        errors.append(violation("初回候補・初回割当・追加WIの集合が矛盾する", next_action=_NEXT_ALLOCATION_SETS))
    if selected != set(assignments) | added:
        errors.append(violation("選定のWI集合が初回割当と追加WIの和に一致しない", next_action=_NEXT_SELECTED_SET))
    current = {item[_selection.WI_KEY]: item[_selection.LANE_KEY] for item in items}
    for item in items:
        name = item[_selection.WI_KEY]
        lane = item[_selection.LANE_KEY]
        history = item.get(_selection.TRANSFERRED_FROM_KEY, [])
        if name in assignments and assignments[name] != (history[0] if history else lane):
            errors.append(violation(f"{name}: 初回のレーン割当が移管元と一致しない", next_action=_NEXT_INITIAL_LANE))
    groups: list[dict[str, typing.Any]] = data["不可分成分"]
    members = [name for group in groups for name in group["WI"]]
    active = {name for name, lane in assignments.items() if lane != LANE_NONE}
    if set(members) != active or len(members) != len(set(members)):
        errors.append(
            violation(
                "初回配分の不可分成分が初回の実施対象WIを過不足なく1回ずつ覆っていない", next_action=_NEXT_COMPONENT_COVER
            )
        )
    for group in groups:
        names = set(group["WI"])
        links: dict[str, set[str]] = {name: set() for name in names}
        for edge in group["結合条件"]:
            first, second = edge["WI1"], edge["WI2"]
            if first == second or first not in names or second not in names:
                errors.append(
                    violation("結合条件のWIの組が不可分成分の異なる構成項目を指していない", next_action=_NEXT_EDGE_PAIR)
                )
                continue
            failures = allocation_edge_failures(edge)
            if failures:
                errors.append(
                    violation(
                        f"{first}と{second}: {edge['種別']}の結合根拠が成立しない: {'; '.join(failures)}",
                        next_action=_NEXT_EDGE_FAILURE,
                    )
                )
                continue
            links[first].add(second)
            links[second].add(first)
        visited = connected_members(links, next(iter(names)))
        if visited != names:
            errors.append(
                violation(f"不可分成分が有効な結合条件で連結していない: {sorted(names)}", next_action=_NEXT_COMPONENT_LINK)
            )
        if len({assignments.get(name) for name in names}) != 1:
            errors.append(
                violation(f"不可分成分を複数の初回レーンへ分けている: {sorted(names)}", next_action=_NEXT_COMPONENT_LANE)
            )
    checks: list[tuple[str, int, set[str], set[str]]] = [("初回配分", len(candidates), set(assignments.values()), set())]
    if _selection.ADDITION_ALLOCATIONS_KEY in selection:
        allocations = typing.cast(list[dict[str, str]], selection[_selection.ADDITION_ALLOCATIONS_KEY])
        for index, assignment in enumerate(allocations, start=1):
            if assignment.keys() - selected:
                errors.append(violation(f"追加時の配分{index}: 選定にないWIがある", next_action=_NEXT_SELECTED_SET))
        if allocations:
            latest = allocations[-1]
            checks.append(
                (
                    f"追加時の配分{len(allocations)}",
                    len(latest),
                    set(latest.values()),
                    _lanes_before_latest_addition(assignments, allocations, items),
                )
            )
    else:
        # 旧形式で復元できる累計だけを検査する。新契約で必要な各時点の集合は推測で作らない。  # pyfltr: allow-comment
        cumulative_lanes = set(current.values()) | {
            lane for item in items for lane in item.get(_selection.TRANSFERRED_FROM_KEY, [])
        }
        checks.append(("累計の全体配分", len(candidates), cumulative_lanes, set()))
    for scope, count, lanes, existing_lanes in checks:
        bound = lane_bound(count)
        active_lanes = lanes - {LANE_NONE}
        if addition_exceeds_lane_bound(active_lanes, existing_lanes, count):
            errors.append(
                violation(
                    f"{scope}: N={count}、上限B={bound}、実レーン数={len(active_lanes)}: レーン数が上限を超える",
                    next_action=_NEXT_LANE_BOUND,
                )
            )
    return errors


def allocation_edge_failures(edge: dict[str, typing.Any]) -> list[str]:
    """結合の辺が成立しない条件を、比べた値とともに列で返す。空列は成立を表す。  pyfltr: allow-comment

    依存と再開計画は根拠が保持する元入力の値から判定し、元入力との一致は呼出側が確かめる。意味の検収はメインが行う。
    """
    first, second, kind, evidence = (edge[key] for key in ("WI1", "WI2", "種別", "根拠"))
    if kind == "依存":
        return _dependency_edge_failures(first, second, evidence)
    if kind == "再開計画":
        keys = {"計画1", "計画2"}
        if set(evidence) != keys:
            return [_evidence_keys_failure(evidence, keys)]
        failures = []
        plans = (evidence["計画1"], evidence["計画2"])
        if not all(isinstance(plan, str) and plan.strip() for plan in plans):
            failures.append(f"計画1・計画2が空でない文字列ではない: {plans[0]!r}、{plans[1]!r}")
        elif plans[0] != plans[1]:
            failures.append(f"計画1と計画2が異なる: {plans[0]}、{plans[1]}")
        elif plans[0] in ("なし", "計画なし"):
            failures.append(f"計画が再開計画を指さない: {plans[0]}")
        return failures
    return [f"結合条件の種別が依存・再開計画ではない: {kind!r}"]


def _dependency_edge_failures(first: str, second: str, evidence: dict[str, typing.Any]) -> list[str]:
    keys = {"リポジトリ1", "リポジトリ2", "依存元", "depends_on"}
    if set(evidence) != keys:
        return [_evidence_keys_failure(evidence, keys)]
    failures = []
    repositories = (evidence["リポジトリ1"], evidence["リポジトリ2"])
    if not isinstance(repositories[0], str) or not repositories[0].strip():
        failures.append(f"リポジトリ1が空でない文字列ではない: {repositories[0]!r}")
    elif repositories[0] != repositories[1]:
        failures.append(f"リポジトリ1とリポジトリ2が異なる: {repositories[0]}、{repositories[1]!r}")
    source = evidence["依存元"]
    if source not in (first, second):
        failures.append(f"依存元が両端のWIではない: 依存元={source!r}、両端={first}、{second}")
    elif not is_string_list(evidence["depends_on"]):
        failures.append(f"depends_onが文字列の列ではない: {evidence['depends_on']!r}")
    elif (target := second if source == first else first) not in evidence["depends_on"]:
        failures.append(f"依存元{source}のdepends_onが他端{target}を含まない: depends_on={evidence['depends_on']}")
    return failures


def _evidence_keys_failure(evidence: dict[str, typing.Any], expected: typing.AbstractSet[str]) -> str:
    return f"根拠の欄が{'・'.join(sorted(expected))}ではない: 実際の欄={'・'.join(sorted(map(str, evidence)))}"


def is_string_list(value: object) -> typing.TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def is_non_negative_number(value: object) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and value >= 0
        and (not isinstance(value, float) or math.isfinite(value))
    )


def _record_structure_errors(label: str, field: str, records: object, keys: set[str]) -> list[str]:
    if not isinstance(records, list):
        return [f"{label}: `{field}`が列ではない"]
    return [
        f"{label}: `{field}`の各記録は{'・'.join(sorted(keys))}を文字列で持つ写像にする"
        for record in records
        if not isinstance(record, dict) or set(record) != keys or any(not isinstance(value, str) for value in record.values())
    ]


def _correction_structure_errors(value: object) -> list[str]:
    field = _selection.ESTIMATE_CORRECTION_KEY
    records = {"参照した記録", "除外した記録"}
    coefficients = (_selection.IMPLEMENTATION_COEFFICIENT_KEY, _selection.INTEGRATION_COEFFICIENT_KEY)
    current = {*coefficients, _selection.SHARED_WAIT_SECONDS_KEY, *records}
    # 共有待ちの算定欄は既存の保存版にはない。  # pyfltr: allow-comment
    accepted = (current | {_selection.SHARED_WAIT_BASIS_KEY}, current, {"係数", *records})
    if not isinstance(value, dict) or set(value) not in accepted:
        return [f"`{field}`は実装係数・統合係数・共有待ち秒数・共有待ちの算定・参照した記録・除外した記録を持つ写像にする"]
    errors = []
    basis = value.get(_selection.SHARED_WAIT_BASIS_KEY, _selection.SHARED_WAIT_MEASURED)
    if basis not in (_selection.SHARED_WAIT_MEASURED, _selection.SHARED_WAIT_ESTIMATED):
        errors.append(
            f"`{field}`の共有待ちの算定は`{_selection.SHARED_WAIT_MEASURED}`か`{_selection.SHARED_WAIT_ESTIMATED}`にする"
        )
    for key in ("係数",) if "係数" in value else coefficients:
        if not is_non_negative_number(value[key]) or value[key] == 0:
            errors.append(f"`{field}`の{key}はbool以外の0より大きい有限数にする")
    if _selection.SHARED_WAIT_SECONDS_KEY in value and not is_non_negative_number(value[_selection.SHARED_WAIT_SECONDS_KEY]):
        errors.append(f"`{field}`の共有待ち秒数はbool以外の0以上の有限数にする")
    if not is_string_list(value["参照した記録"]) or any(not record.strip() for record in value["参照した記録"]):
        errors.append(f"`{field}`の参照した記録は空でない文字列の列にする")
    errors.extend(_record_structure_errors(field, "除外した記録", value["除外した記録"], {"記録", "理由"}))
    if isinstance(value["除外した記録"], list):
        for record in value["除外した記録"]:
            if isinstance(record, dict) and any(isinstance(part, str) and not part.strip() for part in record.values()):
                errors.append(f"`{field}`の除外した記録と理由は空でない文字列にする")
    return errors


def drop_deprecated_fields(selection: object) -> None:
    """廃止した旧欄と`書込重複`の結合条件を検査の前に読み捨てる。  pyfltr: allow-comment"""
    if not isinstance(selection, dict):
        return
    for key in _selection.DEPRECATED_TOP_LEVEL_KEYS:
        selection.pop(key, None)
    items = selection.get(_selection.DECISIONS_KEY, selection.get("decisions"))
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            for key in _selection.DEPRECATED_DECISION_KEYS:
                item.pop(key, None)
    initial = selection.get(_selection.INITIAL_ALLOCATION_KEY)
    if isinstance(initial, dict) and isinstance(initial.get("不可分成分"), list):
        rebuilt: list[object] = []
        for component in initial["不可分成分"]:
            if not isinstance(component, dict) or not isinstance(component.get("結合条件"), list):
                rebuilt.append(component)
                continue
            raw_edges = component["結合条件"]
            if not any(isinstance(edge, dict) and edge.get("種別") == "書込重複" for edge in raw_edges):
                rebuilt.append(component)
                continue
            kept_edges = [edge for edge in raw_edges if not (isinstance(edge, dict) and edge.get("種別") == "書込重複")]
            members = component.get("WI")
            if (
                not is_string_list(members)
                or not members
                or any(
                    not isinstance(edge, dict) or not isinstance(edge.get("WI1"), str) or not isinstance(edge.get("WI2"), str)
                    for edge in kept_edges
                )
            ):
                rebuilt.append({**component, "結合条件": kept_edges})
                continue
            links: dict[str, set[str]] = {name: set() for name in members}
            for edge in kept_edges:
                if (
                    isinstance(edge, dict)
                    and isinstance(first := edge.get("WI1"), str)
                    and isinstance(second := edge.get("WI2"), str)
                    and first in links
                    and second in links
                ):
                    links[first].add(second)
                    links[second].add(first)
            remaining = set(members)
            while remaining:
                seed = next(name for name in members if name in remaining)
                connected = connected_members(links, seed)
                rebuilt.append(
                    {
                        "WI": [name for name in members if name in connected],
                        "結合条件": [edge for edge in kept_edges if isinstance(edge, dict) and edge.get("WI1") in connected],
                    }
                )
                remaining -= connected
        initial["不可分成分"] = rebuilt
