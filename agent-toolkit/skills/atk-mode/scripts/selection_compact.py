from __future__ import annotations

import typing
from collections.abc import Collection, Mapping, Sequence

from agent_toolkit._atk.selection_validation import addition_exceeds_lane_bound, start_dependencies_error
from agent_toolkit._plan import selection as _selection
from agent_toolkit._plan.selection import lane_bound
from selection_contract import (
    check_urgent_candidates,
    check_urgent_order,
)

_LANE_NONE = "なし"
_STALENESS_KEY = "鮮度"


class MissingAllocations(ValueError):
    def __init__(self, candidates: list[dict[str, typing.Any]]) -> None:
        self.candidates = candidates
        super().__init__("、".join(f"{row['filename']}: 着手できる候補に割当がない" for row in candidates))


def partition_existing(existing: object) -> tuple[dict[str, str], set[str], set[str]]:
    integrated_lanes = _selection.integrated_lanes(existing)
    placed: dict[str, str] = {}
    integrated: set[str] = set()
    handed_off: set[str] = set()
    for item in typing.cast(list[dict[str, object]], _selection.decisions(existing) or []):
        name = str(item[_selection.WI_KEY])
        lane = str(item[_selection.LANE_KEY])
        observation = item.get(_selection.OBSERVATION_OWNER_KEY) == _selection.OBSERVATION_OWNER_MAIN
        if observation:
            handed_off.add(name)
        if _selection.wi_is_integrated(item, integrated_lanes):
            integrated.add(name)
        elif not observation and lane != _LANE_NONE:
            placed[name] = lane
    return placed, integrated, handed_off


def candidate_scope(
    prerequisites: dict[str, Sequence[str]],
    waiting: Collection[str],
    existing: object,
    names: set[str] | None = None,
) -> tuple[set[str], dict[str, str], set[str]]:
    placed, integrated, handed_off = partition_existing(existing)
    waiting_names = set(waiting)
    scope = (set(prerequisites) if names is None else prerequisites.keys() & names) - waiting_names - integrated - handed_off
    satisfied = integrated - waiting_names
    while names is not None or waiting_names:
        available = (scope | placed.keys() | satisfied) - waiting_names
        remaining = {name for name in scope if set(prerequisites[name]) <= available}
        if remaining == scope:
            break
        scope = remaining
    return scope, placed, satisfied


