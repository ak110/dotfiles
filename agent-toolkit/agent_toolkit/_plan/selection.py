"""メインの選定結果（`pick-wi-check`が保存するYAML）の欄名を新旧の両形式で読む。

選定結果の欄名は日本語名へ改めたが、委譲先が読む`<役割名>.subagent.md`と、選定結果を読むスクリプトの配布バージョンは一致しない場合がある。
旧形式の英字の欄名で書かれた選定結果も同じ意味で読めるよう、読む側は本モジュールで新しい欄名へそろえてから扱う。
"""

from __future__ import annotations

import os
import pathlib
import re
import typing
from collections.abc import Iterable, Mapping

DECISIONS_KEY = "選定"
"""選定した項目の列を持つ最上位の欄名。"""

WI_KEY = "WI"
LANE_KEY = "レーン"
# 割当の識別子。初回は表示番号と同じ`lane-NN`、回収後の番号を使う新設の割当は先頭WIのIDから作る。  # pyfltr: allow-comment
LANE_ID = re.compile(r"lane-(?:[0-9]{2}|[0-9]{8}-[0-9]{6}-[0-9]{3})\Z")
LANE_ORDER_KEY = "レーン順序"
LANE_CANDIDATE_COUNT_KEY = "レーン上限の候補数"
LANE_COSTS_KEY = "レーンの所要時間"
RATIONALE_KEY = "根拠"
MODEL_TYPES_KEY = "担当モデル"
DEPRECATED_DETAIL_KEYS = frozenset({"詳細化要否", "計画要否"})
STAGE_KEY = "段階"
PRIOR_LANES_KEY = "先行レーン"
START_DEPENDENCIES_KEY = "着手前に必要なレーン"
SINGLE_STAGE_ESTIMATE_KEY = "単一段階案の完了見込み秒数"
STAGED_ESTIMATE_KEY = "段階案の完了見込み秒数"
NO_STAGED_PLAN = "成立する段階案なし"
ESTIMATE_CORRECTION_KEY = "見込みの補正"
IMPLEMENTATION_COEFFICIENT_KEY = "実装係数"
INTEGRATION_COEFFICIENT_KEY = "統合係数"
SHARED_WAIT_SECONDS_KEY = "共有待ち秒数"
SHARED_WAIT_BASIS_KEY = "共有待ちの算定"
SHARED_WAIT_MEASURED = "実測"
SHARED_WAIT_ESTIMATED = "推定"
TARGET_OVERRUN_COMPARISON_KEY = "目標超過時の配分比較"
PROCESS_ESTIMATE_KEY = "全工程の見込み"
UNCORRECTED_IMPLEMENTATION_KEY = "補正前の実装秒数"
UNCORRECTED_INTEGRATION_KEY = "補正前の統合秒数"
INTEGRATION_STATE_KEY = "統合状態"
NOT_INTEGRATED = "未統合"
INTEGRATED = "統合済み"
OBSERVATION_OWNER_KEY = "公開後の観測担当"
OBSERVATION_OWNER_MAIN = "統括"
PRIORITY_PUBLICATION_KEY = "先行公開"
INITIAL_ALLOCATION_KEY = "初回配分"
ADDED_WIS_KEY = "追加WI"
ADDITION_ALLOCATIONS_KEY = "追加時の配分"
OLDER_DEFERRALS_KEY = "古い候補の見送り"
TRANSFERRED_FROM_KEY = "移管元レーン"

_OBSERVATION_PLAN_RE = re.compile(r"計画:\s*(.+?)）?\s*$")
_ABSOLUTE_PLAN_RE = re.compile(r"(?:^|(?<=\s))`?((?:/|[A-Za-z]:[/\\]|\\\\)[^`\r\n]+?\.md)(?=$|[`\s、。）])")


