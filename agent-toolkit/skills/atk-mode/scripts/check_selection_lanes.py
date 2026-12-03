from __future__ import annotations

import collections.abc
import graphlib
import os
import pathlib
import typing

import selection_contract
from agent_toolkit._agents_server import admission as _admission
from agent_toolkit._plan import locations
from agent_toolkit._plan import selection as _selection
from agent_toolkit._plan import selection_estimate as _estimate
from agent_toolkit._plan.structure import parse_plan_metadata
from agent_toolkit._plan.structure.parsing import is_awi_plan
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


_NEXT_RESUME_PLAN = "同じ再開計画を指す項目を同じレーンへまとめる"

_NEXT_RESUME_PATH = "再開する処理対象WI一覧の絶対パスと対象WIを確かめる"


_NEXT_STAGE_SEQUENCE = "`レーンの所要時間`の`段階`を1から欠番なく連続する値へ直す"


_NEXT_PRIOR_MISSING = "段階2以上のレーンの`先行レーン`へ、先に統合する前段のレーンを挙げる"


_NEXT_PRIOR_INVALID = "`先行レーン`を、選定に存在し自レーンより前の段階にあるレーンへ直す"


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
    coefficients = _selection.correction_coefficients(correction)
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
        and not selection_contract.is_non_negative_number(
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


def _resume_plan_reference(value: object) -> tuple[str, pathlib.Path | None] | None:
    candidate = _selection.resume_plan_path(value)
    if candidate is None:
        return None
    notes = locations.private_notes_root().absolute()
    path = pathlib.Path(candidate).expanduser()
    if not path.is_absolute():
        if pathlib.PureWindowsPath(candidate).is_absolute() or pathlib.PurePosixPath(candidate).is_absolute():
            return candidate, None
        path = notes.joinpath(*locations.relative_resume_plan_path(candidate).parts)

    roots = tuple(
        root
        for directory in locations.PLAN_DIRECTORIES
        for root in (locations.working_plans_root().absolute().with_name(directory), notes / directory)
    )
    if not any(path.is_relative_to(root) for root in roots):
        return str(path), None
    directory, relative_path, saved = locations.locate_plan_input(path, private_notes=notes)
    if saved:
        return os.path.normcase(f"{directory}/{relative_path.as_posix()}"), path
    if path.is_file():
        portable = locations.to_portable_plan_file(path, private_notes=notes)
        return os.path.normcase(portable.removeprefix(locations.PORTABLE_PLAN_PREFIX)), path
    return os.path.normcase(str(path)), path


def _resume_plan_id(value: object) -> str | None:
    reference = _resume_plan_reference(value)
    return reference[0] if reference is not None else None


def _check_resume_plan_lanes(items: list[dict[str, object]]) -> list[Violation]:
    assigned: dict[str, tuple[str, str]] = {}
    errors: list[Violation] = []
    for item in items:
        lane = item.get(_selection.LANE_KEY)
        if not isinstance(lane, str) or lane == _LANE_NONE:
            continue
        awi = str(item[_selection.WI_KEY])
        try:
            reference = _resume_plan_reference(item.get("再開位置"))
        except (OSError, ValueError) as error:
            errors.append(Violation(f"再開位置が不正です: {awi}: {error}", next_action=_NEXT_RESUME_PATH))
            continue
        if reference is None:
            continue
        plan, path = reference
        if path is not None:
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as error:
                errors.append(Violation(f"再開位置の記録を読めない: {path}: {error}", next_action=_NEXT_RESUME_PATH))
            else:
                if is_awi_plan(text):
                    metadata, _errors = parse_plan_metadata(text)
                    if metadata is None or awi not in {name for name, _summary in metadata.related_wi}:
                        errors.append(Violation(f"再開位置の記録の関連WIにない: {path}: {awi}", next_action=_NEXT_RESUME_PATH))
        previous = assigned.setdefault(plan, (awi, lane))
        if previous[1] != lane:
            errors.append(
                Violation(
                    f"同じ再開計画を別レーンへ割り当てている: {plan}: {previous[0]}（{previous[1]}）と{awi}（{lane}）",
                    next_action=_NEXT_RESUME_PLAN,
                )
            )
    return errors


def _check_lane_stages(
    selection: dict[str, object], items: collections.abc.Sequence[object], costs: collections.abc.Sequence[object]
) -> list[Violation]:
    lanes = {
        item[_selection.LANE_KEY]
        for item in items
        if isinstance(item, dict) and isinstance(item.get(_selection.LANE_KEY), str) and item[_selection.LANE_KEY] != _LANE_NONE
    }
    rows: dict[str, tuple[int, list[str]]] = {}
    integrated = _selection.integrated_lanes(selection)
    decisions = [item for item in items if isinstance(item, dict)]
    sources = _selection.transfer_source_lanes(decisions)
    work = {
        str(lane): {str(item[_selection.WI_KEY]) for item in _selection.lane_remaining_wis(decisions, lane, integrated)}
        for lane in lanes
    }
    errors: list[Violation] = []
    for row in costs:
        if not isinstance(row, dict) or not isinstance(row.get(_selection.LANE_KEY), str):
            continue
        lane = row[_selection.LANE_KEY]
        rows[lane] = (
            typing.cast(int, row.get(_selection.STAGE_KEY, 1)),
            typing.cast(list[str], row.get(_selection.PRIOR_LANES_KEY, [])),
        )
    last_pending_stage = max((stage for lane, (stage, _) in rows.items() if work.get(lane)), default=0)
    # 元配分の完了した前段は残し、完了済みの後段だけを新たな待機条件から外す。
    ordered_stages = sorted({stage for stage, _ in rows.values() if stage <= last_pending_stage})
    for expected, stage in enumerate(ordered_stages, start=1):
        if stage != expected:
            errors.append(Violation(f"段階が1から連続しない: 段階{expected}がない", next_action=_NEXT_STAGE_SEQUENCE))
            break
    for lane, (stage, prior) in rows.items():
        if work.get(lane) and stage > 1 and not prior:
            errors.append(Violation(f"{lane}: 段階{stage}の後段に先行レーンがない", next_action=_NEXT_PRIOR_MISSING))
        for predecessor in prior:
            if (predecessor not in lanes or predecessor not in rows) and predecessor not in sources:
                errors.append(
                    Violation(
                        f"{lane}: 先行レーン{predecessor}が選定に無いか、前の段階のレーンではない",
                        next_action=_NEXT_PRIOR_INVALID,
                    )
                )
        if work.get(lane):
            try:
                dependencies = _selection.start_dependency_lanes(selection, lane, work[lane], prior)
            except ValueError as error:
                errors.append(Violation(str(error), next_action=_NEXT_PRIOR_INVALID))
            else:
                for predecessor in dependencies:
                    if work.get(predecessor) and rows.get(predecessor, (0, []))[0] >= stage:
                        errors.append(
                            Violation(
                                f"{lane}: 先行レーン{predecessor}が前の段階のレーンではない", next_action=_NEXT_PRIOR_INVALID
                            )
                        )
    return errors


def derives_lane_order(selection: dict[str, object]) -> bool:
    return all(
        isinstance(row, dict) and _selection.STAGE_KEY not in row and _selection.PRIOR_LANES_KEY not in row
        for row in _selection.lane_costs(selection) or []
    )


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
    for lane, prior in dependencies.items():
        if unknown := prior - known:
            raise ValueError(f"{lane}: 開始依存が選定にない: {sorted(unknown)}")
    active = {
        lane: {
            blocker
            for blocker in _selection.start_dependency_lanes(selection, lane, work[lane], sorted(prior))
            if work.get(blocker)
        }
        for lane, prior in dependencies.items()
    }
    try:
        sorted_lanes = list(graphlib.TopologicalSorter(active).static_order())
    except graphlib.CycleError as error:
        raise ValueError(f"開始依存の統合順が循環する: {error.args[1]}") from error
    stages: dict[str, int] = {}
    for lane in sorted_lanes:
        stages[lane] = 1 + max((stages[prior] for prior in active[lane]), default=0)
        rows[lane][_selection.STAGE_KEY] = stages[lane]
        rows[lane][_selection.PRIOR_LANES_KEY] = sorted(
            dependencies[lane], key=lambda prior: (order.get(prior, len(order)), prior)
        )
    selection.pop("lane_costs", None)
    selection[_selection.lane_rows_key(selection)] = costs
