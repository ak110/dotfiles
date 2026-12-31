from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime
import json
import pathlib
import shutil
import sys
import threading
import time
from collections.abc import Generator
from typing import Any

import pytest
from pytilpack import modelcheck

from agent_toolkit._atk import (
    lane,
    lane_claims,
    lane_cleanup,
    lane_create,
    lane_integration,
    lane_records,
    lane_result,
    lane_submit,
    lane_treatments,
    lane_worktree_cleanup,
)
from agent_toolkit._atk.wi import assignments, lease, sync
from agent_toolkit._atk.wi.frontmatter import serialize_frontmatter
from agent_toolkit._common import state_paths
from agent_toolkit._git import worktrees as git_worktrees
from agent_toolkit._testing import git_repository, wi_entry_files

WI_X = "20261207-110000-001.md"
WI_Y = "20261207-110000-002.md"
WI_Z = "20261207-110000-003.md"
LANE_X = "lane-20261207-110000-001"
LANE_Y = "lane-20261207-110000-002"


def acting() -> str:
    return threading.current_thread().name.removeprefix("modelcheck-")


@dataclasses.dataclass(frozen=True)
class Scenario:
    key: str
    name: str
    limit: int
    prepared: tuple[str, ...]
    leased: bool = False
    wis: tuple[str, ...] = (WI_X,)
    queued: bool = False


ELSEWHERE = "elsewhere"
CONVERSATIONS = {"A": "conversation-a", "B": "conversation-b", "C": "conversation-c"}


