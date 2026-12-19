from __future__ import annotations

import copy
import typing
from collections import Counter

import selection_contract
from agent_toolkit._atk import selection_validation
from agent_toolkit._atk.selection_resume import resume_plan_id
from agent_toolkit._plan import selection as _selection
from check_selection_lanes import derive_lane_order, derives_lane_order

_Rows = list[dict[str, object]]
_SECONDS = {"implementation_seconds": "実装秒数", "integration_seconds": "統合秒数"}


class TemporaryLaneCollisionError(ValueError):
    pass


def _rows(data: dict[str, object], *, costs: bool = False) -> _Rows:
    return typing.cast(_Rows, _selection.lane_costs(data) if costs else _selection.decisions(data))


def _pin_integrated_items(items: _Rows, integrated: set[str]) -> None:
    for item in items:
        lane = item.get(_selection.LANE_KEY, item.get("lane"))
        if lane in integrated and _selection.lane_owns(item, lane):
            item.setdefault(_selection.INTEGRATION_STATE_KEY, _selection.INTEGRATED)


def _costs(data: dict[str, object]) -> _Rows:
    rows = _rows(data, costs=True)
    lanes = {str(item[_selection.LANE_KEY]) for item in _rows(data)} - {"なし"}
    names = [str(row[_selection.LANE_KEY]) for row in rows]
    if len(names) != len(set(names)) or set(names) != lanes:
        raise ValueError("所要時間は対象レーンごとに1件を指定する")
    for row in rows:
        for legacy, current in _SECONDS.items():
            if current not in row and legacy in row:
                row[current] = row[legacy]
            row.pop(legacy, None)
        if "after_lanes" in row:
            row.setdefault(_selection.PRIOR_LANES_KEY, row.pop("after_lanes"))
    return rows


def reopen_wis(existing: dict[str, object], names: list[str], *, new_plan: bool = False) -> dict[str, object]:
    result = copy.deepcopy(existing)
    items = typing.cast(_Rows, result.get(_selection.DECISIONS_KEY, result.get("decisions")))
    by_wi = {str(item.get(_selection.WI_KEY, item.get("awi"))): item for item in items}
    missing = set(names) - by_wi.keys()
    if missing:
        raise ValueError(f"再開対象WIが保存済み選定に無い: {sorted(missing)}")

    def lane_of(item: dict[str, object]) -> str:
        return str(item.get(_selection.LANE_KEY, item.get("lane")))

    targets = {lane_of(by_wi[name]) for name in names}
    if "なし" in targets:
        raise ValueError("レーンが`なし`のWIは元レーンで再開できない")
    _pin_integrated_items(items, _selection.integrated_lanes(existing))
    for name in names:
        by_wi[name].pop(_selection.OBSERVATION_OWNER_KEY, None)
        by_wi[name][_selection.INTEGRATION_STATE_KEY] = _selection.NOT_INTEGRATED
        if new_plan:
            by_wi[name]["再開位置"] = "なし"
    costs = typing.cast(_Rows, result.get(_selection.lane_rows_key(result), result.get("lane_costs")))
    if not targets <= {lane_of(row) for row in costs}:
        raise ValueError("再開対象WIの元レーンが保存済み選定に無い")
    for row in costs:
        if lane_of(row) in targets:
            row[_selection.INTEGRATION_STATE_KEY] = _selection.NOT_INTEGRATED
    return result


