from __future__ import annotations

import typing
from collections.abc import Collection, Mapping, Sequence
from functools import partial

from agent_toolkit._atk.selection_validation import (
    addition_exceeds_lane_bound,
    decision_metadata_errors,
    is_string_list,
    start_dependencies_error,
)
from agent_toolkit._plan import selection as _selection
from agent_toolkit._plan.selection import lane_bound
from check_selection_lanes import derive_lane_order, unknown_start_dependencies
from selection_check_inputs import Call, CheckRun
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


def _error_if(condition: bool, message: str) -> str | None:
    return message if condition else None


def _grouped_checks(keys: Collection[str]) -> dict[str, list[Call]]:
    return {key: [] for key in keys}


def _row_checks(source: list[object] | None, keys: Collection[str], field: str) -> dict[str, list[Call]]:
    calls = _grouped_checks(keys)
    if source is None:
        for jobs in calls.values():
            jobs.append(Call(lambda: None, (field,)))
    return calls


def _wi_checks(
    source: list[object] | None, scope: set[str] | None, placed: Mapping[str, str]
) -> tuple[dict[str, list[Call]], list[dict[str, object]], bool]:
    keys = ("wi-row", "wi-name", "wi-assignment", "wi-freshness", "wi-unknown", "wi-metadata", "wi-scope")
    checks = _row_checks(source, keys, "選定の列")
    readable: list[dict[str, object]] = []
    complete = source is not None
    seen: set[str] = set()
    for index, raw in enumerate(source or (), start=1):
        item = raw if isinstance(raw, dict) else {}
        missing = () if isinstance(raw, dict) else ("選定の行",)
        name = item.get(_selection.WI_KEY)
        lane = item.get(_selection.LANE_KEY)
        label = name if isinstance(name, str) else f"{index}件目"
        keys_and_values = {key: val for key, val in item.items() if key != _STALENESS_KEY}

        def metadata(row=keys_and_values, subject=label) -> list[str]:
            errors, models = decision_metadata_errors(row, subject)
            return [message for message in errors if ": 未知の欄: " not in message] + models

        def unknown(row=keys_and_values, subject=label) -> list[str]:
            errors, _ = decision_metadata_errors(row, subject)
            return [message for message in errors if ": 未知の欄: " in message]

        identity_error = f"{label}: 候補範囲・レーン割当・重複を確認する"
        unavailable = (
            *missing,
            *(("WI名",) if not isinstance(name, str) else ()),
            *(("候補原本と公開待ち",) if scope is None else ()),
        )
        checks["wi-row"].append(Call(partial(_error_if, bool(missing), f"選定{index}件目: 判断はWIごとの写像で指定する")))
        checks["wi-name"].append(
            Call(partial(_error_if, not isinstance(name, str) or name in seen, identity_error), missing, label)
        )
        checks["wi-assignment"].append(
            Call(partial(_error_if, not isinstance(lane, str), f"{label}: レーン割当を文字列で指定する"), missing, label)
        )
        checks["wi-freshness"].append(
            Call(partial(_error_if, _STALENESS_KEY in item, f"{label}: 鮮度は候補原本から得る"), missing, label)
        )
        checks["wi-unknown"].append(Call(unknown, missing, label))
        checks["wi-metadata"].append(Call(metadata, missing, label))
        checks["wi-scope"].append(
            Call(
                partial(
                    _error_if,
                    scope is not None and isinstance(name, str) and (name not in scope or name in placed),
                    identity_error,
                ),
                unavailable,
                label,
            )
        )
        if isinstance(name, str):
            seen.add(name)
        if isinstance(name, str) and isinstance(lane, str):
            readable.append(item)
        else:
            complete = False
    return checks, readable, complete