def resume_plan_path(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip() or value.strip() in {"なし", "計画なし"}:
        return None
    observation = _OBSERVATION_PLAN_RE.search(value) if value.startswith("反映後の観測だけが残る") else None
    if observation is not None:
        candidate = observation.group(1).strip().strip("`")
        return None if candidate == "計画なし" else candidate
    matched = _ABSOLUTE_PLAN_RE.search(value)
    return matched.group(1) if matched is not None else None


def replace_working_resume_path(value: object, source: pathlib.Path, saved: pathlib.Path) -> object:
    if not isinstance(value, str) or value.startswith("反映後の観測だけが残る"):
        return value
    match = _ABSOLUTE_PLAN_RE.search(value)
    if match is None:
        return value
    working = pathlib.Path(match.group(1))
    if not working.is_absolute() or working.resolve() != source:
        return value
    return value[: match.start(1)] + str(saved) + value[match.end(1) :]


DEPRECATED_DECISION_KEYS: typing.Final[frozenset[str]] = DEPRECATED_DETAIL_KEYS | frozenset(
    {
        "書込対象",
        "write_files",
        "公開工程の書込対象",
        "公開工程の規範根拠",
        "導出した新設先",
        "書込範囲の理由",
        "書き込まない反映先",
        "excluded_paths",
        "プロジェクト規範の指定",
        "project_notes",
    }
)
DEPRECATED_TOP_LEVEL_KEYS: typing.Final[frozenset[str]] = frozenset({"レーン間の重なり"})


def host_lane_cap(cpu_count: int | None = None) -> int:
    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    return max(4, cpus // 2)


def lane_bound(count: int, *, cpu_count: int | None = None) -> int:
    return min((count + 9) // 10, host_lane_cap(cpu_count))


def compact_lane_candidate_count(document: dict[str, object]) -> int | None:
    count = document.get(LANE_CANDIDATE_COUNT_KEY)
    if not isinstance(document.get(LANE_ORDER_KEY), list) or not isinstance(count, int) or isinstance(count, bool) or count < 0:
        return None
    return count


def active_lane_bound(document: object) -> int | None:
    if not isinstance(document, dict):
        return None
    if LANE_CANDIDATE_COUNT_KEY in document:
        count = compact_lane_candidate_count(document)
        return lane_bound(count) if count is not None else None
    initial = document.get(INITIAL_ALLOCATION_KEY)
    if not isinstance(initial, dict):
        return None
    candidates = initial.get("候補WI")
    if not isinstance(candidates, list) or not all(isinstance(name, str) and name for name in candidates):
        return None
    additions = document.get(ADDITION_ALLOCATIONS_KEY, [])
    if not isinstance(additions, list):
        return None
    if not additions:
        return lane_bound(len(set(candidates)))
    latest = additions[-1]
    return lane_bound(len(latest)) if isinstance(latest, dict) else None


class _SharedCorrection(typing.TypedDict):
    係数: float


class _PhaseCorrection(typing.TypedDict):
    係数: typing.NotRequired[typing.Never]
    実装係数: float
    統合係数: float


type Correction = _SharedCorrection | _PhaseCorrection


class _Decision(typing.TypedDict):
    WI: str
    レーン: str
    統合状態: typing.NotRequired[typing.Literal["未統合", "統合済み"]]
    移管元レーン: typing.NotRequired[list[str]]
    公開後の観測担当: typing.NotRequired[str]


class _Lane(typing.TypedDict):
    レーン: str
    段階: typing.NotRequired[int]
    先行レーン: typing.NotRequired[list[str]]
    着手前に必要なレーン: typing.NotRequired[list[str]]


class PendingLane(typing.TypedDict):
    レーン: str
    段階: int
    WI: list[str]
    先行レーン: list[str]
    着手前に必要なレーン: list[str]


def correction_coefficients(correction: Correction) -> tuple[float, float]:
    if "係数" in correction:
        coefficient = correction["係数"]
        return coefficient, coefficient
    return correction[IMPLEMENTATION_COEFFICIENT_KEY], correction[INTEGRATION_COEFFICIENT_KEY]


def integrated_lanes(selection: object) -> set[str]:
    return {
        str(row[LANE_KEY])
        for row in lane_costs(selection) or []
        if isinstance(row, dict) and row.get(INTEGRATION_STATE_KEY) == INTEGRATED
    }


def lane_owns(item: Mapping[str, object], lane: object) -> bool:
    return item.get(LANE_KEY, item.get("lane")) == lane and item.get(OBSERVATION_OWNER_KEY) != OBSERVATION_OWNER_MAIN


def wi_is_integrated(item: Mapping[str, object], integrated: set[str]) -> bool:
    state = item.get(INTEGRATION_STATE_KEY)
    if state is not None:
        return state == INTEGRATED
    lane = item.get(LANE_KEY, item.get("lane"))
    return isinstance(lane, str) and lane in integrated and lane_owns(item, lane)


def lane_remaining_wis[T: Mapping[str, object]](items: list[T], lane: object, integrated: set[str]) -> list[T]:
    return [item for item in items if lane_owns(item, lane) and not wi_is_integrated(item, integrated)]


def transfer_source_lanes(items: Iterable[Mapping[str, object]]) -> set[str]:
    return {lane for item in items for lane in typing.cast(list[str], item.get(TRANSFERRED_FROM_KEY, []))}


def lane_has_self_dependency(row: dict[str, object]) -> bool:
    lane = row.get(LANE_KEY)
    return any(
        isinstance(dependencies, list) and lane in dependencies
        for dependencies in (row.get(PRIOR_LANES_KEY), row.get(START_DEPENDENCIES_KEY))
    )


def lane_requirements(selection: dict[str, object], predecessor: str, followers: set[str]) -> list[_Decision]:
    items = typing.cast(list[_Decision], decisions(selection) or [])
    candidates = [
        item for item in items if item.get(LANE_KEY) == predecessor or predecessor in item.get(TRANSFERRED_FROM_KEY, [])
    ]
    initial = selection.get(INITIAL_ALLOCATION_KEY)
    exact: set[str] = set()
    if isinstance(initial, dict):
        for group in initial.get("不可分成分", []):
            for edge in group.get("結合条件", []):
                evidence = edge.get("根拠", {})
                follower = evidence.get("依存元")
                if edge.get("種別") == "依存" and follower in followers:
                    exact.update(name for name in (edge["WI1"], edge["WI2"]) if name != follower)
    related = exact.intersection(str(item[WI_KEY]) for item in candidates)
    return [item for item in candidates if not related or str(item[WI_KEY]) in related]


def unfinished_lane_requirements(selection: dict[str, object], predecessor: str, followers: set[str]) -> list[_Decision]:
    integrated = integrated_lanes(selection)
    return [item for item in lane_requirements(selection, predecessor, followers) if not wi_is_integrated(item, integrated)]


def start_dependency_lanes(selection: dict[str, object], lane: str, followers: set[str], predecessors: list[str]) -> list[str]:
    items = typing.cast(list[_Decision], decisions(selection) or [])
    order = {str(item[WI_KEY]): index for index, item in enumerate(items)}
    blockers: list[str] = []
    for predecessor in predecessors:
        if predecessor == lane:
            raise ValueError(f"{lane}: 自身を先行レーンには指定できない")
        requirements = unfinished_lane_requirements(selection, predecessor, followers)
        moved_here = {str(item[WI_KEY]) for item in requirements if lane_owns(item, lane)}
        dependent = followers - moved_here
        if moved_here and dependent and max(order[name] for name in moved_here) >= min(order[name] for name in dependent):
            raise ValueError(
                f"{lane}: 移管された先行WI {sorted(moved_here)} を先に処置できない。"
                "先行WIが別のレーンで先に処置されるか、同じレーンで後続WIより前になるよう再配分する"
            )
        for item in requirements:
            if not lane_owns(item, lane):
                owner = str(item[LANE_KEY])
                blockers.append(predecessor if owner == lane else owner)
    return list(dict.fromkeys(blockers))


def pending_lanes(selection: dict[str, object]) -> list[PendingLane]:
    items = typing.cast(list[_Decision], decisions(selection))
    costs = typing.cast(list[_Lane], lane_costs(selection))
    names = [str(item[WI_KEY]) for item in items]
    lanes = [str(row[LANE_KEY]) for row in costs]
    assigned = {str(item[LANE_KEY]) for item in items} - {"なし"}
    known = assigned | transfer_source_lanes(items)
    if len(names) != len(set(names)) or len(lanes) != len(set(lanes)) or assigned != set(lanes):
        raise ValueError("選定のWI・レーンが重複しているか、レーンの所要時間との対応が一致しない")
    integrated = integrated_lanes(selection)
    pending: list[PendingLane] = []
    for row in costs:
        members = lane_remaining_wis(items, row[LANE_KEY], integrated)
        if any(prior not in known or prior == row[LANE_KEY] for prior in row.get(PRIOR_LANES_KEY, [])):
            raise ValueError(f"{row[LANE_KEY]}: 先行レーンが存在しないか自身を指している")
        if members:
            pending.append(
                {
                    LANE_KEY: row[LANE_KEY],
                    STAGE_KEY: row.get(STAGE_KEY, 1),
                    WI_KEY: [item[WI_KEY] for item in members],
                    PRIOR_LANES_KEY: row.get(PRIOR_LANES_KEY, []),
                    START_DEPENDENCIES_KEY: row.get(START_DEPENDENCIES_KEY, []),
                }
            )
    return pending


_LEGACY_DECISIONS_KEY = "decisions"


_LEGACY_DECISION_KEYS: typing.Final[dict[str, str]] = {
    "awi": WI_KEY,
    "lane": LANE_KEY,
    "staleness": "鮮度",
    "terminal_order": "プロジェクト固有の公開後の操作の順序",
    "upstream_submission": "上流投入",
    "upstream_target_repo": "上流投入先",
    "upstream_request": "上流要求",
    "model_types": MODEL_TYPES_KEY,
}


def raw_decisions(selection: object) -> list[object] | None:
    if not isinstance(selection, dict):
        return None
    items = selection.get(DECISIONS_KEY, selection.get(_LEGACY_DECISIONS_KEY))
    return items if isinstance(items, list) else None


def decisions(selection: object) -> list[object] | None:
    """選定結果の項目の列を新しい欄名へそろえて返す。

    最上位が写像で、`選定`か旧欄名`decisions`の値が列の場合だけ列を返し、それ以外は`None`を返す。
    写像である項目は旧欄名を新しい欄名へ置き換えた複製を返し、写像でない項目はそのまま返す。
    同じ項目に新旧の欄名が並ぶ場合は新しい欄名の値を採用する。
    """
    items = raw_decisions(selection)
    if items is None:
        return None
    normalized = [_normalize(item, _LEGACY_DECISION_KEYS) for item in items]
    for item in normalized:
        if isinstance(item, dict):
            for key in DEPRECATED_DETAIL_KEYS:
                item.pop(key, None)
    return normalized


def priority_target(value: object) -> tuple[str, str, str | None, str | None] | None:
    if not isinstance(value, dict) or value.keys() - {"対象", "系統", "公開OID", "反映検収"}:
        return None
    repo, branch = value.get("対象"), value.get("系統")
    head, check = value.get("公開OID"), value.get("反映検収")
    if not isinstance(repo, str) or not isinstance(branch, str):
        return None
    if not all(item.strip() and item == item.strip() for item in (repo, branch)):
        return None
    if head is not None and (not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head)):
        return None
    if check is not None and (head is None or not isinstance(check, str) or not check.strip()):
        return None
    return repo, branch, head, check


def lane_costs(selection: object) -> list[object] | None:
    """レーンの所要時間の列を読み、旧lane_costs・lane・rationaleを現在の欄名へそろえる。"""
    if not isinstance(selection, dict):
        return None
    items = selection.get(LANE_ORDER_KEY, selection.get(LANE_COSTS_KEY, selection.get("lane_costs")))
    if not isinstance(items, list):
        return None
    return [
        _normalize(item, {"lane": LANE_KEY, "rationale": RATIONALE_KEY, "stage": STAGE_KEY, "prior_lanes": PRIOR_LANES_KEY})
        for item in items
    ]


def lane_rows_key(selection: dict[str, object]) -> str:
    return LANE_ORDER_KEY if LANE_ORDER_KEY in selection else LANE_COSTS_KEY


def _normalize(item: object, keys: dict[str, str]) -> object:
    if not isinstance(item, dict):
        return item
    normalized = {key: value for key, value in item.items() if key not in keys}
    for legacy, current in keys.items():
        if legacy in item and current not in item:
            normalized[current] = item[legacy]
    return normalized
