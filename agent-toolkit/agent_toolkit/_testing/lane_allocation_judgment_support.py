from __future__ import annotations

import argparse
import pathlib
import subprocess
import time
from collections.abc import Callable
from typing import Any

from agent_toolkit._atk import (
    lane_publication,
    lane_records,
    lane_result,
)
from agent_toolkit._atk.loop import retired_lane_metrics
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.interleaving_properties import Property
from agent_toolkit._testing.lane_allocation_world_support import (
    CONVERSATIONS,
    ELSEWHERE,
    LANE_X,
    WI_X,
    WI_Y,
    WI_Z,
    Scenario,
    World,
)


def attempt_operation(operation: Callable[[], Any]) -> Any:
    try:
        return operation()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return error


def check_publication(world: World, candidate: str) -> lane_publication.Publication:
    return lane_publication.check(
        argparse.Namespace(
            work_dir=world.repo,
            repository="github.com/test/repo",
            branch="main",
            destination=None,
            base=world.base,
            candidate=candidate,
        )
    )


def unsettled_wis(world: World, candidate: str) -> list[str]:
    log = git_repository.git_output(world.repo, "log", "--format=%B", f"{world.base}..{candidate}")
    names = {line.removeprefix("WI: ") for line in log.splitlines() if line.startswith("WI: ")}
    return sorted(
        name
        for name in names
        if "state: adopted" not in wi_entry_files.entry_path(world.notes, name).read_text(encoding="utf-8")
    )


def _records() -> list[dict[str, Any]]:
    return [entry["record"] for entry in lane_records.list_resources()["records"]]


def _reachable(repo: pathlib.Path, oid: str) -> bool:
    return bool(git_repository.git_output(repo, "for-each-ref", "--contains", oid, "refs/heads"))


_ASSIGNED_ONCE = Property(
    "WIを二重に割り当てない",
    "同じ統合先で未処置のWIを2つの割当が持たない。失敗した作成は割当のWIを実行前へ戻す",
    "2つの担当が同じWIを実装し、取り込みで衝突するか片方の成果が無駄になる。失敗した作成のWIが残り、別の割当へ回せなくなる",
)


def _assignment_violations(scenario: Scenario, returns: dict[str, Any], records: list[dict[str, Any]]) -> list[str]:
    found = []
    for name in (WI_X, WI_Y, WI_Z):
        pending = [
            record["lane"]
            for record in records
            if name in record.get("wis", [])
            and record.get("treatments", {}).get(name) not in {"adopt", "reject", "return", "done"}
        ]
        if len(pending) > 1:
            found.append(_ASSIGNED_ONCE.violated(f"同じWIを2つの割当が持つ（{name}: {pending}）"))
    if scenario.key == "failed-reuse-vs-create" and not isinstance(returns.get("A"), dict):
        kept = [record.get("wis") for record in records if record["lane"] == LANE_X]
        if kept != [sorted(scenario.wis)]:
            found.append(_ASSIGNED_ONCE.violated(f"失敗した作成が割当のWIを変えたまま残した（{kept}）"))
    return found


ADDED_OR_REFUSED = Property(
    "取り込みと重なった追加の結果が割当と一致する",
    "取り込みと重なったWIの追加は、割当に入って成功するか、割当を変えずに断られる。足したWIを処置済みにしない",
    "足したはずのWIが担当へ渡らないか、断られたWIが割当に残る",
)


def _addition_violations(returns: dict[str, Any], records: list[dict[str, Any]]) -> list[str]:
    found = []
    expected = [WI_X, WI_Y] if isinstance(returns.get("B"), dict) else [WI_X]
    kept = [record.get("wis") for record in records]
    if kept != [expected]:
        found.append(ADDED_OR_REFUSED.violated(f"追加の結果と割当のWIが食い違う（{kept}）"))
    if any(WI_Y in record.get("treatments", {}) for record in records):
        found.append(ADDED_OR_REFUSED.violated("足したWIを、処置していないのに処置済みにした"))
    return found


WITHIN_LIMIT = Property(
    "上限内に配置する",
    "新しい配置の名前と番号は、通常のレーンがlane-01から、改善のレーンがimprovement-lane-01から、それぞれの上限以内で、空きがあればどれかの作成は成功する。通常のレーンと改善のレーンは、互いの空きを待たない",
    "上限外の番号のレーンが増え、資源とレビューの枠を超える。空きがあるのにすべて拒否すれば処理が止まる。改善のレーンが枠の解除を待つ間、通常のWIが止まる",
)