def _order_checks(
    source: object, known_lanes: set[str] | None, references: set[str] | None
) -> tuple[dict[str, list[Call]], dict[str, dict[str, object]], bool]:
    keys = ("order-row", "order-unknown", "order-lane", "order-deps", "order-self", "order-assignment", "order-missing")
    orders = source if isinstance(source, list) else None
    checks = _row_checks(orders, keys, "レーン順序の列")
    by_lane: dict[str, dict[str, object]] = {}
    complete = orders is not None
    for index, raw in enumerate(orders or (), start=1):
        row = raw if isinstance(raw, dict) else {}
        missing = () if isinstance(raw, dict) else ("レーン順序の行",)
        label = f"レーン順序{index}件目"
        lane = row.get(_selection.LANE_KEY)
        start = row.get(_selection.START_DEPENDENCIES_KEY, [])
        subject = lane if isinstance(lane, str) else label
        no_lane = () if isinstance(lane, str) else ("順序行のレーン",)
        no_start = () if is_string_list(start) else ("開始依存の文字列列",)
        deps = set(start) if is_string_list(start) else set()
        unknown = sorted(map(str, set(row) - {_selection.LANE_KEY, _selection.START_DEPENDENCIES_KEY}))
        lane_error = f"{label}: レーンを文字列で指定する" if no_lane else f"レーン順序のレーンが重複している: {lane}"
        checks["order-row"].append(
            Call(partial(_error_if, bool(missing), f"{label}: レーンと着手前に必要なレーンの写像で指定する"))
        )
        checks["order-unknown"].append(
            Call(partial(_error_if, bool(unknown), f"{label}: 未知欄: {'、'.join(unknown)}"), missing, label)
        )
        checks["order-lane"].append(Call(partial(_error_if, bool(no_lane) or lane in by_lane, lane_error), missing, label))
        checks["order-deps"].append(Call(partial(start_dependencies_error, start, subject), missing, subject))
        checks["order-self"].append(
            Call(
                partial(_error_if, isinstance(lane, str) and lane in deps, f"{lane}: 自身を先行レーンには指定できない"),
                (*missing, *no_lane, *no_start),
                subject,
            )
        )
        checks["order-assignment"].append(
            Call(
                partial(
                    _error_if,
                    known_lanes is not None and isinstance(lane, str) and lane not in known_lanes,
                    f"{label}: 割当のレーンを指定する: {lane}",
                ),
                (*missing, *no_lane, *(("割当レーン",) if known_lanes is None else ())),
                label,
            )
        )
        checks["order-missing"].append(
            Call(
                partial(unknown_start_dependencies, subject, deps, references or set()),
                (*missing, *no_start, *(("既存・追加・移管元のレーン",) if deps and references is None else ())),
                subject,
            )
        )
        if no_lane or no_start:
            complete = False
        if isinstance(lane, str):
            by_lane.setdefault(lane, row)
    return checks, by_lane, complete


def _allocation_checks(
    scope: set[str],
    placed: Mapping[str, str],
    satisfied: set[str],
    selected: Mapping[str, dict[str, typing.Any]],
    facts: Mapping[str, dict[str, typing.Any]],
) -> tuple[list[str], dict[str, list[str]], list[dict[str, typing.Any]]]:
    allocation = dict(placed) | {name: str(item[_selection.LANE_KEY]) for name, item in selected.items()}
    indexes = {name: index for index, name in enumerate(selected)}
    errors: list[str] = []
    unassigned: dict[str, list[str]] = {}
    uncovered: list[dict[str, typing.Any]] = []
    for name in sorted(scope):
        prerequisites = [prior for prior in facts[name].get("prerequisites", []) if prior not in satisfied]
        active_lanes = {placed[prior] for prior in prerequisites if prior in placed}
        missing = [prior for prior in prerequisites if allocation.get(prior, _LANE_NONE) == _LANE_NONE]
        if name not in allocation:
            if len(active_lanes) > 1 or missing:
                unassigned[name] = prerequisites
            else:
                uncovered.append(facts[name])
        elif name not in placed:
            if missing or any(allocation[prior] != allocation[name] for prior in prerequisites):
                errors.append(f"{name}: 未完の先行WI {prerequisites} と同じレーンの後ろへ置く")
            if any(indexes.get(prior, -1) >= indexes[name] for prior in facts[name].get("prerequisites", [])):
                errors.append(f"{name}: 先行WIより後ろへ置く")
    return errors, unassigned, uncovered


