import json
import os
import pathlib
from typing import Any
from unittest.mock import Mock

import pytest

from agent_toolkit._atk import lane_merge_queue, merge_queue_settings
from agent_toolkit._atk.loop import merge_queue_worker as worker
from agent_toolkit._atk.loop import supervisor_records
from agent_toolkit._atk.wi import listing_candidates
from agent_toolkit._common import delegated_session
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git

_REPO = "github.com/test/repo"


_CONFIG = '[tool.agent-toolkit.merge-queue]\nverification = ["check"]\nguide = "guide.md"\n'


class _World:
    def __init__(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.directory, self.waiting, self.now = tmp_path, ["handoff/a"], 1000.0
        self.owner = worker.publisher.here()
        self.config: merge_queue_settings.Settings | None = merge_queue_settings.Settings(["check"], "docs/guide.md")
        self.notes: list[str] = []
        self.ops = Mock()
        self.ops.start.side_effect = lambda key, _arguments: supervisor_records.Launch("started", f"session-{key}")
        self.ops.info.return_value = supervisor_records.SessionInfo("running")
        monkeypatch.setattr(worker.publication_scope, "repositories", lambda: {_REPO: {"path": "/repo"}})
        monkeypatch.setattr(worker.publisher, "get_publisher", lambda _name: self.owner)
        monkeypatch.setattr(worker.publication_scope, "merge_target", lambda _name: "develop")
        monkeypatch.setattr(lane_merge_queue, "waiting_branches", lambda _name, _branch: list(self.waiting))
        monkeypatch.setattr(worker.publication_scope, "merge_queue_of", lambda _name: self.config and ("develop", self.config))

    def advance(self, seconds: float = 60, **options: Any) -> None:
        self.now += seconds
        worker.advance(self.directory, self.ops, self.now, lambda _ident, text: self.notes.append(text), **options)

    def end(self, status: str = "completed") -> None:
        self.ops.info.return_value = supervisor_records.SessionInfo(status)

    @property
    def started(self) -> int:
        return self.ops.start.call_count


@pytest.fixture(name="world")
def _world(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(tmp_path, monkeypatch)


def test_one_worker_runs_while_the_queue_has_changes(world: _World) -> None:
    world.advance()
    world.advance()
    assert world.started == 1 and worker.active(world.directory) == [_REPO]
    arguments = world.ops.start.call_args.args[1]
    assert arguments["model_type"] == "chores_fast" and "/repo/docs/guide.md" in arguments["prompt"]
    world.waiting = []
    world.end()
    world.advance()
    world.advance()
    assert world.started == 1 and worker.active(world.directory) == []
    world.waiting = ["handoff/b"]
    world.ops.info.return_value = supervisor_records.SessionInfo("running")
    world.advance()
    assert world.started == 2 and not world.notes


def test_handoff_is_given_until_a_worker_that_received_it_completes(world: _World) -> None:
    prompts: list[str] = []
    for number, end in enumerate(["completed", "failed", "completed", "completed"]):
        world.waiting = [f"handoff/{number}"]
        world.advance()
        prompts.append(world.ops.start.call_args.args[1]["prompt"])
        if number == 0:
            path = delegated_session.prompt_handoff_path(prompts[0])
            assert path is not None
            pathlib.Path(path).write_text("4本は判定が出るまで取り込まない\n", encoding="utf-8")
        world.end(end)
    assert [("4本は判定が出るまで取り込まない" in prompt) for prompt in prompts] == [False, True, True, False]


def test_ended_worker_cannot_run_beside_its_successor(world: _World) -> None:
    order: list[str] = []
    started = world.ops.start.side_effect
    world.ops.start.side_effect = lambda key, arguments: order.append(f"start {key}") or started(key, arguments)
    refusals = [OSError("追送で再開していた")]

    def discard(session: str) -> None:
        if refusals:
            raise refusals.pop()
        order.append(f"discard {session}")

    world.ops.discard_ended.side_effect = discard
    world.advance()
    world.ops.info.return_value = supervisor_records.SessionInfo("completed", result_waiting=True)
    world.advance()
    world.ops.info.return_value = supervisor_records.SessionInfo("running")
    world.advance()
    assert len(order) == 1
    world.waiting = ["handoff/b"]
    world.end()
    world.advance()
    assert len(order) == 1 and worker.active(world.directory) == [_REPO], "破棄できない間は、後任を起こさず見続ける"
    world.advance()
    first = order[0].removeprefix("start ")
    assert order[1] == f"discard session-{first}" and len(order) == 3 and order[2] != order[0]


@pytest.mark.parametrize("reason", ["empty", "elsewhere", "unset", "draining"])
def test_no_worker_starts_without_a_reason_to(world: _World, reason: str) -> None:
    if reason == "empty":
        world.waiting = []
    if reason == "elsewhere":
        world.owner = worker.publisher.Publisher("other", "eco", "Linux")
    if reason == "unset":
        world.config = None
    world.advance(draining=reason == "draining")
    assert world.started == 0


def test_worker_is_followed_to_its_end_after_the_publisher_moves(world: _World) -> None:
    world.advance()
    world.owner = worker.publisher.Publisher("other", "eco", "Linux")
    world.advance()
    assert worker.active(world.directory) == [_REPO]
    world.end()
    world.advance()
    world.advance()
    assert worker.active(world.directory) == [] and world.started == 1


def test_worker_refused_while_full_is_requested_again_until_it_starts(world: _World) -> None:
    started = world.ops.start.side_effect
    world.ops.start.side_effect = lambda _key, _arguments: supervisor_records.Launch("full")
    for _ in range(75):
        world.advance()
    assert world.started == 75 and not world.notes and worker.active(world.directory) == []
    world.ops.start.side_effect = started
    world.advance()
    assert worker.active(world.directory) == [_REPO]
    assert len({call.args[0] for call in world.ops.start.call_args_list}) == 1


@pytest.mark.parametrize("draining", [False, True])
def test_worker_refused_while_full_does_not_start_when_it_is_no_longer_needed(world: _World, draining: bool) -> None:
    world.ops.start.side_effect = lambda _key, _arguments: supervisor_records.Launch("full")
    world.advance()
    if not draining:
        world.waiting = []
    world.advance(draining=draining)
    assert world.started == 1 and worker.active(world.directory) == []


def test_accepted_launch_is_followed_while_draining(world: _World) -> None:
    started = world.ops.start.side_effect
    world.ops.start.side_effect = lambda _key, _arguments: supervisor_records.Launch("pending", None)
    world.advance()
    first = world.ops.start.call_args
    world.waiting, world.config = [], None
    world.advance(draining=True)
    assert worker.active(world.directory) == [_REPO] and world.ops.start.call_args == first
    world.ops.start.side_effect = started
    world.advance(draining=True)
    world.end()
    world.advance(draining=True)
    assert worker.active(world.directory) == []


def test_worker_that_leaves_the_queue_unchanged_backs_off_and_is_reported(world: _World) -> None:
    world.end("failed")
    for _ in range(60):
        world.advance()
    assert 3 <= world.started <= 8
    assert len(world.notes) == 1 and "3回続けて" in world.notes[0]


def test_stall_is_reported_once_until_progress(world: _World) -> None:
    world.advance()
    world.advance(59 * 60)
    assert not world.notes
    world.advance(2 * 60)
    world.advance()
    assert len(world.notes) == 1 and "進んでいない" in world.notes[0]
    progress = next(world.directory.glob("merge-queue-*/")) / "progress.log"
    progress.write_text("CI合格\n", encoding="utf-8")
    os.utime(progress, (world.now, world.now))
    world.advance()
    world.advance(61 * 60)
    assert len(world.notes) == 2 and world.started == 1


def test_launch_waits_for_a_free_slot_then_retries_a_failure(world: _World) -> None:
    results = [
        supervisor_records.Launch("pending"),
        supervisor_records.Launch("failed"),
        supervisor_records.Launch("started", "s"),
    ]
    world.ops.start.side_effect = results
    keys = []
    for _ in range(6):
        world.advance()
        keys = [call.args[0] for call in world.ops.start.call_args_list]
    assert keys[0] == keys[1] != keys[2] and len(keys) == 3
    assert worker.active(world.directory) == [_REPO]


def test_unreadable_queue_is_reported_without_stopping(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_merge_queue, "waiting_branches", Mock(side_effect=ValueError("読めないWI")))
    for _ in range(20):
        world.advance()
    assert len(world.notes) == 1 and "読めないWI" in world.notes[0]


@pytest.mark.parametrize(
    ("broken", "field"),
    [
        ({"attempt": 0, "since": 1.0}, "launch"),
        ({"attempt": 0, "since": 1.0, "launch": {"record": "/r"}}, "launch.arguments"),
        ({"session": "old", "record": "/r", "started": 1.0, "failures": 5}, "attempt"),
        ({"attempt": 0, "session": "old", "started": 1.0}, "record"),
        (None, "attempt"),
    ],
)
def test_unreadable_row_is_reported_once_and_the_other_repository_proceeds(
    world: _World, monkeypatch: pytest.MonkeyPatch, broken: dict[str, Any] | None, field: str
) -> None:
    other = "github.com/test/other"
    monkeypatch.setattr(worker.publication_scope, "repositories", lambda: {_REPO: {"path": "/a"}, other: {"path": "/b"}})
    path = world.directory / "merge-queue.json"
    path.write_text(json.dumps({_REPO: broken}), encoding="utf-8")
    for _ in range(50):
        world.advance()
    assert [call.args[1]["cwd"] for call in world.ops.start.call_args_list] == ["/b"]
    assert not world.ops.discard_ended.called
    kept = json.loads(path.read_text(encoding="utf-8"))[_REPO]
    assert kept.items() >= {**(broken or {}), "failures": kept["failures"]}.items()
    assert len(world.notes) == 1 and _REPO in world.notes[0] and str(path) in world.notes[0] and field in world.notes[0]

    rows = json.loads(path.read_text(encoding="utf-8"))
    rows[_REPO] = {**kept, "attempt": 3, "record": "/r", "session": "old", "started": world.now}
    rows[_REPO].pop("since", None)
    path.write_text(json.dumps(rows), encoding="utf-8")
    world.end()
    world.advance()
    assert world.ops.start.call_args_list[1].args[1]["cwd"] == "/a", "欄を直せば、待たずに続ける"


@pytest.mark.parametrize("state", ["tracked", "untracked", "unused"])
def test_target_comes_from_the_tracked_branch_when_no_line_is_registered(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    text = "" if state == "unused" else _CONFIG
    origin = init_repository(
        tmp_path / "origin", initial_branch="master", files={"pyproject.toml": text}, commit_message="master"
    )
    run_git(origin, "checkout", "-q", "-b", "develop")
    (origin / "pyproject.toml").write_text(text.replace("guide.md", "develop.md"), encoding="utf-8")
    (origin / "added").touch()
    commit_all(origin, "develop")
    run_git(origin, "checkout", "-q", "master")
    repo = tmp_path / "repo"
    run_git(tmp_path, "clone", "-q", str(origin), str(repo))
    run_git(repo, "checkout", "-q", *(["develop"] if state == "tracked" else ["--no-track", "-b", "develop", "origin/develop"]))
    entry = {"path": str(repo), "process_loop": True}
    monkeypatch.setattr(worker.publication_scope.config_settings, "repository_settings", lambda **_: {_REPO: entry})
    monkeypatch.setattr(worker.publication_scope.branches, "registry", dict)
    monkeypatch.setattr(worker.publisher, "get_publisher", lambda _name: worker.publisher.here())
    monkeypatch.setattr(lane_merge_queue, "waiting_branches", lambda _name, _branch: ["handoff/a"])
    directory = tmp_path / "state"
    directory.mkdir()
    ops, notes = Mock(), []
    ops.start.return_value = supervisor_records.Launch("started", "s")
    ops.info.return_value = supervisor_records.SessionInfo("running")
    for minute in range(20):
        worker.advance(directory, ops, 1000.0 + 60 * minute, lambda _ident, text: notes.append(text))
    assert ops.start.call_count == int(state == "tracked")
    if state == "tracked":
        prompt = ops.start.call_args.args[1]["prompt"]
        assert "マージキューの変更をdevelopへ取り込む" in prompt and str(repo / "develop.md") in prompt
    assert listing_candidates.publishable_here(_REPO) is (state == "unused")
    assert [("統合先を決められない" in note) for note in notes] == ([True] if state == "untracked" else [])