def _valid_display_slot(record: dict[str, Any], limit: int) -> bool:
    expected_prefix = lane_records.slot_prefix(record.get("subscription_only"))
    parts = lane_records.slot_parts(str(record.get("display_lane", "")))
    return parts is not None and parts[0] == expected_prefix and 0 < parts[1] <= limit


def _placement_violations(scenario: Scenario, returns: dict[str, Any], records: list[dict[str, Any]]) -> list[str]:
    found = []
    outside = [record["display_lane"] for record in records if not _valid_display_slot(record, scenario.limit)]
    if outside:
        found.append(WITHIN_LIMIT.violated(f"上限{scenario.limit}の外の番号へ配置した（{outside}）"))
    if scenario.key == "limit-apart" and not all(isinstance(value, dict) for value in returns.values()):
        found.append(WITHIN_LIMIT.violated("通常のレーンと余り枠のレーンが互いの空きを待った"))
    if scenario.key in {"limit", "limit-surplus", "same-wi"} and not any(isinstance(value, dict) for value in returns.values()):
        found.append(WITHIN_LIMIT.violated("空きがあるのにどの作成も成功しない"))
    return found


_WORK_KEPT = Property(
    "作業場と成果を回収で失わない",
    "準備を終えた枠のうち、割当の全WIの処置を確かめていない枠を回収しない（準備未完了の枠は変更がないときだけ回収する）。取り込みとWIの採否を終えた後は、採否が確定したWIと、返却の記録の後に着手し直していないinboxのWIを処置済みとして扱うが、その枠も未コミット・未追跡の変更があれば回収しない。作成・再利用が成功した主体の作業ツリーと未コミットの変更が、成果の取り込み前に消えず、未取り込みのコミットがどのブランチからも辿れなくならない",
    "引き継いだ担当の作業場と成果が失われる",
)


def _workspace_violations(world: World) -> list[str]:
    found = []
    for name, oid in world.commits.items():
        if not _reachable(world.repo, oid):
            found.append(_WORK_KEPT.violated(f"{name}の未取り込みのコミット {oid[:12]}がどのブランチからも辿れない"))
    for name, worktree in world.worktrees.items():
        oid = world.commits.get(name)
        if not worktree.is_dir() and not (oid and lane_records.is_ancestor(world.repo, oid, "main")):
            found.append(_WORK_KEPT.violated(f"作成・再利用が成功した{name}の作業ツリーを、成果の取り込み前に回収した"))
    for name, work in world.uncommitted.items():
        if not work.is_file():
            found.append(_WORK_KEPT.violated(f"{name}の未コミットの変更を失った"))
    return found


RESULT_MATCHES = Property(
    "取り込みの結果と成果が一致する",
    "取り込みと回収のどの順序でも、レーンの成果のコミットが統合先かレーンのブランチから辿れ、取り込みが成功したら統合先が成果を含み、統合先が成果を含むなら失敗と返さない。回収したレーンの仕上がりの記録は、登録の場所に残らない",
    "取り込み途中の回収で成果が失われる。終わった取り込みを失敗と報告し、担当がやり直す。後で同じ番号のレーンが、前のレーンの記録を自分の結果として読まれる",
)


def _integration_violations(
    world: World, scenario: Scenario, returns: dict[str, Any], records: list[dict[str, Any]]
) -> list[str]:
    found = []
    if world.head is not None and not _reachable(world.repo, world.head):
        found.append(RESULT_MATCHES.violated("レーンの成果のコミットがどのブランチからも辿れない"))
    integrated = returns.get("A")
    integrating = scenario.key.startswith("integrate-vs-") or scenario.key == "resume-vs-delete"
    if (
        integrating
        and isinstance(integrated, dict)
        and (integrated.get("phase") != "integrated" or not lane_records.is_ancestor(world.repo, str(world.head), "main"))
    ):
        found.append(RESULT_MATCHES.violated("取り込みが成功したのに統合先が成果を含まない"))
    if integrating and not isinstance(integrated, dict) and lane_records.is_ancestor(world.repo, str(world.head), "main"):
        found.append(RESULT_MATCHES.violated(f"統合先が成果を含むのに、取り込みが失敗したと返した（{integrated}）"))
    left = [path.name for path in lane_records.lanes_root().glob(f"*/{lane_result.REPORTS}/{LANE_X}-*.json")]
    if left and not any(record["lane"] == LANE_X for record in records):
        found.append(RESULT_MATCHES.violated(f"回収したレーンの仕上がりの記録が、登録の場所に残った（{len(left)}件）"))
    return found