def _bound_error(lanes: set[str], merge_targets: set[str], count: int) -> str | None:
    return _error_if(
        addition_exceeds_lane_bound(lanes, merge_targets, count),
        f"N={count}、上限B={lane_bound(count)}、実レーン数={len(lanes)}: レーン数が上限を超える",
    )


def _scope_diagnostics(
    selected: dict[str, dict[str, typing.Any]],
    scope: set[str] | None,
    placed: dict[str, str],
    satisfied: set[str],
    facts: dict[str, dict[str, typing.Any]],
    prior_items: list[dict[str, object]],
    complete: bool,
) -> tuple[dict[str, list[Call]], dict[str, list[str]], list[dict[str, typing.Any]], int]:
    evaluation: tuple[list[str], dict[str, list[str]], list[dict[str, typing.Any]]] | None = None

    def allocations() -> tuple[list[str], dict[str, list[str]], list[dict[str, typing.Any]]]:
        nonlocal evaluation
        if evaluation is None:
            evaluation = _allocation_checks(scope or set(), placed, satisfied, selected, facts)
        return evaluation

    uncovered: list[dict[str, typing.Any]] = []
    unassigned: dict[str, list[str]] = {}

    def coverage() -> str | None:
        _, waiting, missing = allocations()
        uncovered.extend(missing)
        unassigned.update(waiting)
        return str(MissingAllocations(missing)) if missing else None

    lanes = (set(placed.values()) | {str(item[_selection.LANE_KEY]) for item in selected.values()}) - {_LANE_NONE}
    merge_targets = {str(item[_selection.LANE_KEY]) for item in prior_items}
    count = len(placed.keys() | (scope or set()))
    no_scope = ("候補原本と公開待ち",) if scope is None else ()
    no_assignment = (*no_scope, *(("WI名と割当",) if not complete else ()))
    calls = {
        "urgent-facts": [Call(partial(check_urgent_candidates, {name: facts[name] for name in scope or ()}), no_scope)],
        "wi-prerequisites": [Call(lambda: allocations()[0], no_assignment)],
        "wi-urgent": [Call(partial(check_urgent_order, selected.values(), facts), no_assignment)],
        "wi-bound": [Call(partial(_bound_error, lanes, merge_targets, count), no_assignment)],
        "wi-coverage": [Call(coverage, no_assignment)],
    }
    return calls, unassigned, uncovered, count