def transfer_wi(existing: dict[str, object], name: str, destination: str, cost_updates: object) -> dict[str, object]:
    result = copy.deepcopy(existing)
    items = _rows(result)
    by_wi = {str(item[_selection.WI_KEY]): item for item in items}
    item = by_wi.get(name)
    if item is None:
        raise ValueError(f"移管対象WIが保存済み選定に無い: {name}")
    source = str(item[_selection.LANE_KEY])
    if source == "なし":
        raise ValueError(f"{name}: レーンが`なし`のWIは移管できない")
    if not destination.strip() or destination == "なし":
        raise ValueError("移管先は空でない既存レーン名とする")
    if destination == source:
        raise ValueError(f"{name}: 移管先が現在のレーン{source}と同じ")
    if _selection.wi_is_integrated(item, _selection.integrated_lanes(result)):
        raise ValueError(f"{name}: 統合済みのWIは移管できない")
    if resume_plan_id(item.get("再開位置")) is not None:
        raise ValueError(f"{name}: 凍結した再開計画を持つWIは移管できない。元レーンで再開する")
    costs = _costs(result)
    rows = {str(row[_selection.LANE_KEY]): row for row in costs}
    if destination not in rows:
        raise ValueError(f"移管先レーンが保存済み選定に無い: {destination}")
    remains = any(other is not item and other[_selection.LANE_KEY] == source for other in items)
    needed = {source, destination} if remains else {destination}
    if _selection.LANE_ORDER_KEY not in result:
        if not isinstance(cost_updates, dict) or set(cost_updates) != needed:
            raise ValueError(f"旧形式の費用更新は移管後の最終値を{sorted(needed)}の全てへ指定する")
        errors = selection_contract.cost_update_errors(cost_updates, needed)
        if errors:
            raise ValueError("\n".join(errors))
    elif cost_updates is not None:
        raise ValueError("現形式の移管に費用更新は要らない")
    _pin_integrated_items(items, _selection.integrated_lanes(result))
    item[_selection.LANE_KEY] = destination
    item.pop(_selection.INTEGRATION_STATE_KEY, None)
    history = typing.cast(list[str], item.get(_selection.TRANSFERRED_FROM_KEY, []))
    item[_selection.TRANSFERRED_FROM_KEY] = list(dict.fromkeys([*history, source]))
    for lane, update in typing.cast(dict[str, dict[str, object]], cost_updates or {}).items():
        rows[lane].update(update)
    rows[destination][_selection.INTEGRATION_STATE_KEY] = _selection.NOT_INTEGRATED
    if not remains:
        costs = [row for row in costs if row[_selection.LANE_KEY] != source]
        stages = sorted({typing.cast(int, row.get(_selection.STAGE_KEY, 1)) for row in costs})
        for row in costs:
            if _selection.STAGE_KEY in row:
                row[_selection.STAGE_KEY] = stages.index(typing.cast(int, row[_selection.STAGE_KEY])) + 1
    result.pop("decisions", None)
    result.pop("lane_costs", None)
    result[_selection.DECISIONS_KEY] = items
    result[_selection.lane_rows_key(result)] = costs
    integrated = _selection.integrated_lanes(result)
    for row in costs:
        lane = str(row[_selection.LANE_KEY])
        followers = {str(other[_selection.WI_KEY]) for other in _selection.lane_remaining_wis(items, lane, integrated)}
        if not followers:
            continue
        predecessors = [
            prior
            for key in (_selection.START_DEPENDENCIES_KEY, _selection.PRIOR_LANES_KEY)
            for prior in typing.cast(list[str], row.get(key, []))
        ]
        _selection.start_dependency_lanes(result, lane, followers, predecessors)
    errors, models = selection_validation.structure_errors(result)
    if errors or models:
        raise ValueError("\n".join([*models, *errors]))
    return result