SETTLED_ONLY = Property(
    "処置を終えたWIだけを公開する",
    "公開範囲（最初の統合先の先端から候補まで）に処置を終えていないWIのコミットがあれば公開前の照合を通らず、全て終えていれば通る。判定は照合のコードを使わず、コミットの本文とWIの状態から求める",
    "WIの採否を終えていないレーンの変更が公開される。正しい公開が止まる",
)


def _publication_violations(world: World) -> list[str]:
    found = []
    passed = "処置を終えていないWIのコミットが公開前の照合を通った"
    if world.unsettled_publications:
        found.append(SETTLED_ONLY.violated(f"{passed}（{world.unsettled_publications}）"))
    candidate = git_repository.git_output(world.repo, "rev-parse", "main")
    if candidate != world.base:
        unsettled, checked = unsettled_wis(world, candidate), attempt_operation(lambda: check_publication(world, candidate))
        if unsettled and isinstance(checked, dict):
            found.append(SETTLED_ONLY.violated(f"{passed}（{unsettled}）"))
        if not unsettled and not isinstance(checked, dict):
            found.append(SETTLED_ONLY.violated(f"全てのWIの処置を終えた取り込みを公開前の照合が止めた（{checked}）"))
    return found


RELEASED = Property(
    "使い終えた枠を解放する",
    "作った会話が終わっても、使い終えた枠は他の会話の回収で解放される。今も担当するWIを別の会話が処理中（所有のあるprocessing）なら回収しない",
    "枠が誰にも回収されずに番号を占め続ける。処理中の作業場が消える",
)


def _release_violations(world: World, scenario: Scenario, returns: dict[str, Any], records: list[dict[str, Any]]) -> list[str]:
    found = []
    removed = [name for name, value in returns.items() if isinstance(value, dict) and LANE_X in value["removed"]]
    present = any(record["lane"] == LANE_X for record in records)
    if scenario.leased and (removed or not present):
        found.append(RELEASED.violated("割当のWIを別の会話が処理中なのに回収した"))
    if not scenario.leased and (len(removed) != 1 or present):
        found.append(RELEASED.violated(f"作った会話の外から使い終えた割当を回収できない（回収した主体{removed}）"))
    if world.integrated_report is not None:
        observed = retired_lane_metrics.read([world.integrated_report], time.time())
        if bool(removed) != bool(observed) or (observed is not None and observed[0].wi_count != 1):
            found.append(RELEASED.violated("有効に回収した記録から割当を復元できないか、保持中の割当を回収済みと表示した"))
    return found


CLAIMED = Property(
    "割り当てと処理中が一致する",
    "割り当てたWIのうち着手できるもの（冷却期限・回答などの待ちも採否の確定もなく、このレーンが渡して列にあるものでもないもの。シナリオのWIは全てこれに当たる）は、割り当てた会話が処理中にしている。どの割り当てにもないWIを、操作した会話が処理中のまま残さない（別の場所の会話が処理中にしたWIを除く）。判定は着手と返却のコードを使わず、登録とWIのファイルから求める",
    "別の場所から未割当に見えて同じWIを二重に処理する。担当のいないWIが処理中のまま残り、次の割り当てに出ない",
)


def _claim_violations(world: World, records: list[dict[str, Any]]) -> list[str]:
    found = []
    assigned = {name: world.creators[record["lane"]] for record in records for name in record["wis"]}
    for name in (WI_X, WI_Y, WI_Z):
        text = wi_entry_files.entry_path(world.notes, name).read_text(encoding="utf-8")
        owner = next((session for session in CONVERSATIONS.values() if f"session: {session}" in text), None)
        creator = assigned.get(name)
        if creator is not None and owner != creator:
            found.append(CLAIMED.violated(f"割り当てたWIを、割り当てた会話が処理中にしていない（{name}: 所有{owner}）"))
        if creator is None and owner is not None and f"host: {ELSEWHERE}" not in text:
            found.append(CLAIMED.violated(f"どの割り当てにも無いWIが処理中のまま残った（{name}: 所有{owner}）"))
    return found


def find_violations(world: World, scenario: Scenario, returns: dict[str, Any]) -> list[str]:
    records = _records()
    return [
        *_assignment_violations(scenario, returns, records),
        *(_addition_violations(returns, records) if scenario.key == "integrate-vs-add" else ()),
        *_placement_violations(scenario, returns, records),
        *_workspace_violations(world),
        *_integration_violations(world, scenario, returns, records),
        *_publication_violations(world),
        *(_release_violations(world, scenario, returns, records) if scenario.key.startswith("handover") else ()),
        *(_claim_violations(world, records) if scenario.queued else ()),
    ]
