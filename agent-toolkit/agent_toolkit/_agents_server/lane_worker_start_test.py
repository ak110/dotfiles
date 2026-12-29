from __future__ import annotations

import asyncio
import json
import pathlib
from collections.abc import Iterator
from typing import Any

import pytest

from agent_toolkit._agents_server import session_errors, state
from agent_toolkit._atk import lane_records, lane_workers
from agent_toolkit._atk.loop_state import orchestrator_identity, state_file
from agent_toolkit._common import delivery_class, session_registry, task_documents
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import legacy_registry
from agent_toolkit._testing.agents_server_support import _manager_with_fake

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_SUPERVISOR = "supervisor-conversation"


@pytest.fixture(name="lane")
def _lane(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[lane_workers.Lane]:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "codex:gpt-6-sol/medium")
    directory = orchestrator_identity.supervisor_directory()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / state_file.NAME).write_text(json.dumps({"supervisor_id": _SUPERVISOR}), encoding="utf-8")
    yield _record(tmp_path, "lane-01")


def _record(root: pathlib.Path, name: str) -> lane_workers.Lane:
    worktree = root / name
    worktree.mkdir()
    path = lane_records.record_directory(str(root), "develop") / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"lane": name, "worktree": str(worktree), "record_path": str(path), "lane_started_at": "2026-12-22T10:00:00+09:00"}
    path.write_text(json.dumps(record), encoding="utf-8")
    return lane_workers.Lane(path, record)


def _role(name: str, *lines: str) -> str:
    return "\n".join([task_documents.task_prompt_header(pathlib.Path(f"/plugin/{name}.subagent.md")), *lines])


def _publish(identifier: str, prompt: str, lane: lane_workers.Lane, *, running: bool, launcher: str = _SUPERVISOR) -> None:
    legacy_registry.publish(
        identifier,
        state=legacy_registry.PublicationState.PENDING_RUNNING
        if running
        else legacy_registry.PublicationState.RESULT_COMPLETED,
        cwd=str(lane.record["worktree"]),
        launch_info=session_registry.LaunchInfo(prompt=prompt, label="lane-01-exec"),
        launcher_session_id=launcher,
        turn_seq=1,
    )


def _lane_prompts(lane: lane_workers.Lane) -> list[str]:
    return [
        "レーンのWIを実装せよ。",
        f"実装せよ。\n所有登録: {lane.record_path}",
        _role("exec", "担当種別: レーン担当", f"所有登録: {lane.record_path}"),
    ]


def test_lane_is_working_until_its_worker_ends(lane: lane_workers.Lane) -> None:
    assert not lane_workers.is_working(lane)
    with lane_workers.reserve(lane):
        assert lane_workers.is_working(lane)
    _publish("worker", _lane_prompts(lane)[2], lane, running=True)
    assert lane_workers.is_working(lane)
    _publish("worker", _lane_prompts(lane)[2], lane, running=False)
    assert not lane_workers.is_working(lane)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [0, 1, 2])
@pytest.mark.parametrize("second", [0, 1, 2])
async def test_running_worker_refuses_another_start(lane: lane_workers.Lane, first: int, second: int) -> None:
    prompts = _lane_prompts(lane)
    _publish("first-worker", prompts[first], lane, running=True)
    async with _manager_with_fake("codex") as (manager, backend):
        manager.launcher_session_id = lambda: _SUPERVISOR  # type: ignore[method-assign]
        with pytest.raises(lane_workers.LaneWorkerConflict, match="session_id=first-worker") as refused:
            await manager.start("execute", prompts[second], str(lane.record["worktree"]))
        assert not backend.start_calls
        assert session_errors.start_not_created_evidence(refused.value) is not None
        _publish("first-worker", prompts[first], lane, running=False)
        await manager.start("execute", prompts[second], str(lane.record["worktree"]))
        assert len(backend.start_calls) == 1