def lane_arguments(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    lane.build_parser(parser)
    return parser.parse_args(list(argv))


def create_arguments(repo: pathlib.Path, assignment: str, *wis: str, surplus: bool = False) -> argparse.Namespace:
    names = [f"--wi={name}" for name in wis]
    option = ["--subscription-only=claude"] if surplus else []
    return lane_arguments("create", "--repo", str(repo), "--base-branch", "main", "--lane", assignment, *names, *option)


@dataclasses.dataclass
class World:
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


def instrument_lanes(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    real_lane_locked, real_keyed = lane_records.lane_locked, lane_records._keyed_locked
    real_save, real_list, real_retire = lane_records.save, lane_records.list_resources, lane_records.retire_record
    real_report, real_sweep = lane_submit._save, lane_records.sweep
    real_prove, real_remove = lane_cleanup.lane_retirement.prove, lane_worktree_cleanup.remove_registered_worktree
    real_unchecked = git_worktrees.first_unchecked_path

    @contextlib.contextmanager
    def hold(key: tuple[str, str], label: str) -> Generator[None]:
        modelcheck.acquire(key, label=label)
        world.held[key] = acting()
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

    def unchecked(worktree: pathlib.Path, *, timeout: float) -> str | None:
        modelcheck.step(("lane-branch",), write=False, label="inspect-index")
        return real_unchecked(worktree, timeout=timeout)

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
    monkeypatch.setattr(git_worktrees, "first_unchecked_path", unchecked)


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


def new_owner(session: str) -> lease.Owner:
    context = lease.Context(supervisor_id=lambda: None, conversation_process=lambda _session: None)
    return lease.acquire(datetime.datetime.now(datetime.UTC), {"CLAUDE_CODE_SESSION_ID": session}, context)


class _UnlockedStorage(sync.Storage):
    @contextlib.contextmanager
    def mutation(
        self, private_notes: pathlib.Path, *, push_pending: bool = False, skip_push: bool = False
    ) -> Generator[sync.Mutation]:
        del push_pending
        yield sync.Mutation(private_notes, skip_push=skip_push)


def _queue(monkeypatch: pytest.MonkeyPatch) -> None:
    real_snapshot = lane_claims._snapshot
    read: dict[str, str] = {}

    def contents(notes: pathlib.Path) -> str:
        return "\0".join(path.read_text(encoding="utf-8") for path in sorted(notes.rglob("*.md")))

    def snapshot(notes: pathlib.Path, *args: Any) -> lane_claims.Claims:
        modelcheck.step(("queue",), write=False, label="read-queue")
        read[acting()] = contents(notes)
        return real_snapshot(notes, *args)

    def transition(notes: pathlib.Path, *, action: str, filenames: list[str], **_options: Any) -> list[str]:
        modelcheck.step(("queue",), write=True, label=action)
        # 読んだ後の別の場所の更新は、着手の送信の拒否で分かる。 pyfltr: allow-comment(判断の理由)
        if _options.get("held") is not None and contents(notes) != read[acting()]:
            raise ValueError("送信が拒否された")
        session = CONVERSATIONS.get(acting(), CONVERSATIONS["A"])
        if any(holder.session != session for holder in lease.current_leases(notes, filenames).values()):
            raise ValueError("別の着手が処理中")
        starting = action == "start-processing"
        for name in filenames:
            write_wi(notes, name, "processing" if starting else "inbox", new_owner(session) if starting else None)
        return filenames

    monkeypatch.setattr(lane_claims, "_snapshot", snapshot)
    monkeypatch.setattr(lane_claims, "_plan", snapshot)
    monkeypatch.setattr(sync, "DEFAULT_STORAGE", _UnlockedStorage())
    monkeypatch.setattr(lane_claims.transitions, "transition_entries", transition)
    monkeypatch.setattr(lease, "remember", lambda *lane_arguments: None)


def write_wi(notes: pathlib.Path, name: str, state: str, owner: lease.Owner | None = None) -> None:
    data: dict[str, object] = {"target_repo": "github.com/test/repo", "type": "awi", "state": state}
    if owner is not None:
        data[lease.KEY] = owner.to_frontmatter()
    wi_entry_files.entry_path(notes, name).write_text(serialize_frontmatter(data, "\n# WI\n"), encoding="utf-8")


def _returned(notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    write_wi(notes, name, "inbox")
    monkeypatch.setattr(lease, "starts_since", lambda _notes, _since: {})
    assert lane_records.record_returns({name}, time.time()) == [LANE_X]


def submit_arguments(head: str) -> argparse.Namespace:
    return lane_arguments("submit", "--lane", LANE_X, "--reviewed-head", head)


def _landed(monkeypatch: pytest.MonkeyPatch, head: str) -> None:
    def stopped(*lane_arguments: Any) -> None:
        raise OSError("採否の前に停止")

    with monkeypatch.context() as patch:
        patch.setattr(lane_integration, "_finalize", stopped)
        with pytest.raises(OSError, match="採否の前に停止"):
            lane_submit.submit(submit_arguments(head), frozenset({CONVERSATIONS["A"]}), notify=lambda _body: None)


def prepare_world(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scenario: Scenario) -> World:
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_a, **_k: scenario.limit)
    _leases(monkeypatch, {WI_Y: CONVERSATIONS["A"]} if scenario.leased else {})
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
    processed = [WI_X] if {"partial", "settled"} & set(scenario.prepared) else []
    for name in (WI_X, WI_Y, WI_Z):
        state_name = "adopted" if name in processed else "inbox" if scenario.queued else "processing"
        write_wi(notes, name, state_name)
    world = World(repo, state, notes, tmp_path / "snapshot", base)
    script = "import pathlib, sys; p = pathlib.Path(sys.argv[1]); p.write_text(p.read_text().replace('processing', 'adopted'))"
    monkeypatch.setattr(
        lane_treatments,
        "commands",
        lambda row, *lane_arguments: (
            [[sys.executable, "-c", script, str(wi_entry_files.entry_path(notes, row["name"]))]]
            if row["treatment"] == "adopt"
            else []
        ),
    )
    if "lane" in scenario.prepared:
        created = lane_create.create(create_arguments(repo, LANE_X, *scenario.wis), frozenset({CONVERSATIONS["A"]}))
        world.creators[LANE_X] = CONVERSATIONS["A"]
        if "commit" in scenario.prepared:
            worktree = pathlib.Path(created["worktree"])
            (worktree / "feature").write_text("成果\n", encoding="utf-8")
            world.head = git_repository.commit_all(worktree, f"取り込む成果\n\nWI: {WI_X}")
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
                    report = reports / f"{LANE_X}-{stamp * 1_000_000_000}-integrated.json"
                    report.write_text(
                        json.dumps(
                            {
                                "lane_id": LANE_X,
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
                _returned(notes, monkeypatch, WI_Y)
            if "ahead" in scenario.prepared:
                (worktree / "pending").write_text("取り込みを待つ成果\n", encoding="utf-8")
                world.head = git_repository.commit_all(worktree, "取り込みを待つ成果")
    shutil.copytree(work, world.snapshot / "work", symlinks=True)
    if state.exists():
        shutil.copytree(state, world.snapshot / "state", symlinks=True)
    return world


def restore_world(world: World) -> None:
    for live, saved in ((world.repo.parent, world.snapshot / "work"), (world.state, world.snapshot / "state")):
        shutil.rmtree(live, ignore_errors=True)
        if saved.exists():
            shutil.copytree(saved, live, symlinks=True)
    world.held.clear()
    world.commits.clear()
    world.worktrees.clear()
    world.uncommitted.clear()
    world.unsettled_publications.clear()
