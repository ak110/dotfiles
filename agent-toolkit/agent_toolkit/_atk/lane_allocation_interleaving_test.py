from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime
import itertools
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from typing import Any

import pytest
from pytilpack import modelcheck

from agent_toolkit._atk import (
    lane,
    lane_claims,
    lane_cleanup,
    lane_create,
    lane_integration,
    lane_merge_groups,
    lane_publication,
    lane_records,
    lane_result,
    lane_submit,
    lane_treatments,
    lane_worktree_cleanup,
    publisher,
    publisher_gate,
)
from agent_toolkit._atk.loop import retired_lane_metrics
from agent_toolkit._atk.wi import assignments, lease
from agent_toolkit._atk.wi.frontmatter import serialize_frontmatter
from agent_toolkit._common import state_paths
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS
from agent_toolkit._testing.interleaving_mutants import Mutant, Mutants, Swap

_X = "20261207-110000-001.md"
_Y = "20261207-110000-002.md"
_Z = "20261207-110000-003.md"
_LANE_X = "lane-20261207-110000-001"
_LANE_Y = "lane-20261207-110000-002"
pytestmark = pytest.mark.usefixtures("own_process_tree")
_EXHAUSTIVE = os.environ.get("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "") == "all"


def _actor() -> str:
    return threading.current_thread().name.removeprefix("modelcheck-")


@dataclasses.dataclass(frozen=True)
class _Scenario:
    key: str
    name: str
    limit: int
    prepared: tuple[str, ...]
    leased: bool = False
    wis: tuple[str, ...] = (_X,)
    queued: bool = False


_SCENARIOS = (
    _Scenario("limit", "上限1で、2つの会話が別々のWIの割当を作る", 1, ()),
    _Scenario("same-wi", "2つの会話が、同じWIを含む別々の割当を作る", 2, ()),
    _Scenario("reuse-vs-delete", "未処置の割当の再利用とcommitに、別の会話の回収が重なる", 2, ("lane",)),
    _Scenario(
        "partial-reuse-vs-delete",
        "一部のWIだけを統合した割当の再利用とcommitに、別の会話の回収が重なる",
        2,
        ("lane", "commit", "integrated", "partial"),
        wis=(_X, _Y),
    ),
    _Scenario(
        "handover",
        "全WIの採否を終えた割当を、作った会話の外の2つの会話が回収する",
        2,
        ("lane", "commit", "integrated", "settled"),
    ),
    _Scenario("handover-early", "handoverと同じ割当を、送信の後に早期回収する", 2, ("lane", "commit", "integrated", "settled")),
    _Scenario(
        "handover-leased",
        "handoverと同じ割当で、作った会話がWIを処理中のまま持つ",
        2,
        ("lane", "commit", "integrated", "settled"),
        leased=True,
    ),
    _Scenario("integrate-vs-delete", "統合に、別の会話の回収が重なる", 2, ("lane", "commit")),
    _Scenario(
        "resume-vs-delete", "採否の前で止まった取り込みの再開に、別の会話の回収が重なる", 2, ("lane", "commit", "landed")
    ),
    _Scenario("integrate-vs-add", "統合に、同じ割当へのWIの追加が重なる", 2, ("lane", "commit")),
    _Scenario("integrate-vs-publish", "統合に、公開前の照合が重なる", 2, ("lane", "commit")),
    _Scenario(
        "failed-reuse-vs-create",
        "統合先より先行して失敗する再開に、同じWIの割当の作成が重なる",
        2,
        ("lane", "commit", "integrated", "partial", "ahead"),
        wis=(_X, _Y),
    ),
    _Scenario(
        "returned-reuse-vs-delete",
        "残りのWIを成果なしで返した割当の再利用とcommitに、別の会話の回収が重なる",
        2,
        ("lane", "commit", "integrated", "partial", "returned"),
        wis=(_X, _Y),
    ),
    _Scenario("start-vs-elsewhere", "割当の作成に、別の場所の会話による同じWIの着手が重なる", 2, (), queued=True),
    _Scenario("discard-vs-create", "割当の破棄に、同じWIの割当の作成が重なる", 2, ("lane",), queued=True),
)
_ELSEWHERE = "elsewhere"
_CONVERSATIONS = {"A": "conversation-a", "B": "conversation-b", "C": "conversation-c"}


def _args(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    lane.build_parser(parser)
    return parser.parse_args(list(argv))


def _create_args(repo: pathlib.Path, assignment: str, *wis: str) -> argparse.Namespace:
    return _args(
        "create", "--repo", str(repo), "--base-branch", "main", "--lane", assignment, *(f"--wi={name}" for name in wis)
    )


@dataclasses.dataclass
class _World:
    repo: pathlib.Path
    state: pathlib.Path
    notes: pathlib.Path
    snapshot: pathlib.Path
    base: str
    head: str | None = None
    integrated_report: tuple[float, str, pathlib.Path] | None = None
    held: dict[tuple[str, str], str] = dataclasses.field(default_factory=dict)
    operations: dict[tuple[str, str], str] = dataclasses.field(default_factory=dict)
    creators: dict[str, str] = dataclasses.field(default_factory=dict)
    commits: dict[str, str] = dataclasses.field(default_factory=dict)
    worktrees: dict[str, pathlib.Path] = dataclasses.field(default_factory=dict)
    uncommitted: dict[str, pathlib.Path] = dataclasses.field(default_factory=dict)
    unsettled_publications: list[str] = dataclasses.field(default_factory=list)


def _instrument(monkeypatch: pytest.MonkeyPatch, world: _World) -> None:
    real_lane_locked, real_keyed = lane_records.lane_locked, lane_records._keyed_locked
    real_save, real_list, real_retire = lane_records.save, lane_records.list_resources, lane_records.retire_record
    real_report, real_sweep = lane_submit._save, lane_records.sweep
    real_prove, real_remove = lane_cleanup.lane_retirement.prove, lane_worktree_cleanup.remove_registered_worktree

    @contextlib.contextmanager
    def hold(key: tuple[str, str], label: str) -> Generator[None]:
        modelcheck.acquire(key, label=label)
        world.held[key] = _actor()
        try:
            yield
        finally:
            world.held.pop(key, None)
            modelcheck.release(key)

    @contextlib.contextmanager
    def lane_locked(
        path: pathlib.Path, *, operation: str = "試験の操作", blocking: bool = True
    ) -> Generator[lane_records.LaneLock]:
        key = ("lane-lock", path.stem)
        modelcheck.step(key, write=True, label=f"try-lock:{path.stem}")
        if key in world.held and (not blocking or world.operations[key] == lane_records.SUBMITTING):
            with real_lane_locked(path, operation=operation, blocking=blocking):
                raise AssertionError("使用中の割当の排他を取れた")
        with (
            hold(key, f"lock:{path.stem}"),
            real_lane_locked(path, operation=operation, blocking=blocking) as handle,
        ):
            world.operations[key] = operation
            try:
                yield handle
            finally:
                # 解放を手順にしないと、保持中に確かめる順序が、解放後に確かめる順序と同じとみなされて省かれる。
                # pyfltr: allow-comment(判断の理由)
                modelcheck.step(key, write=True, label=f"unlock:{path.stem}")

    @contextlib.contextmanager
    def keyed_locked(name: str) -> Generator[None]:
        kind = "placement" if "placement:" in name else "target"
        with hold(("keyed", name), f"lock:{kind}"), real_keyed(name):
            yield

    def save(path: pathlib.Path, record: dict[str, Any]) -> None:
        if path.parent.parent == lane_records.lanes_root():
            modelcheck.step(("records",), write=True, label=f"save:{path.stem}")
        real_save(path, record)

    def retire(path: pathlib.Path, lock: lane_records.LaneLock, *, receipt: pathlib.Path | None = None) -> None:
        modelcheck.step(("records",), write=True, label=f"retire:{path.stem}")
        real_retire(path, lock, receipt=receipt)

    def sweep() -> None:
        modelcheck.step(("records",), write=True, label="sweep")
        real_sweep()

    def list_resources() -> dict[str, Any]:
        modelcheck.step(("records",), write=False, label="list")
        return real_list()

    def prove(record: dict[str, Any], repo: pathlib.Path) -> dict[str, str]:
        modelcheck.step(("lane-branch",), write=False, label="prove")
        return real_prove(record, repo)

    def remove(repo: pathlib.Path, worktree: pathlib.Path, data: Any) -> None:
        modelcheck.step(("lane-branch",), write=True, label="remove-worktree")
        real_remove(repo, worktree, data)

    def report(path: pathlib.Path, output: dict[str, Any]) -> str:
        modelcheck.step(("records",), write=True, label="report")
        return real_report(path, output)

    monkeypatch.setattr(lane_submit, "_save", report)
    # 差し戻しの記録は、割当の登録のモジュールの中で同じ関数を呼ぶ。 pyfltr: allow-comment(判断の理由)
    for module in (lane_records, assignments):
        monkeypatch.setattr(module, "lane_locked", lane_locked)
        monkeypatch.setattr(module, "save", save)
        monkeypatch.setattr(module, "list_resources", list_resources)
    monkeypatch.setattr(lane_records, "_keyed_locked", keyed_locked)
    monkeypatch.setattr(lane_records, "retire_record", retire)
    monkeypatch.setattr(lane_records, "sweep", sweep)
    monkeypatch.setattr(lane_cleanup.lane_retirement, "prove", prove)
    monkeypatch.setattr(lane_worktree_cleanup, "remove_registered_worktree", remove)


def _leases(monkeypatch: pytest.MonkeyPatch, holders: dict[str, str]) -> None:
    now = datetime.datetime.now(datetime.UTC)
    recorded = lease.current_leases

    def current(notes: pathlib.Path, names: Any) -> dict[str, lease.Holder]:
        return recorded(notes, names) | {
            name: lease.Owner("id", lease.host_name(), lease.Kind.DELEGATE, holders[name], None, now)
            for name in names
            if name in holders
        }

    monkeypatch.setattr(lease, "current_leases", current)


def _owner(session: str) -> lease.Owner:
    context = lease.Context(supervisor_id=lambda: None, conversation_process=lambda _session: None)
    return lease.acquire(datetime.datetime.now(datetime.UTC), {"CLAUDE_CODE_SESSION_ID": session}, context)


def _queue(monkeypatch: pytest.MonkeyPatch) -> None:
    real_plan = lane_claims._plan

    def plan(*args: Any) -> lane_claims.Claims:
        modelcheck.step(("queue",), write=False, label="read-queue")
        return real_plan(*args)

    def transition(notes: pathlib.Path, *, action: str, filenames: list[str], **_options: Any) -> list[str]:
        modelcheck.step(("queue",), write=True, label=action)
        if (validate := _options.get("validate_start")) is not None and not validate():
            raise ValueError("割り当ての条件が変わった")
        session = _CONVERSATIONS.get(_actor(), _CONVERSATIONS["A"])
        if any(holder.session != session for holder in lease.current_leases(notes, filenames).values()):
            raise ValueError("別の着手が処理中")
        starting = action == "start-processing"
        for name in filenames:
            _write_wi(notes, name, "processing" if starting else "inbox", _owner(session) if starting else None)
        return filenames

    monkeypatch.setattr(lane_claims, "_plan", plan)
    monkeypatch.setattr(lane_claims.transitions, "transition_entries", transition)
    monkeypatch.setattr(lease, "remember", lambda *_args: None)


def _adding_before_the_lock(real: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    def create(args: argparse.Namespace, callers: frozenset[str]) -> dict[str, Any]:
        path = lane_records.find_records(args.lane)[0]
        record = json.loads(path.read_text(encoding="utf-8"))
        lane_records.save(path, record | {"wis": sorted(args.wi)})
        return real(args, callers)

    return create


def _held_by_the_creator(real: Callable[[dict[str, Any]], list[str]]) -> Callable[[dict[str, Any]], list[str]]:
    def processing_wis(record: dict[str, Any]) -> list[str]:
        creator = _CONVERSATIONS["A"]
        if record["lane"] == _LANE_X and _CONVERSATIONS.get(_actor(), creator) != creator:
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


def _write_wi(notes: pathlib.Path, name: str, state: str, owner: lease.Owner | None = None) -> None:
    data: dict[str, object] = {"target_repo": "github.com/test/repo", "type": "awi", "state": state}
    if owner is not None:
        data[lease.KEY] = owner.to_frontmatter()
    wi_entry_files.entry_path(notes, name).write_text(serialize_frontmatter(data, "\n# WI\n"), encoding="utf-8")


def _returned(notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    _write_wi(notes, name, "inbox")
    monkeypatch.setattr(lease, "starts_since", lambda _notes, _since: {})
    assert lane_records.record_returns({name}, time.time()) == [_LANE_X]


def _submit_args(head: str) -> argparse.Namespace:
    return _args("submit", "--lane", _LANE_X, "--reviewed-head", head)


def _landed(monkeypatch: pytest.MonkeyPatch, head: str) -> None:
    def stopped(*_args: Any) -> None:
        raise OSError("採否の前に停止")

    with monkeypatch.context() as patch:
        patch.setattr(lane_integration, "_finalize", stopped)
        with pytest.raises(OSError, match="採否の前に停止"):
            lane_submit.submit(_submit_args(head), frozenset({_CONVERSATIONS["A"]}))


def _prepare(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scenario: _Scenario) -> _World:
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_a, **_k: scenario.limit)
    _leases(monkeypatch, {_X: _CONVERSATIONS["A"]} if scenario.leased else {})
    _queue(monkeypatch)
    work = tmp_path / "work"
    repo = git_repository.init_repository(work / "repo", initial_branch="main", commit_message="初期状態")
    state = state_paths.state_dir()
    assert state.is_relative_to(tmp_path.parent), "状態の置き場所が試験の一時領域に隔離されていない"
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    git_repository.run_git(repo, "remote", "add", "origin", "https://github.com/test/repo.git")
    git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", base)
    notes = work / "notes"
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    processed = [_X] if {"partial", "settled"} & set(scenario.prepared) else []
    for name in (_X, _Y, _Z):
        state_name = "adopted" if name in processed and not scenario.leased else "inbox" if scenario.queued else "processing"
        _write_wi(notes, name, state_name)
    world = _World(repo, state, notes, tmp_path / "snapshot", base)
    script = "import pathlib, sys; p = pathlib.Path(sys.argv[1]); p.write_text(p.read_text().replace('processing', 'adopted'))"
    monkeypatch.setattr(
        lane_treatments,
        "commands",
        lambda row, *_args: (
            [[sys.executable, "-c", script, str(wi_entry_files.entry_path(notes, row["name"]))]]
            if row["treatment"] == "adopt"
            else []
        ),
    )
    if "lane" in scenario.prepared:
        created = lane_create.create(_create_args(repo, _LANE_X, *scenario.wis), frozenset({_CONVERSATIONS["A"]}))
        world.creators[_LANE_X] = _CONVERSATIONS["A"]
        if "commit" in scenario.prepared:
            worktree = pathlib.Path(created["worktree"])
            (worktree / "feature").write_text("成果\n", encoding="utf-8")
            world.head = git_repository.commit_all(worktree, f"取り込む成果\n\nWI: {_X}")
            if "landed" in scenario.prepared:
                _landed(monkeypatch, world.head)
            if "integrated" in scenario.prepared:
                git_repository.run_git(repo, "merge", "--ff-only", world.head)
            if processed:
                path = pathlib.Path(created["record_path"])
                record = json.loads(path.read_text(encoding="utf-8"))
                rows = [{"name": wi, "treatment": "done" if wi in processed else "untouched"} for wi in scenario.wis]
                record.update(
                    treatments=dict.fromkeys(processed, "done"),
                    integration={
                        "phase": "finalized",
                        "new_head": world.head,
                        "integrated_head": world.head,
                        "input": {"target": str(repo), "branch": "main", "wis": rows},
                    },
                )
                if scenario.key.startswith("handover"):
                    now = int(time.time())
                    record["lane_started_at"] = now - 20
                    record["integration"]["finalization_values"] = {"completed_at": now - 10}
                    reports = lane_result.reports_directory(path)
                    reports.mkdir(exist_ok=True)
                    stamp = now - 5
                    report = reports / f"{_LANE_X}-{stamp * 1_000_000_000}-integrated.json"
                    report.write_text(
                        json.dumps(
                            {
                                "lane_id": _LANE_X,
                                "phase": "integrated",
                                "head": world.head,
                                "integrated_head": world.head,
                                "summary": "試験で取り込みを確定",
                            }
                        ),
                        encoding="utf-8",
                    )
                    world.integrated_report = (stamp, "integrated", report)
                lane_records.save(path, record)
            if "returned" in scenario.prepared:
                _returned(notes, monkeypatch, _Y)
            if "ahead" in scenario.prepared:
                (worktree / "pending").write_text("取り込みを待つ成果\n", encoding="utf-8")
                world.head = git_repository.commit_all(worktree, "取り込みを待つ成果")
    shutil.copytree(work, world.snapshot / "work", symlinks=True)
    if state.exists():
        shutil.copytree(state, world.snapshot / "state", symlinks=True)
    return world


def _restore(world: _World) -> None:
    for live, saved in ((world.repo.parent, world.snapshot / "work"), (world.state, world.snapshot / "state")):
        shutil.rmtree(live, ignore_errors=True)
        if saved.exists():
            shutil.copytree(saved, live, symlinks=True)
    world.held.clear()
    world.commits.clear()
    world.worktrees.clear()
    world.uncommitted.clear()
    world.unsettled_publications.clear()


def _attempt(operation: Callable[[], Any]) -> Any:
    try:
        return operation()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return error


def _actors(world: _World, scenario: _Scenario) -> dict[str, Callable[[], Any]]:
    repo = world.repo

    def create(name: str, assignment: str, *wis: str) -> Callable[[], Any]:
        def run() -> Any:
            result = _attempt(
                lambda: lane_create.create(_create_args(repo, assignment, *wis), frozenset({_CONVERSATIONS[name]}))
            )
            if isinstance(result, dict) and not result.get("reused"):
                world.creators.setdefault(assignment, _CONVERSATIONS[name])
            return result

        return run

    def delete(name: str) -> Callable[[], Any]:
        def run() -> Any:
            found = lane_records.find_records(_LANE_X)
            if not found:
                return {"removed": [], "retained": []}
            return _attempt(
                lambda: lane_cleanup.cleanup(
                    frozenset({_CONVERSATIONS[name]}), target=found[0], early=scenario.key == "handover-early"
                )
            )

        return run

    def reuse_and_commit() -> Any:
        result = create("A", _LANE_X, *scenario.wis)()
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
        world.commits["A"] = git_repository.commit_all(worktree, f"引き継いだ作業\n\nWI: {_Y}")
        world.uncommitted.pop("A")
        return result

    def integrate() -> Any:
        return _attempt(lambda: lane_submit.submit(_submit_args(str(world.head)), frozenset({_CONVERSATIONS["A"]})))

    def publish() -> Any:
        modelcheck.step(("records",), write=False, label="publish-read")
        candidate = git_repository.git_output(repo, "rev-parse", "main")
        modelcheck.step(("records",), write=False, label="publish-check")
        result = _attempt(lambda: _publication(world, candidate))
        if isinstance(result, dict):
            world.unsettled_publications.extend(_unsettled(world, candidate))
        return result

    def discard() -> Any:
        return _attempt(
            lambda: lane_cleanup.cleanup(
                frozenset({_CONVERSATIONS["A"]}), target=lane_records.find_records(_LANE_X)[0], discard=True
            )
        )

    def start_elsewhere() -> Any:
        modelcheck.step(("queue",), write=True, label="start-elsewhere")
        if "state: inbox" not in wi_entry_files.entry_path(world.notes, _X).read_text(encoding="utf-8"):
            return ValueError("処理中のため着手できない")
        _write_wi(world.notes, _X, "processing", dataclasses.replace(_owner(_CONVERSATIONS["C"]), host=_ELSEWHERE))
        return {_ELSEWHERE: True}

    match scenario.key:
        case "start-vs-elsewhere":
            return {"A": create("A", _LANE_X, _X, _Y), "C": start_elsewhere}
        case "discard-vs-create":
            return {"A": discard, "B": create("B", _LANE_Y, _X)}
        case "limit":
            return {"A": create("A", _LANE_X, _X), "B": create("B", _LANE_Y, _Y)}
        case "same-wi":
            return {"A": create("A", _LANE_X, _X), "B": create("B", _LANE_Y, _Y, _X)}
        case "reuse-vs-delete" | "partial-reuse-vs-delete" | "returned-reuse-vs-delete":
            return {"A": reuse_and_commit, "B": delete("B")}
        case "handover" | "handover-leased" | "handover-early":
            return {"B": delete("B"), "C": delete("C")}
        case "integrate-vs-delete" | "resume-vs-delete":
            return {"A": integrate, "B": delete("B")}
        case "integrate-vs-add":
            return {"A": integrate, "B": create("B", _LANE_X, _X, _Y)}
        case "integrate-vs-publish":
            return {"A": integrate, "B": publish}
        case "failed-reuse-vs-create":
            return {"A": create("A", _LANE_X, _Z), "B": create("B", _LANE_Y, _Z)}
    raise AssertionError(scenario.key)


def _publication(world: _World, candidate: str) -> lane_publication.Publication:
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


def _unsettled(world: _World, candidate: str) -> list[str]:
    log = git_repository.git_output(world.repo, "log", "--format=%B", f"{world.base}..{candidate}")
    names = {line.removeprefix("WI: ") for line in log.splitlines() if line.startswith("WI: ")}
    return sorted(
        name
        for name in names
        if "state: adopted" not in wi_entry_files.entry_path(world.notes, name).read_text(encoding="utf-8")
    )


def _label(value: Any) -> str:
    if not isinstance(value, dict):
        return "拒否"
    if _ELSEWHERE in value:
        return "別の場所で着手"
    if "settlement" in str(value.get("wis")):
        return "公開可"
    if "removed" in value:
        return "回収" if value["removed"] else "保持"
    if "phase" in value:
        return f"取り込み{value['phase']}"
    return "再利用" if value.get("reused") else "作成"


def _records() -> list[dict[str, Any]]:
    return [entry["record"] for entry in lane_records.list_resources()["records"]]


def _reachable(repo: pathlib.Path, oid: str) -> bool:
    return bool(git_repository.git_output(repo, "for-each-ref", "--contains", oid, "refs/heads"))


def _violations(world: _World, scenario: _Scenario, returns: dict[str, Any]) -> list[str]:
    found = []
    records = _records()
    for name in (_X, _Y, _Z):
        pending = [
            record["lane"]
            for record in records
            if name in record.get("wis", [])
            and record.get("treatments", {}).get(name) not in {"adopt", "reject", "return", "done"}
        ]
        if len(pending) > 1:
            found.append(f"性質1: 同じWIを2つの割当が持つ（{name}: {pending}）")
    if scenario.key == "failed-reuse-vs-create" and not isinstance(returns.get("A"), dict):
        kept = [record.get("wis") for record in records if record["lane"] == _LANE_X]
        if kept != [sorted(scenario.wis)]:
            found.append(f"性質1: 失敗した作成が割当のWIを変えたまま残した（{kept}）")
    if scenario.key == "integrate-vs-add":
        expected = [_X, _Y] if isinstance(returns.get("B"), dict) else [_X]
        kept = [record.get("wis") for record in records]
        if kept != [expected]:
            found.append(f"性質16: 追加の結果と割当のWIが食い違う（{kept}）")
        if any(_Y in record.get("treatments", {}) for record in records):
            found.append("性質16: 足したWIを、処置していないのに処置済みにした")
    outside = [record["display_lane"] for record in records if int(record["display_lane"][5:7]) > scenario.limit]
    if outside:
        found.append(f"性質2: 上限{scenario.limit}の外の番号へ配置した（{outside}）")
    if scenario.key in {"limit", "same-wi"} and not any(isinstance(value, dict) for value in returns.values()):
        found.append("性質2: 空きがあるのにどの作成も成功しない")
    for name, oid in world.commits.items():
        if not _reachable(world.repo, oid):
            found.append(f"性質3: {name}の未取り込みのcommit {oid[:12]}がどのbranchからも辿れない")
    for name, worktree in world.worktrees.items():
        oid = world.commits.get(name)
        if not worktree.is_dir() and not (oid and lane_records.is_ancestor(world.repo, oid, "main")):
            found.append(f"性質3: 作成・再利用が成功した{name}の作業ツリーを、成果の取り込み前に回収した")
    for name, work in world.uncommitted.items():
        if not work.is_file():
            found.append(f"性質3: {name}の未commitの変更を失った")
    if world.head is not None and not _reachable(world.repo, world.head):
        found.append("性質4: レーンの成果のcommitがどのbranchからも辿れない")
    integrated = returns.get("A")
    integrating = scenario.key.startswith("integrate-vs-") or scenario.key == "resume-vs-delete"
    if (
        integrating
        and isinstance(integrated, dict)
        and (integrated.get("phase") != "integrated" or not lane_records.is_ancestor(world.repo, str(world.head), "main"))
    ):
        found.append("性質4: 取り込みが成功したのに統合先が成果を含まない")
    if integrating and not isinstance(integrated, dict) and lane_records.is_ancestor(world.repo, str(world.head), "main"):
        found.append(f"性質4: 統合先が成果を含むのに、取り込みが失敗したと返した（{integrated}）")
    left = [path.name for path in lane_records.lanes_root().glob(f"*/{lane_result.REPORTS}/{_LANE_X}-*.json")]
    if left and not any(record["lane"] == _LANE_X for record in records):
        found.append(f"性質4: 回収したレーンの仕上がりの記録が、登録の場所に残った（{len(left)}件）")
    if world.unsettled_publications:
        found.append(f"性質6: 処置を終えていないWIのcommitが公開前の照合を通った（{world.unsettled_publications}）")
    candidate = git_repository.git_output(world.repo, "rev-parse", "main")
    if candidate != world.base:
        unsettled, checked = _unsettled(world, candidate), _attempt(lambda: _publication(world, candidate))
        if unsettled and isinstance(checked, dict):
            found.append(f"性質6: 処置を終えていないWIのcommitが公開前の照合を通った（{unsettled}）")
        if not unsettled and not isinstance(checked, dict):
            found.append(f"性質6: 全てのWIの処置を終えた取り込みを公開前の照合が止めた（{checked}）")
    if scenario.key.startswith("handover"):
        removed = [name for name, value in returns.items() if isinstance(value, dict) and _LANE_X in value["removed"]]
        present = any(record["lane"] == _LANE_X for record in records)
        if scenario.leased and (removed or not present):
            found.append("性質5: 割当のWIを別の会話が処理中なのに回収した")
        if not scenario.leased and (len(removed) != 1 or present):
            found.append(f"性質5: 作った会話の外から使い終えた割当を回収できない（回収した主体{removed}）")
        if world.integrated_report is not None:
            observed = retired_lane_metrics.read([world.integrated_report], time.time())
            if bool(removed) != bool(observed) or (observed is not None and observed[0].wi_count != 1):
                found.append("性質5: 有効に回収した記録から割当を復元できないか、保持中の割当を回収済みと表示した")
    if scenario.queued:
        found += _claim_violations(world, records)
    return found


def _claim_violations(world: _World, records: list[dict[str, Any]]) -> list[str]:
    found = []
    assigned = {name: world.creators[record["lane"]] for record in records for name in record["wis"]}
    for name in (_X, _Y, _Z):
        text = wi_entry_files.entry_path(world.notes, name).read_text(encoding="utf-8")
        owner = next((session for session in _CONVERSATIONS.values() if f"session: {session}" in text), None)
        creator = assigned.get(name)
        if creator is not None and owner != creator:
            found.append(f"性質7: 割り当てたWIを、割り当てた会話が処理中にしていない（{name}: 所有{owner}）")
        if creator is None and owner is not None and f"host: {_ELSEWHERE}" not in text:
            found.append(f"性質7: どの割り当てにも無いWIが処理中のまま残った（{name}: 所有{owner}）")
    return found


def _check(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scenario: _Scenario
) -> dict[str, Any]:
    world = _prepare(tmp_path, monkeypatch, scenario)
    MUTANTS.apply(request)
    _instrument(monkeypatch, world)
    explorer = modelcheck.ThreadExplorer(
        _actors(world, scenario), lambda: _restore(world), step_timeout=60.0, count_equivalent=False
    )
    started = time.perf_counter()
    runs = 0
    outcomes: dict[str, int] = {}
    violations: dict[str, str] = {}
    for result in explorer:
        if result.equivalent:
            continue
        runs += 1
        assert not result.exceptions, f"{scenario.key}: 主体が例外で終わった: {result.exceptions!r}、順序: {result.schedule}"
        assert not result.deadlock, f"{scenario.key}: 主体が止まったまま終わった: {result.blocked}"
        outcome = "、".join(f"{name}={_label(value)}" for name, value in sorted(result.returns.items()))
        if world.commits:
            outcome += "、commitあり"
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        for violation in _violations(world, scenario, result.returns):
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
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scenario: _Scenario
) -> None:
    report = _check(request, tmp_path, monkeypatch, scenario)
    summary = (
        f"{scenario.key}（{scenario.name}）: 順序{report['runs']}通り、{report['seconds']:.1f}秒、"
        f"結果{dict(sorted(report['outcomes'].items()))}、違反: {sorted(report['violations']) or 'なし'}"
    )
    print(summary)
    for violation, schedule in sorted(report["violations"].items()):
        print(f"  {violation}: {schedule}")
    assert not report["violations"], summary


_REPO = "github.com/test/repo"
_FIRST = publisher.Publisher("host", "user", "Windows")
_SECOND = publisher.Publisher("host", "user", "Linux")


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
        return publisher._save(roots[_actor()] / "settings.json", _REPO, _FIRST if _actor() == "A" else _SECOND, initial=True)

    explorer = modelcheck.ThreadExplorer({"A": register, "B": register}, restore, step_timeout=60.0, count_equivalent=False)
    runs = 0
    for result in explorer:
        if result.equivalent:
            continue
        assert not result.exceptions and not result.deadlock, (result.exceptions, result.schedule)
        runs += 1
        tracked = publisher._path(tmp_path / "settings.json", _REPO).relative_to(tmp_path)
        saved = publisher.Publisher(**json.loads(git_repository.git_output(origin, "show", f"main:{tracked.as_posix()}")))
        assert saved in (_FIRST, _SECOND) and set(result.returns.values()) == {saved}, (
            f"性質8: 公開担当が一致しない {result.schedule}"
        )
    assert explorer.outcome is modelcheck.Outcome.EXHAUSTIVE and runs == 6
    print(f"同時登録: 順序{runs}通り")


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
            assert passed == (place == owner), f"性質9: 移転と取り込み判定が一致しない {order=} {event=}"
    print("移転と取り込み判定: 順序6通り")


def _extend_group(request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_records, "foreign_holders", lambda *_args: {})
    MUTANTS.apply(request)
    text = serialize_frontmatter(
        {"target_repo": _REPO, "state": "processing", "type": "awi", "merge_branch": "topic"}, "\n# WI\n"
    )
    assigned = dict.fromkeys((_X, _Y), text)
    for position in range(3):
        notes = tmp_path / str(position)
        for name in assigned:
            wi_entry_files.entry_path(notes, name).write_text(text, encoding="utf-8")
        events = ["assign", "integrate"]
        events.insert(position, "extend")
        for i, event in enumerate(events):
            if event == "extend":
                wi_entry_files.entry_path(notes, _Z).write_text(text, encoding="utf-8")
                continue
            try:
                if event == "assign":
                    lane_claims._snapshot(notes, list(assigned), frozenset())
                else:
                    lane_merge_groups.require_complete(notes, assigned)
            except ValueError as exc:
                assert _Z in str(exc) and position < i
                break
            else:
                assert i < position, f"性質10: 組の不足を見逃した {position=}"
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
            "conversation-owner",
            "操作する会話がレーンを作った会話と違えば、保持の理由を返す。",
            "性質5: 作った会話の外から使い終えた割当を回収できない",
            (Swap(lane_records, "processing_wis", _held_by_the_creator),),
            ("test_every_interleaving_keeps_lane_allocation_contract[handover]",),
        ),
        Mutant(
            "result-reads-worktree",
            "取り込みの排他を離した後に、作業ツリーの存在を求める。",
            "性質4: 統合先が成果を含むのに、取り込みが失敗したと返した",
            (Swap(lane_submit, "submit", _reading_the_worktree),),
            ("test_every_interleaving_keeps_lane_allocation_contract[integrate-vs-delete]",),
        ),
        Mutant(
            "report-after-release",
            "仕上がりの記録を、排他を離した後に保存する。",
            "性質4: 回収したレーンの仕上がりの記録が、登録の場所に残った",
            (
                Swap(lane_submit, "submit", _saving_late),
                Swap(lane_submit, "_save", _postponed),
            ),
            ("test_every_interleaving_keeps_lane_allocation_contract[resume-vs-delete]",),
        ),
        Mutant(
            "add-before-lock",
            "割当の排他を取る前に、足すWIを登録へ書く。",
            "性質16: 追加の結果と割当のWIが食い違う",
            (Swap(lane_create, "create", _adding_before_the_lock),),
            ("test_every_interleaving_keeps_lane_allocation_contract[integrate-vs-add]",),
        ),
        Mutant(
            "publication-ignores-state",
            "WIの状態と記録を読まずに、全て採用済みとする。",
            "性質6: 処置を終えていないWIのcommitが公開前の照合を通った",
            (Swap(lane_publication, "_settlement", lambda _real: lambda *_args: "adopted"),),
            ("test_every_interleaving_keeps_lane_allocation_contract[integrate-vs-publish]",),
        ),
        Mutant(
            "claim-ignores-holder",
            "割り当ての時に、別の会話や場所の所有を見ない。",
            "性質7: 割り当てたWIを、割り当てた会話が処理中にしていない",
            (Swap(lane_records, "foreign_holders", lambda _real: lambda *_args: {}),),
            ("test_every_interleaving_keeps_lane_allocation_contract[start-vs-elsewhere]",),
        ),
        Mutant(
            "discard-keeps-started",
            "回収した割り当てのWIを、着手前へ戻さない。",
            "性質7: どの割り当てにも無いWIが処理中のまま残った",
            (Swap(lane_claims, "release", lambda _real: lambda *_args: []),),
            ("test_every_interleaving_keeps_lane_allocation_contract[discard-vs-create]",),
        ),
        Mutant(
            "claim-local",
            "公開担当の初回登録の後に、共有先を見ずに自分の場所を返す。",
            "性質8: 公開担当が一致しない",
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
        ),
        Mutant(
            "stale-publisher",
            "公開担当の移転の後も、旧担当を返す。",
            "性質9: 移転と取り込み判定が一致しない",
            (Swap(publisher, "claim_publisher", lambda _real: lambda _repo: _FIRST),),
            ("test_publisher_order[move]",),
        ),
        Mutant(
            "partial-group",
            "同じ枝を指すWIの組の不足を、常に空とする。",
            "性質10: 組の不足を見逃した",
            (Swap(lane_merge_groups, "missing", lambda _real: lambda *_args: {}),),
            ("test_publisher_order[group]",),
        ),
    ),
    {"AGENT_TOOLKIT_LANE_INTERLEAVINGS": "all"},
)