@pytest.mark.asyncio
async def test_simultaneous_starts_create_one_worker_and_failure_frees_the_lane(
    lane: lane_workers.Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _manager_with_fake("codex") as (manager, backend), _manager_with_fake("codex") as (other, other_backend):
        for item in (manager, other):
            item.launcher_session_id = lambda: _SUPERVISOR  # type: ignore[method-assign]
        entered, release = asyncio.Event(), asyncio.Event()

        async def fail(*_args: Any, **_kwargs: Any) -> state.SessionState:
            entered.set()
            await release.wait()
            raise RuntimeError("起動できない")

        original = backend.start
        monkeypatch.setattr(backend, "start", fail)
        first = asyncio.create_task(manager.start("execute", "先の依頼", str(lane.record["worktree"])))
        await entered.wait()
        with pytest.raises(lane_workers.LaneWorkerConflict, match="起動中か再開中"):
            await other.start("execute", "書き直した依頼", str(lane.record["worktree"]))
        assert not other_backend.start_calls
        release.set()
        with pytest.raises(RuntimeError, match="起動できない"):
            await first
        monkeypatch.setattr(backend, "start", original)
        await other.start("execute", "書き直した依頼", str(lane.record["worktree"]))
        assert len(other_backend.start_calls) == 1


@pytest.mark.asyncio
async def test_finished_worker_is_not_resumed_beside_its_successor(lane: lane_workers.Lane) -> None:
    async with _manager_with_fake("codex") as (manager, backend):
        manager.launcher_session_id = lambda: _SUPERVISOR  # type: ignore[method-assign]
        identifier = (await manager.start("execute", "レーンの仕事", str(lane.record["worktree"])))["session_id"]
        session = manager.sessions[identifier]
        session.status = "completed"
        session.record_turn_completed()
        session.touch()
        _publish("successor", "続きの仕事", lane, running=True)
        with pytest.raises(lane_workers.LaneWorkerConflict, match="session_id=successor") as refused:
            await manager.send_message(identifier, "再開せよ")
        assert delivery_class.classify(refused.value) == delivery_class.RESENDABLE
        assert not backend.send_calls
        _publish("successor", "続きの仕事", lane, running=False)
        await manager.send_message(identifier, "再開せよ")
        assert backend.send_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["kill", "failure"])
async def test_followup_waiting_for_a_resume_keeps_the_lane(
    lane: lane_workers.Lane, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    async with _manager_with_fake("codex") as (manager, backend), _manager_with_fake("codex") as (other, other_backend):
        for item in (manager, other):
            item.launcher_session_id = lambda: _SUPERVISOR  # type: ignore[method-assign]
        worktree = str(lane.record["worktree"])
        identifier = (await manager.start("execute", "レーンの仕事", worktree))["session_id"]
        session = manager.sessions[identifier]
        session.status = "completed"
        session.record_turn_completed()
        _publish(identifier, "レーンの仕事", lane, running=False)
        manager._expire_session(identifier)
        entered = [asyncio.Event(), asyncio.Event()]
        release = [asyncio.Event(), asyncio.Event()]
        resume = backend.resume
        calls = iter(range(2))

        async def hold(*args: Any, **kwargs: Any) -> state.SessionState:
            index = next(calls)
            entered[index].set()
            await release[index].wait()
            if index == 0:
                raise RuntimeError("先行の再開に失敗")
            return await resume(*args, **kwargs)

        monkeypatch.setattr(backend, "resume", hold)
        first = asyncio.create_task(manager.send_message(identifier, "先行"))
        await entered[0].wait()
        observed = asyncio.Event()
        prompt = manager._pending_resumes[identifier].prompt
        submit = prompt.submit_or_observe

        def observe(body: str) -> tuple[int | None, asyncio.Event | None]:
            observed.set()
            return submit(body)

        monkeypatch.setattr(prompt, "submit_or_observe", observe)
        second = asyncio.create_task(manager.send_message(identifier, "後続"))
        await observed.wait()
        if ending == "kill":
            with pytest.raises(ActionableError, match="中断要求は未配送"):
                await manager.kill(identifier, timeout=1)
        else:
            release[0].set()
        await entered[1].wait()
        await asyncio.gather(first, return_exceptions=True)
        with pytest.raises(lane_workers.LaneWorkerConflict):
            await other.start("execute", "別の依頼", worktree)
        assert not other_backend.start_calls
        release[1].set()
        assert (await second)["delivery"] == "reply_started"
        assert not manager._lane_reservations


def test_only_lane_workers_are_counted(lane: lane_workers.Lane, tmp_path: pathlib.Path) -> None:
    other = _record(tmp_path, "lane-02")
    cwd = str(lane.record["worktree"])
    worker = "a-lane-worker"
    cases = {
        ("下請けの実装", cwd, "delegate", worker): None,
        ("調べよ", cwd, "explore", _SUPERVISOR): None,
        (_role("exec-review", f"所有登録: {lane.record_path}"), cwd, "delegate", _SUPERVISOR): None,
        (_role("exec", "担当種別: 実装担当"), cwd, "delegate", worker): None,
        ("横断の調査", str(tmp_path), "delegate", _SUPERVISOR): None,
        ("別レーンの仕事", str(other.record["worktree"]), "delegate", _SUPERVISOR): other.record_path,
        ("レーンの仕事", cwd, "delegate", _SUPERVISOR): lane.record_path,
        (_role("exec", "担当種別: レーン担当"), cwd, "delegate", worker): lane.record_path,
    }
    for launch, expected in cases.items():
        found = lane_workers.lane_of(lane_workers.Launch(*launch))
        assert (found.record_path if found else None) == expected, launch
