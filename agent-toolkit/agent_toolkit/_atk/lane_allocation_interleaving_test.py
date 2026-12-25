from __future__ import annotations

import argparse
import dataclasses
import itertools
import json
import os
import pathlib
import shutil
import time
from collections.abc import Callable
from typing import Any

import pytest
from pytilpack import modelcheck

from agent_toolkit._atk import (
    lane_claims,
    lane_cleanup,
    lane_create,
    lane_merge_groups,
    lane_publication,
    lane_records,
    lane_submit,
    publisher,
    publisher_gate,
)
from agent_toolkit._atk.wi.frontmatter import serialize_frontmatter
from agent_toolkit._testing import git_repository, lane_allocation_judgment_support, wi_entry_files
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS
from agent_toolkit._testing.interleaving_mutants import Mutant, Mutants, Swap
from agent_toolkit._testing.interleaving_properties import Property, completed
from agent_toolkit._testing.lane_allocation_judgment_support import (
    ADDED_OR_REFUSED,
    CLAIMED,
    RELEASED,
    RESULT_MATCHES,
    SETTLED_ONLY,
    WITHIN_LIMIT,
    attempt_operation,
    check_publication,
    find_violations,
    unsettled_wis,
)
from agent_toolkit._testing.lane_allocation_world_support import (
    CONVERSATIONS,
    ELSEWHERE,
    LANE_X,
    LANE_Y,
    WI_X,
    WI_Y,
    WI_Z,
    Scenario,
    World,
    acting,
    create_arguments,
    instrument_lanes,
    new_owner,
    prepare_world,
    restore_world,
    submit_arguments,
    write_wi,
)