def compact_selection(
    judgments: object,
    candidates: list[dict[str, typing.Any]],
    existing: dict[str, object] | None = None,
    names: set[str] | None = None,
) -> tuple[dict[str, object], int]:
    run = CheckRun()
    facts: dict[str, dict[str, typing.Any]] = {}
    for row in candidates:
        facts.setdefault(row["filename"], row)
    unique = len(facts) == len(candidates)
    document = judgments if isinstance(judgments, dict) else {}
    no_document = () if isinstance(judgments, dict) else ("判断入力の写像",)
    items = _selection.decisions(judgments)
    orders = document.get(_selection.LANE_ORDER_KEY, [])
    waiting = document.get("公開待ち", {})
    fields = {_selection.DECISIONS_KEY, _selection.LANE_ORDER_KEY, "公開待ち"}
    top = {
        "unknown-section": [
            Call(
                partial(
                    _error_if,
                    bool(no_document) or bool(set(document) - fields),
                    "判断入力は選定・必要なレーン順序・公開待ちだけを指定する",
                )
            )
        ],
        "selection-shape": [Call(partial(_error_if, items is None, "判断入力の選定はWIごとの写像の列にする"), no_document)],
        "order-shape": [Call(partial(_error_if, not isinstance(orders, list), "レーン順序は列で指定する"), no_document)],
        "candidate-uniqueness": [Call(partial(_error_if, not unique, "対象系統の候補に同じWIが複数ある"))],
    }
    deps = {name: (row.get("depends_on", []), row.get("prerequisites", ())) for name, row in facts.items()}
    wait_checks, readable_waits = _publication_input(waiting, deps, no_document)
    errors = run.evaluate({**top, **wait_checks})
    scope, placed, satisfied = (
        candidate_scope({name: row.get("prerequisites", ()) for name, row in facts.items()}, readable_waits, existing, names)
        if readable_waits is not None
        else (None, {}, set())
    )
    wi_checks, readable, complete = _wi_checks(items, scope, placed)
    selected: dict[str, dict[str, typing.Any]] = {}
    for item in readable:
        name = str(item[_selection.WI_KEY])
        if scope is not None and name in scope and name not in placed:
            selected.setdefault(name, {**item, _STALENESS_KEY: facts[name]["staleness"]})
    lane_values = [item.get(_selection.LANE_KEY) if isinstance(item, dict) else None for item in items or ()]
    named_lanes = (
        {str(lane) for lane in lane_values} - {_LANE_NONE}
        if items is not None and all(isinstance(lane, str) for lane in lane_values)
        else None
    )
    prior_items = typing.cast(list[dict[str, object]], _selection.decisions(existing) or [])
    prior_lanes = typing.cast(list[dict[str, object]], _selection.lane_costs(existing) or [])
    references = _reference_lanes(named_lanes, prior_lanes, prior_items + list(items or []))
    order_checks, by_lane, order_complete = _order_checks(orders if not no_document else None, named_lanes, references)
    checks, unassigned, uncovered, count = _scope_diagnostics(selected, scope, placed, satisfied, facts, prior_items, complete)
    graph_unavailable = []
    if (
        not complete
        or references is None
        or any(
            not isinstance(item.get(key, ""), str)
            for item in readable
            for key in (_selection.INTEGRATION_STATE_KEY, _selection.OBSERVATION_OWNER_KEY)
        )
    ):
        graph_unavailable.append("レーンの割当と状態・移管元")
    if not order_complete:
        graph_unavailable.append("開始依存の列と順序行のレーン")
    graph = Call(
        partial(_graph_errors, prior_items, prior_lanes, readable, list(by_lane.values()), existing), graph_unavailable
    )
    errors.extend(run.evaluate({**wi_checks, **order_checks, **checks, "order-graph": [graph]}))
    run.assert_complete()
    if errors:
        if uncovered and errors == [str(MissingAllocations(uncovered))]:
            raise MissingAllocations(uncovered)
        raise ValueError("\n".join(dict.fromkeys(errors)))
    new_lanes = dict.fromkeys(
        str(item[_selection.LANE_KEY]) for item in selected.values() if item[_selection.LANE_KEY] != _LANE_NONE
    )
    generated: dict[str, object] = {
        _selection.DECISIONS_KEY: list(selected.values()),
        _selection.LANE_ORDER_KEY: [by_lane.get(lane, {_selection.LANE_KEY: lane}) for lane in new_lanes],
    }
    if unassigned:
        generated["未割当"] = unassigned
    if waiting:
        generated["公開待ち"] = waiting
    return generated, count


def _reference_lanes(
    new_lanes: set[str] | None, prior_lanes: Sequence[dict[str, object]], items: Sequence[object]
) -> set[str] | None:
    if new_lanes is None or any(
        not isinstance(item, dict) or not is_string_list(item.get(_selection.TRANSFERRED_FROM_KEY, [])) for item in items
    ):
        return None
    return (
        new_lanes
        | {str(row[_selection.LANE_KEY]) for row in prior_lanes}
        | _selection.transfer_source_lanes(typing.cast(list[dict[str, object]], items))
    )


