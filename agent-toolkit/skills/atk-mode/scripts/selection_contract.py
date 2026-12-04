"""候補情報と意味判断から選定の定型欄を生成し、既知の欄と型を確認する。本文との関係は呼出側が判定する。"""

from __future__ import annotations

import copy
import hashlib
import json
import typing
from collections.abc import Callable, Mapping

from agent_toolkit._atk.selection_validation import (
    EXCLUSION_CONFIRMATION_KEY,
    EXCLUSION_RECORDS_KEY,
    IMPLEMENTATION_SECONDS_KEY,
    INTEGRATION_SECONDS_KEY,
    LANE_NONE,
    STALENESS_KEY,
    TOP_LEVEL_KEYS,
    URGENT_DELAY_KEY,
    connected_members,
    has_text,
    is_non_negative_number,
    is_string_list,
)
from agent_toolkit._atk.wi import priority as _wi_priority
from agent_toolkit._plan import selection as _selection


def require_shared_wait_basis(correction: object) -> None:
    """共有待ちの秒数を新しく確定する入力に、算定の区分が無ければ送出する。

    読取では算定の無い保存済みの選定を受理するが、新しく生成する選定と追加の合流入力は未計測と実測を必ず区別させる。
    追加側の待ちは合流後の全体の値になるため、区分が欠けると既存側の`実測`を引き継いで未計測を実測と取り違える。
    """
    if (
        isinstance(correction, dict)
        and _selection.SHARED_WAIT_SECONDS_KEY in correction
        and _selection.SHARED_WAIT_BASIS_KEY not in correction
    ):
        raise ValueError(
            f"`{_selection.ESTIMATE_CORRECTION_KEY}`へ`{_selection.SHARED_WAIT_BASIS_KEY}`"
            f"（`{_selection.SHARED_WAIT_MEASURED}`か`{_selection.SHARED_WAIT_ESTIMATED}`）を指定する"
        )


def check_urgent_candidates(facts: Mapping[str, Mapping[str, typing.Any]]) -> None:
    errors: list[str] = []
    for name, fact in facts.items():
        if fact.get("priority") == _wi_priority.URGENT:
            reason = fact.get("priority_reason")
            if not isinstance(reason, str) or not reason.strip():
                errors.append(
                    f"{name}: urgentに優先の根拠が無い。"
                    "`atk wi set-priority`で根拠を補うか、現在の支障など優先の根拠を示せなければnormalへ戻して候補を取り直す"
                )
    if errors:
        raise ValueError("\n".join(errors))


def check_urgent_order(
    decisions: typing.Iterable[Mapping[str, typing.Any]], facts: Mapping[str, Mapping[str, typing.Any]]
) -> None:
    last_regular_by_lane: dict[str, str] = {}
    errors: list[str] = []
    for row in decisions:
        name = row[_selection.WI_KEY]
        lane = row.get(_selection.LANE_KEY, LANE_NONE)
        candidate = facts[name]
        if lane == LANE_NONE or candidate.get("type") == "uwi" or candidate.get("state") == "processing":
            continue
        if candidate.get("ready") is not True or candidate.get("prerequisites"):
            continue
        urgent = candidate.get("priority") == _wi_priority.URGENT
        if urgent and not has_text(row.get(URGENT_DELAY_KEY)):
            if lane in last_regular_by_lane:
                errors.append(f"{name}: urgentを{lane}の通常WIより先に置くか、`{URGENT_DELAY_KEY}`を記す")
            continue
        if lane in last_regular_by_lane and name < last_regular_by_lane[lane]:
            errors.append(f"{name}: {lane}で着手可能な通常順のWIは古い順に置く（直前: {last_regular_by_lane[lane]}）")
        last_regular_by_lane[lane] = name
    if errors:
        raise ValueError("\n".join(errors))


def _remaining_candidates(facts: Mapping[str, Mapping[str, typing.Any]], assigned: set[str]) -> list[str]:
    return sorted(
        name
        for name, fact in facts.items()
        if name not in assigned
        and (
            fact.get("ready") is True
            or fact.get("state") == "processing"
            or (fact.get("state") == "inbox" and fact.get("blocked_reason") == "dependency-unmet-internal")
        )
    )


