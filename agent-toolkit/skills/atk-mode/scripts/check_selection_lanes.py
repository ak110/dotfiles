from __future__ import annotations

import collections.abc
import graphlib
import itertools
import os
import pathlib
import re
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
    _is_integrated,
    _string_list,
)
from check_selection_paths import _covers

_OBSERVATION_PLAN_RE = re.compile(r"計画:\s*(.+?)）?\s*$")


_ABSOLUTE_PLAN_RE = re.compile(r"(?:^|(?<=\s))`?((?:/|[A-Za-z]:[/\\]|\\\\)[^`\r\n]+?\.md)(?=$|[`\s、。）])")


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


_NEXT_LANE_MODEL = "同じレーンの項目の`担当モデル`の`実装担当`を1つの値へそろえるか、指定の異なる項目を別のレーンへ割り当てる"


_NEXT_RESUME_PLAN = "同じ再開計画を指す項目を同じレーンへまとめる"

_NEXT_RESUME_PATH = "再開する処理対象WI一覧の絶対パスと対象WIを確かめる"


_NEXT_STAGE_SEQUENCE = "`レーンの所要時間`の`段階`を1から欠番なく連続する値へ直す"


_NEXT_PRIOR_MISSING = "段階2以上のレーンの`先行レーン`へ、先に統合する前段のレーンを挙げる"


_NEXT_PRIOR_INVALID = "`先行レーン`を、選定に存在し自レーンより前の段階にあるレーンへ直す"


_NEXT_OVERLAP_DUPLICATE = "`レーン間の重なり`の記録を共通パスごとに1件へ直す"


_NEXT_OVERLAP_SURPLUS = "`レーン間の重なり`の記録を、実際に`書込対象`を共有するレーンの組と共通パスへ直す"


_NEXT_OVERLAP_SAME_DEFINITION = "`判定`を`交わる`へ直すか、両レーンの定義を互いに独立した値へ直す"


_NEXT_OVERLAP_SAME_STAGE = "定義が交わる2つのレーンを同じレーンへまとめるか、`段階`と`先行レーン`で順に処理する"


_NEXT_OVERLAP_MISSING = "共通パスごとに双方の定義と判定を`レーン間の重なり`へ1件記録する"


_NEXT_OVERLAP_MISSING_MERGE = (
    "表示のレーン名は合流後の名前とする。括弧内の未判定の組ごとに、追加YAMLの`レーン間の重なり`へ、"
    "追加WIの側を追加YAMLのレーン名（仮名）、既存WIの側を既存のレーン名とし、括弧内の名前で共通パスと双方の定義と判定を記録する。"
    "既存の記録は合流前の既存WIどうしの組だけを判定済みとして扱う"
)


_NEXT_OVERLAP_MISSING_TRANSFER = (
    "移管で組が変わる共通パスは移管前の記録を除いている。括弧内の組を全て判定し、移管後のレーン名で共通パスと双方の定義と判定を1件に記録する。"
    "その記録を`--extend-write-targets`のYAMLの`レーン間の重なり`へ置き、同じ移管操作と組で再実行する"
)


def missing_overlap_reason(left: str, right: str, path: str) -> str:
    return f"{left}と{right}: 重複パスの記録不足: {path}"


_NEXT_PRIOR_UNFOUNDED = "`先行レーン`から、別段階の書込予定の重複とその連鎖に基づかないレーンを除く"


_NEXT_PRIOR_REQUIRED = "別段階の書込予定が重なる前段へ直接または推移的に到達するよう`先行レーン`を記録する"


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


def _check_lane_models(items: list[dict[str, object]]) -> list[Violation]:
    assigned: dict[str, tuple[str, str]] = {}
    errors: list[Violation] = []
    for item in items:
        models = typing.cast(dict[str, str], item.get(_selection.MODEL_TYPES_KEY, {}))
        lane = item.get(_selection.LANE_KEY)
        model = models.get("実装担当")
        if not isinstance(lane, str) or lane == _LANE_NONE or model is None:
            continue
        previous = assigned.setdefault(lane, (str(item[_selection.WI_KEY]), model))
        if previous[1] != model:
            errors.append(
                Violation(
                    f"{lane}: 実装担当のモデル指定が衝突: {previous[0]}={previous[1]}、{item[_selection.WI_KEY]}={model}",
                    next_action=_NEXT_LANE_MODEL,
                )
            )
    return errors


