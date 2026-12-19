from __future__ import annotations

import graphlib
import typing

from agent_toolkit._agents_server import admission as _admission
from agent_toolkit._atk import selection_validation
from agent_toolkit._plan import selection as _selection
from agent_toolkit._plan import selection_estimate as _estimate
from check_selection_common import (
    _IMPLEMENTATION_SECONDS_KEY,
    _INTEGRATION_SECONDS_KEY,
    _LANE_NONE,
    _LEGACY_SECONDS_KEYS,
    Violation,
    _string_list,
)

_NEXT_CORRECTION = (
    "最上位の`見込みの補正`へ実装係数・統合係数・共有待ち秒数・参照した記録・除外した記録を、"
    "各行へ`補正前の実装秒数`・`補正前の統合秒数`を書き、実装秒数・統合秒数を"
    "補正前の値×対応する工程の係数の1秒以内へそろえる。係数が1以外なら参照した記録を1件以上挙げる"
)


_NEXT_SHARED_WAIT = (
    "`見込みの補正`の`共有待ちの算定`を、過去の実行記録から測った値なら`実測`と参照した記録へ、"
    "測っていない値なら`推定`と、共有実行枠・統合の順番の待ちを見積もった0より大きい秒数へ直し、根拠をレーンの`根拠`へ書く"
)


_NEXT_TARGET_OVERRUN = (
    "全対象と必要品質・レーン数の上限を保ち、依存経路・先行レビュー・検証の集約を組み直す。"
    "資源・サービス制限・費用比較に基づく同時数と全工程の根拠を直して再検査する。"
    "項目を外さず、品質工程の省略や次回送りで目標内にしない。組み直しの判断は30分ごとの進捗点検でも続ける"
)

_NEXT_PROCESS_ESTIMATE = (
    "`全工程の見込み`へ選定・内部群の実装/レビュー・共有実行枠の検証・統合・公開・後始末・報告と"
    "依存、資源/サービス上限と費用比較、秒数の算定・参照元・未確認前提を記録する。"
    "保存済み旧選定を読むだけなら更新を伴わない`--history`を使う"
)


def _check_estimate_records(
    selection: dict[str, object],
    costs: list[dict[str, object]],
    target_seconds: float | None = None,
    *,
    validate_execution: bool = True,
) -> list[Violation]:
    errors: list[Violation] = []
    costs = [dict(row) for row in costs]
    for row in costs:
        for legacy, current in _LEGACY_SECONDS_KEYS.items():
            if current not in row and legacy in row:
                row[current] = row[legacy]
    correction = selection.get(_selection.ESTIMATE_CORRECTION_KEY)
    if not isinstance(correction, dict):
        return [*errors, Violation(f"`{_selection.ESTIMATE_CORRECTION_KEY}`がない", next_action=_NEXT_CORRECTION)]
    coefficients = _selection.correction_coefficients(typing.cast(_selection.Correction, correction))
    if any(value != 1 for value in coefficients) and not correction["参照した記録"]:
        errors.append(Violation("係数が1以外の`見込みの補正`に参照した記録がない", next_action=_NEXT_CORRECTION))
    for row in costs:
        for (corrected, raw), coefficient in zip(
            (
                (_IMPLEMENTATION_SECONDS_KEY, _selection.UNCORRECTED_IMPLEMENTATION_KEY),
                (_INTEGRATION_SECONDS_KEY, _selection.UNCORRECTED_INTEGRATION_KEY),
            ),
            coefficients,
            strict=True,
        ):
            if raw not in row or abs(typing.cast(float, row[corrected]) - typing.cast(float, row[raw]) * coefficient) > 1:
                errors.append(
                    Violation(
                        f"{row[_selection.LANE_KEY]}: `{raw}`の欠落または`{corrected}`と補正の積の不一致: "
                        f"補正前={row.get(raw)!r}、係数={coefficient}、補正後={row[corrected]}",
                        next_action=_NEXT_CORRECTION,
                    )
                )
    if (
        _selection.PROCESS_ESTIMATE_KEY not in selection
        and _selection.SHARED_WAIT_SECONDS_KEY in correction
        and not selection_validation.is_non_negative_number(
            _completion_estimate(costs, typing.cast(float, correction[_selection.SHARED_WAIT_SECONDS_KEY]))
        )
    ):
        errors.append(Violation("全体の完了見込み秒数が有限数ではない", next_action=_NEXT_CORRECTION))
    basis = correction.get(_selection.SHARED_WAIT_BASIS_KEY)
    wait = typing.cast(float, correction.get(_selection.SHARED_WAIT_SECONDS_KEY, 0))
    if basis == _selection.SHARED_WAIT_ESTIMATED and wait == 0:
        errors.append(Violation("未計測の共有待ちを0秒と推定している", next_action=_NEXT_SHARED_WAIT))
    if basis == _selection.SHARED_WAIT_MEASURED and not correction["参照した記録"]:
        errors.append(Violation("実測とした共有待ちに参照した記録がない", next_action=_NEXT_SHARED_WAIT))
    if validate_execution:
        errors.extend(_check_process_estimate(selection, costs, target_seconds))
    return errors


_UNCONFIRMED_ISSUE = "秒数・算定または前提が未確認"