def merge_selection(
    existing: dict[str, object],
    added: dict[str, object],
    lane_map: object,
    cost_updates: object = None,
    *,
    derive_order: bool = False,
) -> dict[str, object]:
    existing, added = copy.deepcopy(existing), copy.deepcopy(added)
    derive = derive_order and derives_lane_order(added)
    compact = _selection.LANE_ORDER_KEY in existing
    if compact != (_selection.LANE_ORDER_KEY in added):
        raise ValueError("旧形式と現形式の選定を混ぜて追加できない")
    input_errors: list[str] = []
    correction_key = _selection.ESTIMATE_CORRECTION_KEY
    correction: dict[str, object] = {}
    additional_correction: dict[str, object] = {}
    coefficients: tuple[float, ...] = ()
    if not compact:
        if correction_key not in existing:
            input_errors.append("既存の選定YAMLに`見込みの補正`がない")
        correction = typing.cast(dict[str, object], existing.get(correction_key, {}))
        additional_correction = typing.cast(dict[str, object], added.get(correction_key, correction))
        if correction and ("係数" in correction) != ("係数" in additional_correction):
            input_errors.append("既存と追加の`見込みの補正`の形式が異なる。既存と同じ形式で追加分を記録する")
        elif correction:
            coefficients = _selection.correction_coefficients(typing.cast(_selection.Correction, correction))
            if coefficients != _selection.correction_coefficients(typing.cast(_selection.Correction, additional_correction)):
                input_errors.append("追加YAMLの`見込みの補正`の係数が既存と異なる。同じ工程別係数で追加分を補正する")
    first, second = _rows(existing), _rows(added)
    names = Counter(str(item[_selection.WI_KEY]) for item in [*first, *second])
    if duplicates := sorted(name for name, count in names.items() if count > 1):
        input_errors.append(f"同一WIを二重に追加できない: {duplicates}。選定原本の既存割当を確認する")
    if any(
        reason != "なし" for data in (existing, added) for reason in typing.cast(list[str], data.get("続行できない理由", []))
    ):
        input_errors.append("続行できない理由を解消してから統合する")
    lanes = {str(item[_selection.LANE_KEY]) for item in second} - {"なし"}
    if (
        not isinstance(lane_map, dict)
        or set(lane_map) != lanes
        or any(not isinstance(value, str) or not value.strip() or value == "なし" for value in lane_map.values())
    ):
        input_errors.append("レーン対応は追加側の全対象レーンだけをキー、最終レーンを空でない文字列の値とする")
        if not isinstance(lane_map, dict):
            raise ValueError("\n".join(input_errors))
    mapping = {
        lane: final
        for lane, final in lane_map.items()
        if lane in lanes and isinstance(final, str) and final.strip() and final != "なし"
    }
    existing_lanes = {str(item[_selection.LANE_KEY]) for item in first}
    collided = sorted(lane for lane, final in mapping.items() if lane in existing_lanes and final != lane)
    if collided:
        input_errors.append(
            f"既存レーンと同じ名前の仮名を別の最終レーンへコピーすると、合流前の配置で既存分との組を記録できない: {collided}"
        )
    for final in sorted(set(mapping.values()) - existing_lanes):
        members = {str(item[_selection.WI_KEY]) for item in second if mapping.get(str(item[_selection.LANE_KEY])) == final}
        identifier = final.removeprefix("lane-")
        if _selection.LANE_ID.fullmatch(final) is None or (len(identifier) > 2 and f"{identifier}.md" not in members):
            input_errors.append(
                f"{final}: 新設の最終レーンはlane-NNか、割り当てたWIの1件のIDを使うlane-<WIのID>で指定する。"
                "回収済みの番号を新しい割当に使う場合もlane-<WIのID>とし、番号はatk lane createが決める"
            )
    if cost_updates is not None:
        input_errors.extend(selection_contract.cost_update_errors(cost_updates, set(mapping.values())))
    if input_errors:
        error = TemporaryLaneCollisionError if collided and len(input_errors) == 1 else ValueError
        raise error("\n".join(input_errors))

    def destination(lane: str) -> str:
        return mapping.get(lane, lane)

    _pin_integrated_items(first, _selection.integrated_lanes(existing))

    for item in second:
        item.pop(_selection.INTEGRATION_STATE_KEY, None)
        item[_selection.LANE_KEY] = destination(str(item[_selection.LANE_KEY]))

    added_costs = _costs(added)
    existing_costs = _costs(existing)
    if derive:
        existing_costs.sort(key=lambda row: int(typing.cast(int, row.get(_selection.STAGE_KEY, 1))))
    costs = {str(row[_selection.LANE_KEY]): row for row in existing_costs}
    for row in added_costs:
        row[_selection.INTEGRATION_STATE_KEY] = _selection.NOT_INTEGRATED
        lane = destination(str(row[_selection.LANE_KEY]))
        row[_selection.LANE_KEY] = lane
        for key in (_selection.PRIOR_LANES_KEY, _selection.START_DEPENDENCIES_KEY):
            if key == _selection.PRIOR_LANES_KEY or key in row:
                row[key] = list(dict.fromkeys(destination(value) for value in typing.cast(list[str], row.get(key, []))))
        prior = costs.get(lane)
        if prior is None:
            costs[lane] = row
            continue
        prior[_selection.INTEGRATION_STATE_KEY] = _selection.NOT_INTEGRATED
        if not derive and prior.get(_selection.STAGE_KEY, 1) != row.get(_selection.STAGE_KEY, 1):
            raise ValueError(f"{lane}: 合流するレーンの段階が異なる。最終割当に合う入力へ直す")
        if not compact:
            for key, raw, coefficient in zip(
                _SECONDS.values(),
                (_selection.UNCORRECTED_IMPLEMENTATION_KEY, _selection.UNCORRECTED_INTEGRATION_KEY),
                coefficients,
                strict=True,
            ):
                if raw not in prior or raw not in row:
                    raise ValueError(f"{lane}: 合流する両行へ`{raw}`を記録する")
                prior[raw] = typing.cast(float, prior[raw]) + typing.cast(float, row[raw])
                prior[key] = typing.cast(float, prior[raw]) * coefficient
        rationale = "\n".join(
            dict.fromkeys(str(item[_selection.RATIONALE_KEY]) for item in (prior, row) if _selection.RATIONALE_KEY in item)
        )
        if rationale:
            prior[_selection.RATIONALE_KEY] = rationale
        for key in (_selection.PRIOR_LANES_KEY, _selection.START_DEPENDENCIES_KEY):
            if key in row:
                values = typing.cast(list[str], prior.get(key, [])) + typing.cast(list[str], row[key])
                prior[key] = list(dict.fromkeys(values))
    for lane, update in typing.cast(dict[str, dict[str, object]], cost_updates or {}).items():
        costs[lane].update(update)
    result: dict[str, object] = {
        _selection.DECISIONS_KEY: [*first, *second],
        _selection.lane_rows_key(existing): list(costs.values()),
    }
    if compact:
        for key in ("未割当", "公開待ち"):
            if waiting := added.get(key):
                result[key] = waiting
        key = _selection.OLDER_DEFERRALS_KEY
        reasons = typing.cast(dict[str, list[str]], existing.get(key, {}))
        for name, latest in typing.cast(dict[str, list[str]], added.get(key, {})).items():
            reasons.setdefault(name, []).extend(latest)
        if reasons:
            result[key] = reasons
    else:
        result.update({"続行できない理由": ["なし"], correction_key: correction})
    if not compact and correction_key in added:
        correction["参照した記録"] = list(
            dict.fromkeys(
                typing.cast(list[str], correction["参照した記録"])
                + typing.cast(list[str], additional_correction["参照した記録"])
            )
        )
        excluded = typing.cast(list[object], correction["除外した記録"])
        excluded.extend(
            record for record in typing.cast(list[object], additional_correction["除外した記録"]) if record not in excluded
        )
        for key in (_selection.SHARED_WAIT_SECONDS_KEY, _selection.SHARED_WAIT_BASIS_KEY):
            if key in additional_correction:
                correction[key] = additional_correction[key]
    record_key = selection_validation.EXCLUSION_RECORDS_KEY
    if record_key in existing or record_key in added:
        result[record_key] = [*typing.cast(_Rows, existing.get(record_key, [])), *typing.cast(_Rows, added.get(record_key, []))]
    if _selection.INITIAL_ALLOCATION_KEY in existing:
        result[_selection.INITIAL_ALLOCATION_KEY] = existing[_selection.INITIAL_ALLOCATION_KEY]
    result[_selection.ADDED_WIS_KEY] = [
        *typing.cast(list[str], existing.get(_selection.ADDED_WIS_KEY, [])),
        *(str(item[_selection.WI_KEY]) for item in second),
    ]
    if not compact:
        result[_selection.ADDITION_ALLOCATIONS_KEY] = [
            *typing.cast(list[dict[str, str]], existing.get(_selection.ADDITION_ALLOCATIONS_KEY, [])),
            selection_contract.unfinished_assignment(result),
        ]

    if _selection.SINGLE_STAGE_ESTIMATE_KEY in added:
        result[_selection.SINGLE_STAGE_ESTIMATE_KEY] = added[_selection.SINGLE_STAGE_ESTIMATE_KEY]
    if _selection.STAGED_ESTIMATE_KEY in added:
        result[_selection.STAGED_ESTIMATE_KEY] = added[_selection.STAGED_ESTIMATE_KEY]
    if _selection.TARGET_OVERRUN_COMPARISON_KEY in added:
        result[_selection.TARGET_OVERRUN_COMPARISON_KEY] = added[_selection.TARGET_OVERRUN_COMPARISON_KEY]
    if _selection.PROCESS_ESTIMATE_KEY in added:
        result[_selection.PROCESS_ESTIMATE_KEY] = added[_selection.PROCESS_ESTIMATE_KEY]

    if derive:
        derive_lane_order(result)
    return result