def _resume_plan_path(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip() or value.strip() in {_LANE_NONE, "計画なし"}:
        return None
    observation = _OBSERVATION_PLAN_RE.search(value) if value.startswith("反映後の観測だけが残る") else None
    candidate = observation.group(1).strip().strip("`") if observation is not None else None
    if candidate == "計画なし":
        return None
    if candidate is None:
        matched = _ABSOLUTE_PLAN_RE.search(value)
        candidate = matched.group(1) if matched is not None else None
    if candidate is None:
        return None
    return candidate


def _resume_plan_reference(value: object) -> tuple[str, pathlib.Path | None] | None:
    candidate = _resume_plan_path(value)
    if candidate is None:
        return None
    notes = locations.private_notes_root().absolute()
    path = pathlib.Path(candidate).expanduser()
    if not path.is_absolute():
        if pathlib.PureWindowsPath(candidate).is_absolute() or pathlib.PurePosixPath(candidate).is_absolute():
            return candidate, None
        portable = candidate.removeprefix(locations.PORTABLE_PLAN_PREFIX)
        relative = pathlib.PurePosixPath(portable.removeprefix("private-notes/"))
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError(f"再開位置の保存パスが不正です: {candidate}")
        if relative.parts[0] not in locations.PLAN_DIRECTORIES:
            relative = pathlib.PurePosixPath(locations.NEW_PLANS_DIRECTORY) / relative
        path = notes.joinpath(*relative.parts)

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


def _check_lane_stages(items: collections.abc.Sequence[object], costs: collections.abc.Sequence[object]) -> list[Violation]:
    lanes = {
        item[_selection.LANE_KEY]
        for item in items
        if isinstance(item, dict) and isinstance(item.get(_selection.LANE_KEY), str) and item[_selection.LANE_KEY] != _LANE_NONE
    }
    rows: dict[str, tuple[int, list[str]]] = {}
    integrated = _selection.integrated_lanes({_selection.LANE_COSTS_KEY: list(costs)})
    errors: list[Violation] = []
    for row in costs:
        if not isinstance(row, dict) or not isinstance(row.get(_selection.LANE_KEY), str):
            continue
        lane = row[_selection.LANE_KEY]
        rows[lane] = (
            typing.cast(int, row.get(_selection.STAGE_KEY, 1)),
            typing.cast(list[str], row.get(_selection.PRIOR_LANES_KEY, [])),
        )
    last_pending_stage = max((stage for lane, (stage, _) in rows.items() if lane not in integrated), default=0)
    # 元配分の完了した前段は残し、完了済みの後段だけを新たな待機条件から外す。
    ordered_stages = sorted({stage for stage, _ in rows.values() if stage <= last_pending_stage})
    for expected, stage in enumerate(ordered_stages, start=1):
        if stage != expected:
            errors.append(Violation(f"段階が1から連続しない: 段階{expected}がない", next_action=_NEXT_STAGE_SEQUENCE))
            break
    for lane, (stage, prior) in rows.items():
        if lane not in integrated and stage > 1 and not prior:
            errors.append(Violation(f"{lane}: 段階{stage}の後段に先行レーンがない", next_action=_NEXT_PRIOR_MISSING))
        for predecessor in prior:
            if (
                predecessor not in lanes
                or predecessor not in rows
                or (lane not in integrated and predecessor not in integrated and rows[predecessor][0] >= stage)
            ):
                errors.append(
                    Violation(
                        f"{lane}: 先行レーン{predecessor}が選定に無いか、前の段階のレーンではない",
                        next_action=_NEXT_PRIOR_INVALID,
                    )
                )
    return errors


def overlapping_pairs(
    items: collections.abc.Sequence[object],
) -> collections.abc.Iterator[tuple[dict[str, object], dict[str, object], tuple[str, str], set[str]]]:
    assigned = [
        item
        for item in items
        if isinstance(item, dict) and isinstance(item.get(_selection.LANE_KEY), str) and item[_selection.LANE_KEY] != _LANE_NONE
    ]
    for left, right in itertools.combinations(assigned, 2):
        low, high = sorted((str(left[_selection.LANE_KEY]), str(right[_selection.LANE_KEY])))
        if low == high:
            continue
        overlaps = {
            second if _covers(first, second) else first
            for first in _string_list(left, _selection.WRITE_FILES_KEY)
            for second in _string_list(right, _selection.WRITE_FILES_KEY)
            if _covers(first, second) or _covers(second, first)
        }
        if overlaps:
            yield left, right, (low, high), overlaps


def derives_lane_order(selection: dict[str, object]) -> bool:
    return all(
        isinstance(row, dict) and _selection.STAGE_KEY not in row and _selection.PRIOR_LANES_KEY not in row
        for row in _selection.lane_costs(selection) or []
    )


def _independent_overlaps(
    records: list[dict[str, object]],
) -> dict[tuple[str, str, str], set[tuple[str, ...]] | None]:
    independent: dict[tuple[str, str, str], set[tuple[str, ...]] | None] = {}
    for row in records:
        if row["判定"] != "交わらない":
            continue
        first = {part.strip() for part in _string_list(row, "レーン1の定義")}
        second = {part.strip() for part in _string_list(row, "レーン2の定義")}
        if first and second and not first & second:
            left, right = sorted((str(row["レーン1"]), str(row["レーン2"])))
            pairs = row.get(selection_contract.JUDGED_PAIRS_KEY)
            independent[left, right, str(row["共通パス"])] = (
                None if pairs is None else {tuple(pair) for pair in typing.cast(list[list[str]], pairs)}
            )
    return independent


def _pair_independent(
    independent: dict[tuple[str, str, str], set[tuple[str, ...]] | None],
    key: tuple[str, str, str],
    pair: tuple[str, ...],
) -> bool:
    pairs = independent.get(key, set())
    return pairs is None or pair in pairs


def derive_lane_order(selection: dict[str, object]) -> None:
    items = _selection.decisions(selection) or []
    costs = typing.cast(list[dict[str, object]], _selection.lane_costs(selection) or [])
    rows = {str(row[_selection.LANE_KEY]): row for row in costs}
    order = {lane: index for index, lane in enumerate(rows)}
    integrated = _selection.integrated_lanes(selection)
    dependencies = {
        lane: set(_string_list(row, _selection.START_DEPENDENCIES_KEY)) for lane, row in rows.items() if lane not in integrated
    }
    for lane, prior in dependencies.items():
        if unknown := prior - rows.keys():
            raise ValueError(f"{lane}: 開始依存が選定にない: {sorted(unknown)}")
    records = typing.cast(list[dict[str, object]], selection.get(_selection.LANE_OVERLAPS_KEY, []))
    independent = _independent_overlaps(records)
    for left, right, lanes, paths in overlapping_pairs(items):
        if _is_integrated(left, integrated) or _is_integrated(right, integrated):
            continue
        pair = overlap_wi_pair(left, right)
        if all(_pair_independent(independent, (*lanes, path), pair) for path in paths):
            continue
        earlier, later = sorted(lanes, key=order.__getitem__)
        dependencies[later].add(earlier)
    active = {lane: prior - integrated for lane, prior in dependencies.items()}
    try:
        sorted_lanes = list(graphlib.TopologicalSorter(active).static_order())
    except graphlib.CycleError as error:
        raise ValueError(f"開始依存と書込の統合順が循環する: {error.args[1]}") from error
    stages: dict[str, int] = {}
    for lane in sorted_lanes:
        stages[lane] = 1 + max((stages[prior] for prior in active[lane]), default=0)
        rows[lane][_selection.STAGE_KEY] = stages[lane]
        rows[lane][_selection.PRIOR_LANES_KEY] = sorted(dependencies[lane], key=order.__getitem__)
    selection.pop("lane_costs", None)
    selection[_selection.lane_rows_key(selection)] = costs


def overlap_wi_pair(left: dict[str, object], right: dict[str, object]) -> tuple[str, ...]:
    return tuple(sorted((str(left[_selection.WI_KEY]), str(right[_selection.WI_KEY]))))


def _check_lane_overlaps(
    items: collections.abc.Sequence[object],
    costs: collections.abc.Sequence[object],
    records: list[dict[str, object]],
    integrated: set[str],
) -> list[Violation]:
    stages = {
        row[_selection.LANE_KEY]: (row.get(_selection.STAGE_KEY, 1), row.get(_selection.PRIOR_LANES_KEY, []))
        for row in costs
        if isinstance(row, dict)
        and isinstance(row.get(_selection.LANE_KEY), str)
        and isinstance(row.get(_selection.STAGE_KEY, 1), int)
        and isinstance(row.get(_selection.PRIOR_LANES_KEY, []), list)
    }
    expected: dict[tuple[str, str, str], set[tuple[str, ...]]] = {}
    shared: dict[tuple[str, str, str], set[tuple[str, ...]]] = {}
    dependencies: dict[str, set[str]] = {}
    historical: dict[str, set[str]] = {}
    independent = _independent_overlaps(records)
    for left, right, lanes, overlaps in overlapping_pairs(items):
        pair = overlap_wi_pair(left, right)
        for path in overlaps:
            shared.setdefault((*lanes, path), set()).add(pair)
        left_stage, right_stage = (stages.get(lane, (1, []))[0] for lane in lanes)
        pending = not (_is_integrated(left, integrated) or _is_integrated(right, integrated))
        if left_stage == right_stage:
            if pending:
                for path in overlaps:
                    expected.setdefault((*lanes, path), set()).add(pair)
        else:
            earlier, later = lanes if left_stage < right_stage else reversed(lanes)
            historical.setdefault(later, set()).add(earlier)
            if pending and any(not _pair_independent(independent, (*lanes, path), pair) for path in overlaps):
                dependencies.setdefault(later, set()).add(earlier)
    errors: list[Violation] = []
    seen: set[tuple[str, str, str]] = set()
    for record in records:
        left, right = sorted((str(record["レーン1"]), str(record["レーン2"])))
        path = str(record["共通パス"])
        key = (left, right, path)
        label = f"{left}と{right}: {path}"
        if key in seen:
            errors.append(Violation(f"{label}: 重なりの記録が重複", next_action=_NEXT_OVERLAP_DUPLICATE))
        seen.add(key)
        if key not in shared:
            errors.append(Violation(f"{label}: 余剰の重なりの記録", next_action=_NEXT_OVERLAP_SURPLUS))
            continue
        if selection_contract.JUDGED_PAIRS_KEY in record:
            pairs = {tuple(pair) for pair in typing.cast(list[list[str]], record[selection_contract.JUDGED_PAIRS_KEY])}
            if pairs - shared[key]:
                errors.append(Violation(f"{label}: 判定済みWIの組が現在の重なりに無い", next_action=_NEXT_OVERLAP_SURPLUS))
            if missing := expected.get(key, set()) - pairs:
                names = "、".join("と".join(pair) for pair in sorted(missing))
                errors.append(
                    Violation(
                        f"{missing_overlap_reason(left, right, path)}（未判定の組: {names}）", next_action=_NEXT_OVERLAP_MISSING
                    )
                )
        if key not in expected:
            continue
        if record["判定"] == "交わらない":
            first = typing.cast(list[str], record["レーン1の定義"])
            second = typing.cast(list[str], record["レーン2の定義"])
            if {value.strip() for value in first} & {value.strip() for value in second}:
                errors.append(Violation(f"{label}: 交わらない判定の定義が同一", next_action=_NEXT_OVERLAP_SAME_DEFINITION))
            continue
        errors.append(Violation(f"{label}: 同じ段階で定義が交わる", next_action=_NEXT_OVERLAP_SAME_STAGE))
    for left, right, path in sorted(expected.keys() - seen):
        errors.append(Violation(missing_overlap_reason(left, right, path), next_action=_NEXT_OVERLAP_MISSING))
    starts = {
        str(row[_selection.LANE_KEY]): start
        for row in costs
        if isinstance(row, dict)
        and _selection.LANE_KEY in row
        and isinstance(start := row.get(_selection.START_DEPENDENCIES_KEY, []), list)
    }
    for lane, (_, prior) in stages.items():
        if lane in integrated:
            continue
        for predecessor in prior:
            if predecessor in integrated:
                continue
            if predecessor not in starts.get(lane, []) and not _reachable(lane, predecessor, historical):
                errors.append(Violation(f"{lane}: 根拠の無い直列化: {predecessor}", next_action=_NEXT_PRIOR_UNFOUNDED))
    actual = {lane: set(prior) for lane, (_, prior) in stages.items()}
    for lane, predecessors in dependencies.items():
        for predecessor in predecessors:
            if not _reachable(lane, predecessor, actual):
                errors.append(
                    Violation(f"{lane}: 交わる先行レーン{predecessor}への依存がない", next_action=_NEXT_PRIOR_REQUIRED)
                )
    return errors


def _reachable(lane: str, target: str, dependencies: dict[str, set[str]]) -> bool:
    """`lane`から先行関係を直接または推移的にたどって`target`へ到達するかを返す。循環があっても探索は停止する。"""
    pending = list(dependencies.get(lane, ()))
    seen: set[str] = set()
    while pending:
        current = pending.pop()
        if current == target:
            return True
        if current not in seen:
            seen.add(current)
            pending.extend(dependencies.get(current, ()))
    return False