def _confirm_exclusions(
    judgments: dict[str, typing.Any],
    facts: dict[str, dict[str, typing.Any]],
    selected: set[str],
    already_selected: frozenset[str],
    *,
    additional: bool,
    full_candidates: bool,
) -> tuple[set[str], dict[str, object] | None]:
    excluded = judgments.get("除外候補", [])
    if (
        not is_string_list(excluded)
        or len(excluded) != len(set(excluded))
        or set(excluded) - facts.keys()
        or set(excluded) & selected
    ):
        raise ValueError("除外候補は候補にある未選定WIだけを重複なく指定する")
    already_processing = {name for name in already_selected if facts.get(name, {}).get("state") == "processing"}
    check_urgent_candidates(facts)
    remaining = _remaining_candidates(facts, selected | already_processing)
    missing = [name for name in remaining if name not in excluded]
    if EXCLUSION_CONFIRMATION_KEY in judgments and not full_candidates:
        raise ValueError("除外確認には取得した候補全体を --candidate-file で渡す")
    if EXCLUSION_CONFIRMATION_KEY in judgments and "除外候補" in judgments:
        raise ValueError("除外確認と除外候補を併記しない。異なる除外理由は除外確認の例外に書く")
    if missing and (not full_candidates or excluded):
        raise ValueError(f"処理可能な候補が選定にない: {', '.join(missing)}。処理可否の判定を確かめて全件を扱う")
    if not missing:
        if EXCLUSION_CONFIRMATION_KEY in judgments:
            raise ValueError("処理可能な未選定候補がないため除外確認を除く")
        return set(excluded), None
    snapshot = (additional, facts, sorted(selected), sorted(already_selected), remaining)
    token = hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    confirmation = judgments.get(EXCLUSION_CONFIRMATION_KEY)
    if not isinstance(confirmation, dict) or confirmation.get("照合値") != token:
        raise ValueError(
            f"処理可能な候補が選定にない: {', '.join(remaining)}。"
            f"全てを今回扱わないと確認した場合は、除外確認に照合値 {token} と理由を記録する"
        )
    exceptions = confirmation.get("例外", {})
    reason = confirmation.get("理由")
    if (
        set(confirmation) - {"照合値", "理由", "例外"}
        or not has_text(reason)
        or not isinstance(exceptions, dict)
        or set(exceptions) - set(remaining)
        or not all(has_text(value) for value in exceptions.values())
    ):
        raise ValueError("除外確認に共通の理由を記録し、例外は今回除くWIと空でない理由の写像にする")
    return set(remaining), {
        "照合値": token,
        "理由": reason,
        "WI": remaining,
        "例外": exceptions,
    }