pytestmark = pytest.mark.usefixtures("own_process_tree")
_EXHAUSTIVE = os.environ.get("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "") == "all"
_SCENARIOS = (
    Scenario("limit", "上限1で、2つの会話が別々のWIの割当を作る", 1, ()),
    Scenario("limit-surplus", "上限1で、2つの会話が別々のWIの余り枠の割当を作る", 1, ()),
    Scenario("limit-apart", "上限1で、通常の割当と余り枠の割当の作成が重なる", 1, ()),
    Scenario("same-wi", "2つの会話が、同じWIを含む別々の割当を作る", 2, ()),
    Scenario("reuse-vs-delete", "未処置の割当の再利用とcommitに、別の会話の回収が重なる", 2, ("lane",)),
    Scenario(
        "partial-reuse-vs-delete",
        "一部のWIだけを統合した割当の再利用とcommitに、別の会話の回収が重なる",
        2,
        ("lane", "commit", "integrated", "partial"),
        wis=(WI_X, WI_Y),
    ),
    Scenario(
        "handover",
        "全WIの採否を終えた割当を、作った会話の外の2つの会話が回収する",
        2,
        ("lane", "commit", "integrated", "settled"),
    ),
    Scenario("handover-early", "handoverと同じ割当を、送信の後に早期回収する", 2, ("lane", "commit", "integrated", "settled")),
    Scenario(
        "handover-leased",
        "handoverと同じ割当で、作った会話がWIを処理中のまま持つ",
        2,
        ("lane", "commit", "integrated", "settled"),
        leased=True,
    ),
    Scenario("integrate-vs-delete", "統合に、別の会話の回収が重なる", 2, ("lane", "commit")),
    Scenario("resume-vs-delete", "採否の前で止まった取り込みの再開に、別の会話の回収が重なる", 2, ("lane", "commit", "landed")),
    Scenario("integrate-vs-add", "統合に、同じ割当へのWIの追加が重なる", 2, ("lane", "commit")),
    Scenario("integrate-vs-publish", "統合に、公開前の照合が重なる", 2, ("lane", "commit")),
    Scenario(
        "failed-reuse-vs-create",
        "統合先より先行して失敗する再開に、同じWIの割当の作成が重なる",
        2,
        ("lane", "commit", "integrated", "partial", "ahead"),
        wis=(WI_X, WI_Y),
    ),
    Scenario(
        "returned-reuse-vs-delete",
        "残りのWIを成果なしで返した割当の再利用とcommitに、別の会話の回収が重なる",
        2,
        ("lane", "commit", "integrated", "partial", "returned"),
        wis=(WI_X, WI_Y),
    ),
    Scenario("start-vs-elsewhere", "割当の作成に、別の場所の会話による同じWIの着手が重なる", 2, (), queued=True),
    Scenario("discard-vs-create", "割当の破棄に、同じWIの割当の作成が重なる", 2, ("lane",), queued=True),
)


def _one_more(real: Callable[..., range]) -> Callable[..., range]:
    def numbers(*arguments: Any) -> range:
        found = real(*arguments)
        return range(found.start, found.stop + 1)

    return numbers


def _adding_before_the_lock(real: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    def create(args: argparse.Namespace, callers: frozenset[str]) -> dict[str, Any]:
        path = lane_records.find_records(args.lane)[0]
        record = json.loads(path.read_text(encoding="utf-8"))
        lane_records.save(path, record | {"wis": sorted(args.wi)})
        return real(args, callers)

    return create


def _held_by_the_creator(real: Callable[[dict[str, Any]], list[str]]) -> Callable[[dict[str, Any]], list[str]]:
    def processing_wis(record: dict[str, Any]) -> list[str]:
        creator = CONVERSATIONS["A"]
        if record["lane"] == LANE_X and CONVERSATIONS.get(acting(), creator) != creator:
            return [f"所有する会話{creator}の割当"]
        return real(record)

    return processing_wis


def _reading_the_worktree(real: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    def submit(args: argparse.Namespace, callers: frozenset[str]) -> dict[str, Any]:
        record = json.loads(lane_submit.registration(args.lane, args.repo).read_text(encoding="utf-8"))
        result = real(args, callers)
        modelcheck.step(("lane-branch",), write=False, label="read-worktree")
        lane_records.require_worktree(record)
        return result

    return submit


_LATE_REPORTS: list[Callable[[], str]] = []


def _saving_late(real: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    def submit(args: argparse.Namespace, callers: frozenset[str]) -> dict[str, Any]:
        result = real(args, callers)
        while _LATE_REPORTS:
            modelcheck.step(("records",), write=True, label="report-late")
            _LATE_REPORTS.pop()()
        return result

    return submit


def _postponed(real: Callable[[pathlib.Path, dict[str, Any]], str]) -> Callable[[pathlib.Path, dict[str, Any]], str]:
    def save(path: pathlib.Path, output: dict[str, Any]) -> str:
        _LATE_REPORTS.append(lambda: real(path, output))
        return "排他を離した後に保存する"

    return save


def _actors(world: World, scenario: Scenario) -> dict[str, Callable[[], Any]]:
    repo = world.repo

    def create(name: str, assignment: str, *wis: str, surplus: bool = False) -> Callable[[], Any]:
        def run() -> Any:
            result = attempt_operation(
                lambda: lane_create.create(
                    create_arguments(repo, assignment, *wis, surplus=surplus), frozenset({CONVERSATIONS[name]})
                )
            )
            if isinstance(result, dict) and not result.get("reused"):
                world.creators.setdefault(assignment, CONVERSATIONS[name])
            return result

        return run

    def delete(name: str) -> Callable[[], Any]:
        def run() -> Any:
            found = lane_records.find_records(LANE_X)
            if not found:
                return {"removed": [], "retained": []}
            return attempt_operation(
                lambda: lane_cleanup.cleanup(
                    frozenset({CONVERSATIONS[name]}), target=found[0], early=scenario.key == "handover-early"
                )
            )

        return run

    def reuse_and_commit() -> Any:
        result = create("A", LANE_X, *scenario.wis)()
        if not isinstance(result, dict):
            return result
        worktree = pathlib.Path(result["worktree"])
        world.worktrees["A"] = worktree
        modelcheck.step(("lane-branch",), write=True, label="write")
        if not worktree.is_dir():
            return result
        work = worktree / "next"
        work.write_text("引き継いだ作業\n", encoding="utf-8")
        world.uncommitted["A"] = work
        modelcheck.step(("lane-branch",), write=True, label="commit")
        if not work.is_file():
            return result
        world.commits["A"] = git_repository.commit_all(worktree, f"引き継いだ作業\n\nWI: {WI_Y}")
        world.uncommitted.pop("A")
        return result

    def integrate() -> Any:
        return attempt_operation(lambda: lane_submit.submit(submit_arguments(str(world.head)), frozenset({CONVERSATIONS["A"]})))

    def publish() -> Any:
        modelcheck.step(("records",), write=False, label="publish-read")
        candidate = git_repository.git_output(repo, "rev-parse", "main")
        modelcheck.step(("records",), write=False, label="publish-check")
        result = attempt_operation(lambda: check_publication(world, candidate))
        if isinstance(result, dict):
            world.unsettled_publications.extend(unsettled_wis(world, candidate))
        return result

    def discard() -> Any:
        return attempt_operation(
            lambda: lane_cleanup.cleanup(
                frozenset({CONVERSATIONS["A"]}), target=lane_records.find_records(LANE_X)[0], discard=True
            )
        )

    def start_elsewhere() -> Any:
        modelcheck.step(("queue",), write=True, label="start-elsewhere")
        if "state: inbox" not in wi_entry_files.entry_path(world.notes, WI_X).read_text(encoding="utf-8"):
            return ValueError("処理中のため着手できない")
        write_wi(world.notes, WI_X, "processing", dataclasses.replace(new_owner(CONVERSATIONS["C"]), host=ELSEWHERE))
        return {ELSEWHERE: True}

    match scenario.key:
        case "start-vs-elsewhere":
            return {"A": create("A", LANE_X, WI_X, WI_Y), "C": start_elsewhere}
        case "discard-vs-create":
            return {"A": discard, "B": create("B", LANE_Y, WI_X)}
        case "limit":
            return {"A": create("A", LANE_X, WI_X), "B": create("B", LANE_Y, WI_Y)}
        case "limit-surplus":
            return {"A": create("A", LANE_X, WI_X, surplus=True), "B": create("B", LANE_Y, WI_Y, surplus=True)}
        case "limit-apart":
            return {"A": create("A", LANE_X, WI_X), "B": create("B", LANE_Y, WI_Y, surplus=True)}
        case "same-wi":
            return {"A": create("A", LANE_X, WI_X), "B": create("B", LANE_Y, WI_Y, WI_X)}
        case "reuse-vs-delete" | "partial-reuse-vs-delete" | "returned-reuse-vs-delete":
            return {"A": reuse_and_commit, "B": delete("B")}
        case "handover" | "handover-leased" | "handover-early":
            return {"B": delete("B"), "C": delete("C")}
        case "integrate-vs-delete" | "resume-vs-delete":
            return {"A": integrate, "B": delete("B")}
        case "integrate-vs-add":
            return {"A": integrate, "B": create("B", LANE_X, WI_X, WI_Y)}
        case "integrate-vs-publish":
            return {"A": integrate, "B": publish}
        case "failed-reuse-vs-create":
            return {"A": create("A", LANE_X, WI_Z), "B": create("B", LANE_Y, WI_Z)}
    raise AssertionError(scenario.key)


def _label(value: Any) -> str:
    if not isinstance(value, dict):
        return "拒否"
    if ELSEWHERE in value:
        return "別の場所で着手"
    if "settlement" in str(value.get("wis")):
        return "公開可"
    if "removed" in value:
        return "回収" if value["removed"] else "保持"
    if "phase" in value:
        return f"取り込み{value['phase']}"
    return "再利用" if value.get("reused") else "作成"


_STOPS = Property(
    "どの主体も止まらない",
    "どの順序でも、すべての主体が例外も待ち続けもせずに終わる（CLIが終了2で報告する失敗は結果として扱う）",
    "作成・取り込み・回収がロック待ちで止まる",
)


def _check(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scenario: Scenario
) -> dict[str, Any]:
    world = prepare_world(tmp_path, monkeypatch, scenario)
    MUTANTS.apply(request)
    instrument_lanes(monkeypatch, world)
    explorer = modelcheck.ThreadExplorer(
        _actors(world, scenario), lambda: restore_world(world), step_timeout=60.0, count_equivalent=False
    )
    started = time.perf_counter()
    runs = 0
    outcomes: dict[str, int] = {}
    violations: dict[str, str] = {}
    for result in completed(explorer, _STOPS):
        if result.equivalent:
            continue
        runs += 1
        assert not result.exceptions, _STOPS.violated(
            f"{scenario.key}で主体が例外で終わった: {result.exceptions!r}、順序: {result.schedule}"
        )
        assert not result.deadlock, _STOPS.violated(f"{scenario.key}で主体が止まったまま終わった: {result.blocked}")
        outcome = "、".join(f"{name}={_label(value)}" for name, value in sorted(result.returns.items()))
        if world.commits:
            outcome += "、commitあり"
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        for violation in find_violations(world, scenario, result.returns):
            violations.setdefault(violation, " → ".join(f"{step.actor}:{step.label}" for step in result.steps))
    assert explorer.outcome is modelcheck.Outcome.EXHAUSTIVE
    return {"runs": runs, "seconds": time.perf_counter() - started, "outcomes": outcomes, "violations": violations}


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(
            scenario,
            id=scenario.key,
            marks=(
                pytest.mark.skipif(
                    not _EXHAUSTIVE,
                    reason="実Gitの順序の列挙は重いため通常の試験から外す。実行方法は.claude/skills/lane-allocation-interleavings/SKILL.md",
                ),
                *HEAVY_SCENARIO_MARKS,
            ),
        )
        for scenario in _SCENARIOS
    ],
)
def test_every_interleaving_keeps_lane_allocation_contract(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scenario: Scenario
) -> None:
    report = _check(request, tmp_path, monkeypatch, scenario)
    summary = (
        f"{scenario.key}（{scenario.name}）: 順序{report['runs']}通り、{report['seconds']:.1f}秒、"
        f"結果{dict(sorted(report['outcomes'].items()))}、違反{len(report['violations'])}件"
    )
    print(summary)
    found = [f"{violation}。順序: {schedule}" for violation, schedule in sorted(report["violations"].items())]
    assert not found, "\n".join([summary, *found])


_REPO = "github.com/test/repo"
_FIRST = publisher.Publisher("host", "user", "Windows")
_SECOND = publisher.Publisher("host", "user", "Linux")
_ONE_PUBLISHER = Property(
    "公開担当の初回登録が一致する",
    "初回登録の両者の返却値と共有先の担当が一致する",
    "公開を2か所で始める",
)


def _concurrent_claims(request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    origin = git_repository.init_bare_repository(tmp_path / "origin")
    seed = git_repository.init_repository(
        tmp_path / "seed", initial_branch="main", origin=str(origin), commit_message="初期状態"
    )
    git_repository.run_git(seed, "push", "origin", "main")
    base = git_repository.git_output(seed, "rev-parse", "HEAD")
    roots = {name: tmp_path / name for name in ("A", "B")}

    def restore() -> None:
        git_repository.run_git(origin, "update-ref", "refs/heads/main", base)
        for path in roots.values():
            if path.exists():
                shutil.rmtree(path)
            git_repository.run_git(tmp_path, "clone", str(origin), str(path))

    real_send = publisher._send

    def send(*args: Any) -> None:
        modelcheck.step(("origin",), write=True, label="push")
        real_send(*args)

    monkeypatch.setattr(publisher, "_send", send)
    MUTANTS.apply(request)

    def register() -> publisher.Publisher:
        modelcheck.step(("origin",), write=True, label="pull")
        return publisher._save(roots[acting()] / "settings.json", _REPO, _FIRST if acting() == "A" else _SECOND, initial=True)

    explorer = modelcheck.ThreadExplorer({"A": register, "B": register}, restore, step_timeout=60.0, count_equivalent=False)
    runs = 0
    for result in completed(explorer, _STOPS):
        if result.equivalent:
            continue
        assert not result.exceptions and not result.deadlock, _STOPS.violated(
            f"初回登録が終わらない: {result.exceptions}、順序: {result.schedule}"
        )
        runs += 1
        tracked = publisher._path(tmp_path / "settings.json", _REPO).relative_to(tmp_path)
        saved = publisher.Publisher(**json.loads(git_repository.git_output(origin, "show", f"main:{tracked.as_posix()}")))
        assert saved in (_FIRST, _SECOND) and set(result.returns.values()) == {saved}, _ONE_PUBLISHER.violated(
            f"公開担当が一致しない {result.schedule}"
        )
    assert explorer.outcome is modelcheck.Outcome.EXHAUSTIVE and runs == 6
    print(f"同時登録: 順序{runs}通り")


_PUBLISHER_ONLY = Property(
    "担当の場所だけが取り込む",
    "取り込みの判定時に担当の場所だけが進む",
    "移転後も旧担当が取り込むか、新担当が止まる",
)


def _move_publisher(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(publisher_gate, "_caller", lambda: "service")
    monkeypatch.setattr(publisher, "here", lambda: place)
    monkeypatch.setattr(publisher, "claim_publisher", lambda _repo: owner)
    MUTANTS.apply(request)
    for order in itertools.permutations(("move", "old", "new")):
        owner = _FIRST
        for event in order:
            if event == "move":
                owner = _SECOND
                continue
            place = _FIRST if event == "old" else _SECOND
            try:
                publisher_gate.require_publisher(_REPO)
            except RuntimeError:
                passed = False
            else:
                passed = True
            assert passed == (place == owner), _PUBLISHER_ONLY.violated(f"移転と取り込み判定が一致しない {order=} {event=}")
    print("移転と取り込み判定: 順序6通り")


_WHOLE_GROUP = Property(
    "そろった組だけを取り込む",
    "その時点の組がそろう時だけ割当と取り込みの照合を通る",
    "未割当のWIの変更が混入する",
)


def _extend_group(request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_records, "foreign_holders", lambda *lane_arguments: {})
    MUTANTS.apply(request)
    text = serialize_frontmatter(
        {"target_repo": _REPO, "state": "processing", "type": "awi", "merge_branch": "topic"}, "\n# WI\n"
    )
    assigned = dict.fromkeys((WI_X, WI_Y), text)
    for position in range(3):
        notes = tmp_path / str(position)
        for name in assigned:
            wi_entry_files.entry_path(notes, name).write_text(text, encoding="utf-8")
        events = ["assign", "integrate"]
        events.insert(position, "extend")
        for i, event in enumerate(events):
            if event == "extend":
                wi_entry_files.entry_path(notes, WI_Z).write_text(text, encoding="utf-8")
                continue
            try:
                if event == "assign":
                    lane_claims._snapshot(notes, list(assigned), frozenset())
                else:
                    lane_merge_groups.require_complete(notes, assigned)
            except ValueError as exc:
                assert WI_Z in str(exc) and position < i, _WHOLE_GROUP.violated(f"組がそろうのに止めた {position=} {exc}")
                break
            else:
                assert i < position, _WHOLE_GROUP.violated(f"組の不足を見逃した {position=}")
    print("組の割当と取り込み: 順序3通り")


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(
            name,
            id=name,
            marks=(pytest.mark.skipif(not _EXHAUSTIVE, reason="公開担当と組の順序を列挙する"), *HEAVY_SCENARIO_MARKS),
        )
        for name in ("claim", "move", "group")
    ],
)
def test_publisher_order(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    if scenario == "claim":
        _concurrent_claims(request, tmp_path, monkeypatch)
    elif scenario == "move":
        _move_publisher(request, monkeypatch)
    else:
        _extend_group(request, tmp_path, monkeypatch)


MUTANTS = Mutants(
    "AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT",
    (
        Mutant(
            "shared-limit",
            "余り枠のレーンを、通常のレーンと同じ番号の範囲で数える。",
            WITHIN_LIMIT,
            (Swap(lane_create, "_numbers", lambda real: lambda repo, branch, _only, wis: real(repo, branch, None, wis)),),
            ("test_every_interleaving_keeps_lane_allocation_contract[limit-apart]",),
            detail="通常のレーンと余り枠のレーンが互いの空きを待った",
        ),
        Mutant(
            "past-limit",
            "上限より1つ多い番号まで配置する。",
            WITHIN_LIMIT,
            (Swap(lane_create, "_numbers", _one_more),),
            ("test_every_interleaving_keeps_lane_allocation_contract[limit-surplus]",),
            detail="上限1の外の番号へ配置した",
        ),
        Mutant(
            "conversation-owner",
            "操作する会話がレーンを作った会話と違えば、保持の理由を返す。",
            RELEASED,
            (Swap(lane_records, "processing_wis", _held_by_the_creator),),
            ("test_every_interleaving_keeps_lane_allocation_contract[handover]",),
            detail="作った会話の外から使い終えた割当を回収できない",
        ),
        Mutant(
            "result-reads-worktree",
            "取り込みの排他を離した後に、作業ツリーの存在を求める。",
            RESULT_MATCHES,
            (Swap(lane_submit, "submit", _reading_the_worktree),),
            ("test_every_interleaving_keeps_lane_allocation_contract[integrate-vs-delete]",),
            detail="統合先が成果を含むのに、取り込みが失敗したと返した",
        ),
        Mutant(
            "report-after-release",
            "仕上がりの記録を、排他を離した後に保存する。",
            RESULT_MATCHES,
            (
                Swap(lane_submit, "submit", _saving_late),
                Swap(lane_submit, "_save", _postponed),
            ),
            ("test_every_interleaving_keeps_lane_allocation_contract[resume-vs-delete]",),
            detail="回収したレーンの仕上がりの記録が、登録の場所に残った",
        ),
        Mutant(
            "add-before-lock",
            "割当の排他を取る前に、足すWIを登録へ書く。",
            ADDED_OR_REFUSED,
            (Swap(lane_create, "create", _adding_before_the_lock),),
            ("test_every_interleaving_keeps_lane_allocation_contract[integrate-vs-add]",),
            detail="追加の結果と割当のWIが食い違う",
        ),
        Mutant(
            "publication-ignores-state",
            "WIの状態と記録を読まずに、全て採用済みとする。",
            SETTLED_ONLY,
            (Swap(lane_publication, "_settlement", lambda _real: lambda *lane_arguments: "adopted"),),
            ("test_every_interleaving_keeps_lane_allocation_contract[integrate-vs-publish]",),
            detail="処置を終えていないWIのcommitが公開前の照合を通った",
        ),
        Mutant(
            "claim-ignores-holder",
            "割り当ての時に、別の会話や場所の所有を見ない。",
            CLAIMED,
            (Swap(lane_records, "foreign_holders", lambda _real: lambda *lane_arguments: {}),),
            ("test_every_interleaving_keeps_lane_allocation_contract[start-vs-elsewhere]",),
            detail="割り当てたWIを、割り当てた会話が処理中にしていない",
        ),
        Mutant(
            "discard-keeps-started",
            "回収した割り当てのWIを、着手前へ戻さない。",
            CLAIMED,
            (Swap(lane_claims, "release", lambda _real: lambda *lane_arguments: []),),
            ("test_every_interleaving_keeps_lane_allocation_contract[discard-vs-create]",),
            detail="どの割り当てにも無いWIが処理中のまま残った",
        ),
        Mutant(
            "claim-local",
            "公開担当の初回登録の後に、共有先を見ずに自分の場所を返す。",
            _ONE_PUBLISHER,
            (
                Swap(
                    publisher,
                    "_save",
                    lambda real: (
                        lambda settings, repo, owner, *, initial: real(settings, repo, owner, initial=initial) and owner
                    ),
                ),
            ),
            ("test_publisher_order[claim]",),
            detail="公開担当が一致しない",
        ),
        Mutant(
            "stale-publisher",
            "公開担当の移転の後も、旧担当を返す。",
            _PUBLISHER_ONLY,
            (Swap(publisher, "claim_publisher", lambda _real: lambda _repo: _FIRST),),
            ("test_publisher_order[move]",),
            detail="移転と取り込み判定が一致しない",
        ),
        Mutant(
            "partial-group",
            "同じブランチを指すWIの組の不足を、常に空とする。",
            _WHOLE_GROUP,
            (Swap(lane_merge_groups, "missing", lambda _real: lambda *lane_arguments: {}),),
            ("test_publisher_order[group]",),
            detail="組の不足を見逃した",
        ),
    ),
    {"AGENT_TOOLKIT_LANE_INTERLEAVINGS": "all"},
    judged_in=(lane_allocation_judgment_support,),
)