def compact_selection(
    judgments: object,
    candidates: list[dict[str, typing.Any]],
    existing: dict[str, object] | None = None,
    names: set[str] | None = None,
) -> tuple[dict[str, object], int]:
    if not isinstance(judgments, dict) or set(judgments) - {
        _selection.DECISIONS_KEY,
        _selection.LANE_ORDER_KEY,
        "公開待ち",
    }:
        raise ValueError("判断入力は選定・必要なレーン順序・公開待ちだけを指定する")
    source_items = _selection.decisions(judgments)
    if source_items is None:
        raise ValueError("判断入力の選定はWIごとの写像の列にする")
    facts = {row["filename"]: row for row in candidates}
    if len(facts) != len(candidates):
        raise ValueError("対象系統の候補に同じWIが複数ある")
    waiting = publication_waits(
        judgments.get("公開待ち", {}),
        {name: (row.get("depends_on", []), row.get("prerequisites", ())) for name, row in facts.items()},
    )
    scope, placed, satisfied = candidate_scope(
        {name: row.get("prerequisites", ()) for name, row in facts.items()}, waiting, existing, names
    )
    selected: dict[str, dict[str, typing.Any]] = {}
    seen: set[str] = set()
    errors: list[str] = []
    assignment_complete = True
    for index, item in enumerate(source_items, start=1):
        if not isinstance(item, dict):
            errors.append(f"選定{index}件目: 判断はWIごとの写像で指定する")
            assignment_complete = False
            continue
        name = item.get(_selection.WI_KEY)
        lane = item.get(_selection.LANE_KEY)
        label = name if isinstance(name, str) else f"{index}件目"
        if not isinstance(name, str) or name not in scope or name in placed or name in seen:
            errors.append(f"{label}: 候補範囲・レーン割当・重複を確認する")
            assignment_complete = False
        elif isinstance(lane, str):
            selected[name] = {**item, _STALENESS_KEY: facts[name]["staleness"]}
        if isinstance(name, str):
            seen.add(name)
        if not isinstance(lane, str):
            errors.append(f"{label}: レーン割当を文字列で指定する")
            assignment_complete = False
        if _STALENESS_KEY in item:
            errors.append(f"{label}: 鮮度は候補原本から得る")
    new_lanes = dict.fromkeys(
        str(item[_selection.LANE_KEY]) for item in selected.values() if item[_selection.LANE_KEY] != _LANE_NONE
    )
    by_lane, order_errors = _lane_order_rows(
        judgments.get(_selection.LANE_ORDER_KEY, []), new_lanes.keys() if assignment_complete else None
    )
    errors.extend(order_errors)
    try:
        check_urgent_candidates({name: facts[name] for name in scope})
    except ValueError as error:
        errors.append(str(error))
    if not assignment_complete:
        raise ValueError("\n".join(errors))
    allocation = placed | {name: str(item[_selection.LANE_KEY]) for name, item in selected.items()}
    unassigned: dict[str, list[str]] = {}
    missing_allocations: list[dict[str, typing.Any]] = []
    for name in sorted(scope):
        prerequisites = [prior for prior in facts[name].get("prerequisites", []) if prior not in satisfied]
        active_lanes = {placed[prior] for prior in prerequisites if prior in placed}
        missing = [prior for prior in prerequisites if prior not in allocation or allocation[prior] == _LANE_NONE]
        if name not in allocation:
            if len(active_lanes) > 1 or missing:
                unassigned[name] = prerequisites
                continue
            missing_allocations.append(facts[name])
            continue
        if name in placed:
            continue
        lane = allocation[name]
        if missing or any(allocation[prior] != lane for prior in prerequisites):
            errors.append(f"{name}: 未完の先行WI {prerequisites} と同じレーンの後ろへ置く")
    indexes = {name: index for index, name in enumerate(selected)}
    for name, position in indexes.items():
        if any(indexes.get(prior, -1) >= position for prior in facts[name].get("prerequisites", [])):
            errors.append(f"{name}: 先行WIより後ろへ置く")
    try:
        check_urgent_order(selected.values(), facts)
    except ValueError as error:
        errors.append(str(error))
    lanes = set(allocation.values()) - {_LANE_NONE}
    merge_targets = {
        str(item[_selection.LANE_KEY])
        for item in _selection.decisions(existing) or ()
        if isinstance(item, dict) and _selection.LANE_KEY in item
    }
    count = len(placed.keys() | scope)
    if addition_exceeds_lane_bound(lanes, merge_targets, count):
        errors.append(f"N={count}、上限B={lane_bound(count)}、実レーン数={len(lanes)}: レーン数が上限を超える")
    if errors:
        if missing_allocations:
            errors.append(str(MissingAllocations(missing_allocations)))
        raise ValueError("\n".join(errors))
    if missing_allocations:
        raise MissingAllocations(missing_allocations)
    generated: dict[str, object] = {
        _selection.DECISIONS_KEY: list(selected.values()),
        _selection.LANE_ORDER_KEY: [by_lane.get(lane, {_selection.LANE_KEY: lane}) for lane in new_lanes],
    }
    if unassigned:
        generated["未割当"] = unassigned
    if waiting:
        generated["公開待ち"] = waiting
    return generated, count


def _lane_order_rows(orders: object, known_lanes: Collection[str] | None) -> tuple[dict[str, dict[str, object]], list[str]]:
    if not isinstance(orders, list):
        return {}, ["レーン順序は列で指定する"]
    by_lane: dict[str, dict[str, object]] = {}
    errors: list[str] = []
    for index, row in enumerate(orders, start=1):
        if (
            not isinstance(row, dict)
            or set(row) - {_selection.LANE_KEY, _selection.START_DEPENDENCIES_KEY}
            or not isinstance(lane := row.get(_selection.LANE_KEY), str)
        ):
            errors.append(f"レーン順序{index}件目: 割当のレーンと着手前に必要なレーンだけを指定する")
            continue
        if error := start_dependencies_error(row.get(_selection.START_DEPENDENCIES_KEY, []), lane):
            errors.append(error)
        if known_lanes is not None and lane not in known_lanes:
            errors.append(f"レーン順序{index}件目: 割当のレーンと着手前に必要なレーンだけを指定する")
        elif lane in by_lane:
            errors.append(f"レーン順序のレーンが重複している: {lane}")
        else:
            by_lane[lane] = row
    return by_lane, errors


def publication_waits(waiting: object, dependencies: Mapping[str, tuple[object, Sequence[str]]]) -> dict[str, list[str]]:
    if not isinstance(waiting, dict):
        raise ValueError("公開待ちは後続WIから未成立の先行WI一覧への写像で指定する")
    for name, prerequisites in waiting.items():
        actual = dependencies.get(name)
        if actual is not None:
            declared, internal = actual
            if not isinstance(declared, list) or not all(isinstance(prior, str) for prior in declared):
                raise ValueError(f"{name}: 元WIのdepends_onをファイル名のリストへ直す")
            known = set(declared or internal)
        else:
            known = set()
        if (
            actual is None
            or not isinstance(prerequisites, list)
            or not prerequisites
            or not all(isinstance(prior, str) for prior in prerequisites)
            or not set(prerequisites) <= known
        ):
            raise ValueError(f"{name}: 公開待ちには元WIの未成立の依存先だけを指定する")
    return waiting