def generate_selection(
    judgments: object,
    candidates: list[dict[str, typing.Any]],
    metadata: Callable[[str], dict[str, typing.Any]],
    resume_plan: Callable[[object], str | None],
    *,
    additional: bool = False,
    already_selected: frozenset[str] = frozenset(),
    full_candidates: bool = True,
) -> dict[str, object]:
    """意味判断を保持し、候補情報と確定入力から定型欄を生成する。分類とモデルは推測しない。"""
    if not isinstance(judgments, dict):
        raise ValueError("判断入力は選定・レーンの所要時間・結合条件を持つ写像で指定する")
    if set(judgments) - (TOP_LEVEL_KEYS | {"結合条件", "除外候補", EXCLUSION_CONFIRMATION_KEY}):
        raise ValueError(
            "判断入力に未知の欄がある。`agent-toolkit:process-wi/references/process-wi-selection-format.md`「選定の生成入力」へそろえる"
        )
    if _selection.INITIAL_ALLOCATION_KEY in judgments:
        raise ValueError("初回配分は生成側が候補と判断から作成するため、判断入力から除く")
    if _selection.ADDITION_ALLOCATIONS_KEY in judgments:
        raise ValueError("追加時の配分は追加操作で記録するため、判断入力から除く")
    if EXCLUSION_RECORDS_KEY in judgments:
        raise ValueError("除外記録は生成結果から読む。判断入力には記載しない")
    require_shared_wait_basis(judgments.get(_selection.ESTIMATE_CORRECTION_KEY))
    facts: dict[str, dict[str, typing.Any]] = {}
    for candidate in candidates:
        name = candidate.get("filename")
        if not isinstance(name, str) or not name or name in facts or not isinstance(candidate.get("staleness"), dict):
            raise ValueError("候補情報はfilenameとstalenessを持つ重複のない一覧にする")
        facts[name] = candidate
    items = _selection.decisions(judgments)
    costs = _selection.lane_costs(judgments)
    if items is None or costs is None:
        raise ValueError("選定とレーンの所要時間は意味判断として列で指定する。0件も空列を明示する")
    generated: dict[str, object] = copy.deepcopy(judgments)
    for key in ("結合条件", "除外候補", EXCLUSION_CONFIRMATION_KEY, "decisions", "lane_costs"):
        generated.pop(key, None)
    decisions: list[dict[str, typing.Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get(_selection.WI_KEY), str):
            raise ValueError("各判断へWIファイル名を指定する")
        name = item[_selection.WI_KEY]
        if name not in facts or name in seen or STALENESS_KEY in item:
            raise ValueError(f"{name}: 候補にないWI、重複判断、または手で転記した鮮度がある")
        seen.add(name)
        candidate = facts[name]
        decisions.append({**copy.deepcopy(item), STALENESS_KEY: copy.deepcopy(candidate["staleness"])})
    generated[_selection.DECISIONS_KEY] = decisions
    check_urgent_order(decisions, facts)
    generated[_selection.LANE_COSTS_KEY] = copy.deepcopy(costs)
    excluded, record = _confirm_exclusions(
        judgments, facts, seen, already_selected, additional=additional, full_candidates=full_candidates
    )
    if record is not None:
        generated[EXCLUSION_RECORDS_KEY] = [record]
    if additional:
        if judgments.get("結合条件"):
            raise ValueError("追加入力へ初回の結合条件を加えない。元の初回履歴を保持する")
        return generated
    assignments = {item[_selection.WI_KEY]: item[_selection.LANE_KEY] for item in decisions if _selection.LANE_KEY in item}
    if len(assignments) != len(decisions):
        raise ValueError("レーン割当は意味判断として全WIへ明示する")
    by_name = {item[_selection.WI_KEY]: item for item in decisions}
    raw_edges = judgments.get("結合条件", [])
    if not isinstance(raw_edges, list):
        raise ValueError("結合条件はメインが確定したWIの組と種別・定義の列で指定する")
    edges = [_generated_edge(edge, by_name, metadata, resume_plan) for edge in raw_edges]
    members = [name for name, lane in assignments.items() if lane != LANE_NONE]
    links: dict[str, set[str]] = {name: set() for name in members}
    for edge in edges:
        first, second = edge["WI1"], edge["WI2"]
        if first not in links or second not in links or first == second:
            raise ValueError("結合条件は実施する異なるWIの組へ対応付ける")
        links[first].add(second)
        links[second].add(first)
    remaining = set(members)
    groups = []
    while remaining:
        seed = next(name for name in members if name in remaining)
        connected = connected_members(links, seed)
        groups.append(
            {
                "WI": [name for name in members if name in connected],
                "結合条件": [edge for edge in edges if edge["WI1"] in connected],
            }
        )
        remaining -= connected
    generated[_selection.INITIAL_ALLOCATION_KEY] = {
        "候補WI": [name for name in facts if name not in excluded],
        "レーン割当": assignments,
        "不可分成分": groups,
    }
    return generated


def _generated_edge(
    value: object,
    decisions: dict[str, dict[str, typing.Any]],
    metadata: Callable[[str], dict[str, typing.Any]],
    resume_plan: Callable[[object], str | None],
) -> dict[str, typing.Any]:
    if not isinstance(value, dict) or set(value) != {"WI1", "WI2", "種別", "根拠"}:
        raise ValueError("結合条件はWI1・WI2・種別・根拠の4欄で指定する")
    edge = copy.deepcopy(value)
    first, second, kind = (edge[key] for key in ("WI1", "WI2", "種別"))
    if first not in decisions or second not in decisions or not isinstance(edge["根拠"], dict):
        raise ValueError("結合条件のWIと根拠を判断入力の選定へ対応付ける")
    evidence = edge["根拠"]
    if kind == "再開計画":
        if evidence:
            raise ValueError("再開計画の根拠は空写像で指定する。各WIの再開位置から生成する")
        for index, name in enumerate((first, second), 1):
            evidence[f"計画{index}"] = resume_plan(decisions[name].get("再開位置"))
    elif kind == "依存":
        if set(evidence) != {"依存元"} or evidence["依存元"] not in (first, second):
            raise ValueError("依存の判断は両WIのどちらが依存元かを指定する")
        evidence["depends_on"] = copy.deepcopy(metadata(evidence["依存元"]).get("depends_on", []))
        for index, name in enumerate((first, second), 1):
            evidence[f"リポジトリ{index}"] = metadata(name).get("target_repo", "")
    else:
        raise ValueError("結合条件の種別は依存・再開計画のいずれかを明示する")
    return edge


def unfinished_assignment(selection: dict[str, object]) -> dict[str, str]:
    integrated = _selection.integrated_lanes(selection)
    return {
        item[_selection.WI_KEY]: item[_selection.LANE_KEY]
        for item in typing.cast(list[dict[str, typing.Any]], _selection.decisions(selection))
        if _selection.lane_owns(item, item[_selection.LANE_KEY]) and not _selection.wi_is_integrated(item, integrated)
    }


def cost_update_errors(value: object, destinations: set[str]) -> list[str]:
    """最終レーンへ渡す費用更新だけを受理する。省略は呼出側で判定する。"""
    if not isinstance(value, dict):
        return ["費用更新JSONは最終レーンから補正前後の実装秒数・統合秒数と根拠の5欄への写像とする"]
    errors: list[str] = []
    seconds = (
        IMPLEMENTATION_SECONDS_KEY,
        INTEGRATION_SECONDS_KEY,
        _selection.UNCORRECTED_IMPLEMENTATION_KEY,
        _selection.UNCORRECTED_INTEGRATION_KEY,
    )
    keys = {*seconds, _selection.RATIONALE_KEY}
    for lane, row in value.items():
        if lane not in destinations:
            errors.append(f"費用更新の対象外レーン: {lane}")
        if not isinstance(row, dict) or set(row) != keys:
            errors.append(f"{lane}: 費用更新の欄を{', '.join(sorted(keys))}へそろえる")
            continue
        for key in seconds:
            if not is_non_negative_number(row[key]):
                errors.append(f"{lane}: `{key}`をbool以外の0以上の数値にする")
        rationale = row[_selection.RATIONALE_KEY]
        if not isinstance(rationale, str) or not rationale.strip():
            errors.append(f"{lane}: `{_selection.RATIONALE_KEY}`を空でない文字列にする")
    return errors