def _process_estimate_findings(
    selection: dict[str, object], costs: list[dict[str, object]], target_seconds: float | None
) -> tuple[list[Violation], list[str]]:
    plan = selection.get(_selection.PROCESS_ESTIMATE_KEY)
    if plan is None:
        if target_seconds is None:
            return [], []
        return [], [f"全工程の見込みが無く、目標との差は未計測。{_NEXT_PROCESS_ESTIMATE}"]
    assignments = {
        str(item[_selection.WI_KEY]): str(item[_selection.LANE_KEY])
        for item in typing.cast(list[dict[str, object]], _selection.decisions(selection))
        if item[_selection.LANE_KEY] != _LANE_NONE
    }
    prior = {str(row[_selection.LANE_KEY]): typing.cast(list[str], row.get(_selection.PRIOR_LANES_KEY, [])) for row in costs}
    result = _estimate.forecast(plan, assignments, prior, machine_limit=_admission.configured_limit().value)
    errors: list[Violation] = []
    warnings: list[str] = []
    for issue in result.issues:
        if _UNCONFIRMED_ISSUE in issue:
            warnings.append(f"全工程の見込みに未確認の前提が残る: {issue}。{_NEXT_PROCESS_ESTIMATE}")
        else:
            errors.append(Violation(f"全工程の見込みは未成立: {issue}", next_action=_NEXT_PROCESS_ESTIMATE))
    if target_seconds is not None and result.normal_seconds is not None and result.normal_seconds > target_seconds:
        warnings.append(
            f"通常対象の完了見込み秒数{result.normal_seconds:g}が目標所要秒数{target_seconds:g}を超える"
            f"（差 {result.normal_seconds - target_seconds:g}、全件の壁時計見込み{result.total_seconds:g}）。"
            f"{_NEXT_TARGET_OVERRUN}"
        )
    return errors, warnings


def _check_process_estimate(
    selection: dict[str, object], costs: list[dict[str, object]], target_seconds: float | None
) -> list[Violation]:
    return _process_estimate_findings(selection, costs, target_seconds)[0]


def process_estimate_warnings(
    selection: dict[str, object], costs: list[dict[str, object]], target_seconds: float | None
) -> list[str]:
    return _process_estimate_findings(selection, costs, target_seconds)[1]


def _completion_estimate(costs: list[dict[str, object]], shared_wait: float) -> float:
    stages: dict[int, tuple[float, float]] = {}
    for row in costs:
        stage = typing.cast(int, row.get(_selection.STAGE_KEY, 1))
        longest, integration = stages.get(stage, (0, 0))
        seconds = [typing.cast(float, row.get(key, row.get(legacy))) for legacy, key in _LEGACY_SECONDS_KEYS.items()]
        stages[stage] = max(longest, seconds[0]), integration + seconds[1]
    return sum(longest + integration for longest, integration in stages.values()) + shared_wait


def derives_lane_order(selection: dict[str, object]) -> bool:
    return all(
        isinstance(row, dict) and _selection.STAGE_KEY not in row and _selection.PRIOR_LANES_KEY not in row
        for row in _selection.lane_costs(selection) or []
    )


def unknown_start_dependencies(lane: str, prior: set[str], known: set[str]) -> str | None:
    unknown = sorted(prior - known)
    return f"{lane}: 開始依存が選定にない: {unknown}" if unknown else None


def derive_lane_order(selection: dict[str, object]) -> None:
    costs = typing.cast(list[dict[str, object]], _selection.lane_costs(selection) or [])
    rows = {str(row[_selection.LANE_KEY]): row for row in costs}
    order = {lane: index for index, lane in enumerate(rows)}
    integrated = _selection.integrated_lanes(selection)
    items = typing.cast(list[dict[str, object]], _selection.decisions(selection) or [])
    work = {
        lane: {str(item[_selection.WI_KEY]) for item in _selection.lane_remaining_wis(items, lane, integrated)} for lane in rows
    }
    known = rows.keys() | _selection.transfer_source_lanes(items)
    dependencies = {lane: set(_string_list(row, _selection.START_DEPENDENCIES_KEY)) for lane, row in rows.items() if work[lane]}
    errors: list[str] = []
    active: dict[str, set[str]] = {}
    for lane, prior in dependencies.items():
        if error := unknown_start_dependencies(lane, prior, known):
            errors.append(error)
        blockers = active.setdefault(lane, set())
        available = sorted(prior & known)
        try:
            blockers.update(
                blocker
                for blocker in _selection.start_dependency_lanes(selection, lane, work[lane], available)
                if work.get(blocker)
            )
        except ValueError:
            pass
        else:
            continue
        for predecessor in available:
            try:
                blockers.update(
                    blocker
                    for blocker in _selection.start_dependency_lanes(selection, lane, work[lane], [predecessor])
                    if work.get(blocker)
                )
            except ValueError as error:
                errors.append(str(error))
    try:
        sorted_lanes = list(graphlib.TopologicalSorter(active).static_order())
    except graphlib.CycleError as error:
        errors.append(f"開始依存の統合順が循環する: {error.args[1]}")
        raise ValueError("\n".join(errors)) from error
    if errors:
        raise ValueError("\n".join(errors))
    stages: dict[str, int] = {}
    for lane in sorted_lanes:
        stages[lane] = 1 + max((stages[prior] for prior in active[lane]), default=0)
        rows[lane][_selection.STAGE_KEY] = stages[lane]
        rows[lane][_selection.PRIOR_LANES_KEY] = sorted(
            dependencies[lane], key=lambda prior: (order.get(prior, len(order)), prior)
        )
    selection.pop("lane_costs", None)
    selection[_selection.lane_rows_key(selection)] = costs