def _graph_errors(
    prior_items: list[dict[str, object]],
    prior_lanes: Sequence[dict[str, object]],
    readable: list[dict[str, object]],
    order_rows: list[dict[str, object]],
    existing: dict[str, object] | None,
) -> list[str]:
    rows = {str(row[_selection.LANE_KEY]): dict(row) for row in prior_lanes}
    for item in readable:
        lane = str(item[_selection.LANE_KEY])
        if lane != _LANE_NONE:
            row = rows.setdefault(lane, {_selection.LANE_KEY: lane})
            row[_selection.INTEGRATION_STATE_KEY] = _selection.NOT_INTEGRATED
    for row in order_rows:
        lane = str(row[_selection.LANE_KEY])
        if lane not in rows:
            continue
        current = rows[lane]
        current[_selection.START_DEPENDENCIES_KEY] = list(
            dict.fromkeys(
                [
                    *typing.cast(list[str], current.get(_selection.START_DEPENDENCIES_KEY, [])),
                    *typing.cast(list[str], row.get(_selection.START_DEPENDENCIES_KEY, [])),
                ]
            )
        )
    preview = {
        **(existing or {}),
        _selection.DECISIONS_KEY: [*prior_items, *readable],
        _selection.LANE_ORDER_KEY: list(rows.values()),
    }
    try:
        derive_lane_order(preview)
    except ValueError as error:
        return str(error).splitlines()
    return []


def _publication_input(
    waiting: object, dependencies: Mapping[str, tuple[object, Sequence[str]]], unavailable: Collection[str] = ()
) -> tuple[dict[str, list[Call]], dict[str, list[str]] | None]:
    checks = _grouped_checks(("waiting-shape", "waiting-first", "waiting-second"))
    checks["waiting-shape"].append(
        Call(
            partial(_error_if, not isinstance(waiting, dict), "公開待ちは後続WIから未成立の先行WI一覧への写像で指定する"),
            unavailable,
        )
    )
    if not isinstance(waiting, dict) or unavailable:
        for key in ("waiting-first", "waiting-second"):
            checks[key].append(Call(lambda: None, ("公開待ちの写像",)))
        return checks, None
    effective: dict[str, list[str]] = {}
    complete = True
    for name, prerequisites in waiting.items():
        actual = dependencies.get(name) if isinstance(name, str) else None
        message = f"{name}: 公開待ちには元WIの未成立の依存先だけを指定する"
        declared, internal = actual if actual is not None else ([], ())
        source_readable = is_string_list(declared)
        pending = prerequisites if is_string_list(prerequisites) else None
        allowed = (declared or internal) if source_readable else ()
        errors = [message] if actual is None or not pending else []
        if not source_readable:
            errors.append(f"{name}: 元WIのdepends_onをファイル名のリストへ直す")
        checks["waiting-first"].append(Call(lambda messages=errors: messages, (), str(name)))
        missing = (
            *(("公開待ちの依存列",) if pending is None else ()),
            *(("候補原本の依存",) if not source_readable else ()),
        )
        invalid = pending is not None and not set(pending) <= set(allowed)
        checks["waiting-second"].append(Call(partial(_error_if, invalid, message), missing, str(name)))
        if actual is not None:
            if missing:
                complete = False
            elif recognized := [prior for prior in pending or () if prior in allowed]:
                effective[name] = recognized
    return checks, effective if complete else None


def publication_waits(waiting: object, dependencies: Mapping[str, tuple[object, Sequence[str]]]) -> dict[str, list[str]]:
    checks, _ = _publication_input(waiting, dependencies)
    errors = CheckRun().evaluate(checks)
    if errors:
        raise ValueError("\n".join(dict.fromkeys(errors)))
    return typing.cast(dict[str, list[str]], waiting)
