"""旧世代の更新準備の受理・静止・取消・公開・確定の全ての順序を、実際のcoordinatorで列挙して性質を確かめる。

検査の対応・前提・性質は`.claude/skills/service-update-interleavings/SKILL.md`にある。  pyfltr: allow-comment
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import os
import pathlib
import time
from collections import Counter
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent_toolkit._agents_server import service_coordinator, service_transport, service_turns, service_types
from agent_toolkit._agents_server.service_context import ServiceManagers
from agent_toolkit._agents_server.service_coordinator import ServiceCoordinator
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._common import agents_generation_index
from agent_toolkit._testing import interleaving_mutants
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS

_OLD: service_types.TurnTarget = {"generation": "G1", "epoch": 1, "process": "1:old"}
_NEW = {"generation": "G2", "epoch": 2, "process": "2:new"}
_TOKEN = "update"
_SETTLE_ROUNDS = 60
_ORDER_TIMEOUT_SECONDS = 60.0
"""1つの順序の実行の上限。試験全体の打ち切りを外した重いシナリオのハングを検出する。  pyfltr: allow-comment"""
_EXHAUSTIVE = os.environ.get("AGENT_TOOLKIT_SERVICE_UPDATE_INTERLEAVINGS", "") == "all"
_MUTANT = interleaving_mutants.selected(
    "AGENT_TOOLKIT_SERVICE_UPDATE_INTERLEAVINGS_MUTANT", ("freeze-without-waiting", "observe-ignores-preparing")
)
"""既知の誤りの版。内容は`.claude/skills/service-update-interleavings/SKILL.md`「検査が働く証拠」にある。

pyfltr: allow-comment
"""


@dataclasses.dataclass(frozen=True)
class Scenario:
    name: str
    turn_finishes: bool
    actors: tuple[str, ...]
    publisher_decides: bool = True
    opens_observation: bool = False


@dataclasses.dataclass
class _Run:
    coordinator: ServiceCoordinator
    registry: dict[str, Any]
    stages: asyncio.Event
    release_turn: asyncio.Event
    delivered: asyncio.Event
    opens_observation: bool
    turn: asyncio.Task | None = None
    preparing: asyncio.Task | None = None
    committing: asyncio.Task | None = None
    later: asyncio.Task | None = None
    published: bool = False
    deadline_passed: bool = False
    shutdown_requested: bool = False
    later_outcome: str | None = None
    turn_admitted: bool = False
    observed_while_running: bool = False
    published_while_running: bool = False
    violations: set[str] = dataclasses.field(default_factory=set)


def _steps(scenario: Scenario) -> dict[str, list[str]]:
    plans = {
        "turn": [
            *(["turn.deliver"] if scenario.opens_observation else []),
            *(["turn.finish"] if scenario.turn_finishes else []),
        ],
        "publisher": ["publisher.prepare", "publisher.stages", *(["publisher.decide"] if scenario.publisher_decides else [])],
        "deadline": ["deadline.expire"],
        "shutdown": ["shutdown.cancel"],
        "later": ["later.admit"],
    }
    return {actor: plans[actor] for actor in scenario.actors}


def _orders(plans: dict[str, list[str]]) -> Iterator[tuple[str, ...]]:
    actors = sorted(plans)

    def walk(positions: dict[str, int], prefix: list[str]) -> Iterator[tuple[str, ...]]:
        if all(positions[actor] == len(plans[actor]) for actor in actors):
            yield tuple(prefix)
            return
        for actor in actors:
            index = positions[actor]
            if index < len(plans[actor]):
                positions[actor] += 1
                prefix.append(plans[actor][index])
                yield from walk(positions, prefix)
                prefix.pop()
                positions[actor] -= 1

    yield from walk(dict.fromkeys(actors, 0), [])


async def _settle() -> None:
    for _ in range(_SETTLE_ROUNDS):
        await asyncio.sleep(0)


def _build(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, *, opens_observation: bool) -> _Run:
    registry = {"current": dict(_OLD)}
    stages = asyncio.Event()
    projections = Mock(thaw=AsyncMock(), inventory=Mock(return_value={}))

    async def freeze_projections(_token: str) -> None:
        await stages.wait()

    projections.freeze = freeze_projections
    registrations = Mock(freeze=AsyncMock(), thaw=Mock())
    coordinator = ServiceCoordinator(dict(_OLD), tmp_path, ServiceManagers(), projections, registrations)
    monkeypatch.setattr(coordinator.registry, "current", lambda: dict(registry["current"]))
    return _Run(coordinator, registry, stages, asyncio.Event(), asyncio.Event(), opens_observation)


async def _turn(run: _Run) -> None:
    async with run.coordinator.gate.admit(new_turn=True, session_id="accepted"):
        run.turn_admitted = True
        if run.opens_observation:
            await run.delivered.wait()
            await run.coordinator.gate.observe_until_preparing(run.release_turn.wait())
            run.observed_while_running = not run.release_turn.is_set()
        else:
            await run.release_turn.wait()
    await run.release_turn.wait()


async def _later(run: _Run) -> None:
    try:
        async with run.coordinator.gate.admit(new_turn=True, session_id="later"):
            if run.published:
                run.violations.add("性質1: 公開後の旧世代が新しいturnを受け付けた")
            run.later_outcome = "admitted"
    except service_turns.MoveRequired:
        run.later_outcome = "moved"


async def _decide(run: _Run) -> None:
    coordinator = run.coordinator
    preparing = run.preparing
    assert preparing is not None
    if preparing.done() and not preparing.cancelled() and preparing.exception() is None:
        if any(ticket.new_turn for ticket, _references in coordinator.gate._tickets.values()):
            run.violations.add("性質1: 旧世代が新しいturnの受付を処理中のまま公開した")
        run.registry["current"] = dict(_NEW)
        run.published = True
        run.published_while_running = not run.release_turn.is_set()
        if run.opens_observation and run.published_while_running and not run.observed_while_running:
            run.violations.add("性質2: 配送前に受理済みのturnを公開後の実行として扱った")
        run.committing = asyncio.create_task(coordinator.commit_update(_TOKEN, dict(_NEW)))
        return
    if (
        run.opens_observation
        and run.delivered.is_set()
        and not run.release_turn.is_set()
        and not run.deadline_passed
        and not run.shutdown_requested
    ):
        run.violations.add("性質4: 配送済みの実行の終了を待って公開を見送った")
    if hasattr(coordinator, "abort_update"):
        coordinator.abort_update(_TOKEN)
    else:
        run.committing = asyncio.create_task(coordinator.commit_update(_TOKEN, dict(_OLD)))


def _persist(run: _Run) -> None:
    coordinator = run.coordinator
    update = coordinator._updates.get(_TOKEN)
    if run.deadline_passed and update is not None and hasattr(update, "expired"):
        update.expired.set()
    if run.shutdown_requested and hasattr(coordinator, "cancel_preparations"):
        coordinator.cancel_preparations()


async def _apply(run: _Run, step: str) -> None:
    coordinator = run.coordinator
    if step == "turn.deliver":
        run.delivered.set()
    elif step == "turn.finish":
        run.release_turn.set()
    elif step == "publisher.prepare":
        run.preparing = asyncio.create_task(coordinator.prepare(_TOKEN, dict(_NEW)))
    elif step == "publisher.stages":
        run.stages.set()
    elif step == "publisher.decide":
        await _decide(run)
    elif step == "deadline.expire":
        run.deadline_passed = True
    elif step == "shutdown.cancel":
        run.shutdown_requested = True
    elif step == "later.admit":
        run.later = asyncio.create_task(_later(run))
    else:
        raise AssertionError(step)


def _final_violations(run: _Run) -> set[str]:
    coordinator = run.coordinator
    violations = set(run.violations)
    turn = run.turn
    if turn is not None and (turn.cancelled() or (turn.done() and turn.exception() is not None)):
        violations.add("性質2: 受理済みのturnが準備の取消で失われた")
    if turn is not None and not run.turn_admitted:
        violations.add("性質2: 受理済みのturnが受付されなかった")
    if not run.published and (coordinator._moving or run.registry["current"]["generation"] != _OLD["generation"]):
        violations.add("性質2: 公開を見送った準備で会話か受付が移った")
    if coordinator._updates:
        violations.add("性質3: 準備が解除されず残った")
    if run.preparing is not None and not run.preparing.done():
        violations.add("性質3: 準備の応答が返らない")
    if run.later is not None:
        if not run.later.done():
            violations.add("性質3: 後続の起動が待ち続けた")
        elif not run.published and run.later_outcome != "admitted":
            violations.add("性質1: 公開を見送った旧世代が新しいturnを受け付けなかった")
    return violations


async def _explore_one(
    order: tuple[str, ...], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, scenario: Scenario
) -> tuple[set[str], str]:
    run = _build(monkeypatch, tmp_path, opens_observation=scenario.opens_observation)
    try:
        run.turn = asyncio.create_task(_turn(run))
        await _settle()
        for step in order:
            await _apply(run, step)
            await _settle()
            _persist(run)
            await _settle()
        violations = _final_violations(run)
        outcome = f"published={run.published}/later={run.later_outcome}"
        if scenario.opens_observation:
            outcome += f"/running={run.published_while_running}"
    finally:
        run.release_turn.set()
        run.stages.set()
        await _settle()
        run.delivered.set()
        tasks = [task for task in (run.turn, run.preparing, run.committing, run.later) if task is not None]
        tasks.extend(run.coordinator._supervisors)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return violations, outcome


def _mutate(monkeypatch: pytest.MonkeyPatch) -> None:
    """既知の誤りを`service_turns.TurnGate`へ当てる。

    pyfltr: allow-comment
    """
    if _MUTANT == "freeze-without-waiting":
        interleaving_mutants.require(
            service_turns.TurnGate("probe", _OLD.copy()), ("_condition", "_freezes", "_preparing"), _MUTANT
        )

        def without_waiting(_real: Any) -> Any:
            async def freeze(gate: service_turns.TurnGate, token: str) -> None:
                async with gate._condition:
                    gate._freezes.add(token)
                    gate._preparing.set()

            return freeze

        interleaving_mutants.replace(monkeypatch, service_turns.TurnGate, "freeze", _MUTANT, without_waiting)
    elif _MUTANT == "observe-ignores-preparing":

        def ignoring(_real: Any) -> Any:
            async def observe_until_preparing(_gate: service_turns.TurnGate, observe: Any) -> None:
                await observe

            return observe_until_preparing

        interleaving_mutants.replace(monkeypatch, service_turns.TurnGate, "observe_until_preparing", _MUTANT, ignoring)


async def explore(scenario: Scenario, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> dict[str, Any]:
    monkeypatch.setattr(service_coordinator, "_FREEZE_SECONDS", 3600.0, raising=False)
    monkeypatch.setattr(service_coordinator, "_PUBLISHER_PROBE_SECONDS", 3600.0)
    monkeypatch.setattr(service_transport, "process_alive", lambda _process: True)

    async def restore(_registry: Any) -> None:
        return None

    monkeypatch.setattr(service_coordinator, "restore_generation", restore)
    _mutate(monkeypatch)
    started = time.monotonic()
    counts: Counter[str] = Counter()
    examples: dict[str, tuple[str, ...]] = {}
    total = 0
    for order in _orders(_steps(scenario)):
        total += 1
        violations, outcome = await asyncio.wait_for(
            _explore_one(order, monkeypatch, tmp_path, scenario), timeout=_ORDER_TIMEOUT_SECONDS
        )
        counts[outcome] += 1
        for violation in violations:
            examples.setdefault(violation, order)
    return {"orders": total, "seconds": time.monotonic() - started, "outcomes": dict(counts), "examples": examples}


SCENARIOS = (
    Scenario("turn-finishes-publish", True, ("turn", "publisher", "later")),
    Scenario("delivered-turn-publish", True, ("turn", "publisher", "later"), opens_observation=True),
    Scenario("delivered-turn-deadline", True, ("turn", "publisher", "deadline", "later"), opens_observation=True),
    Scenario("turn-held-deadline", False, ("turn", "publisher", "deadline", "later")),
    Scenario("turn-held-shutdown", False, ("turn", "publisher", "shutdown", "later")),
    Scenario("turn-finishes-deadline-shutdown", True, ("turn", "publisher", "deadline", "shutdown", "later")),
    Scenario("turn-held-deadline-shutdown", False, ("turn", "publisher", "deadline", "shutdown", "later")),
    Scenario("turn-held-silent-publisher-deadline", False, ("turn", "publisher", "deadline", "later"), publisher_decides=False),
    Scenario("turn-held-silent-publisher-shutdown", False, ("turn", "publisher", "shutdown", "later"), publisher_decides=False),
)
_QUICK = {scenario.name for scenario in SCENARIOS} - {
    "turn-finishes-deadline-shutdown",
    "turn-held-deadline-shutdown",
    "delivered-turn-deadline",
}


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(
            scenario,
            id=scenario.name,
            marks=(
                pytest.mark.skipif(
                    not _EXHAUSTIVE and scenario.name not in _QUICK,
                    reason="全シナリオはAGENT_TOOLKIT_SERVICE_UPDATE_INTERLEAVINGS=allで実行する",
                ),
                *(() if scenario.name in _QUICK else HEAVY_SCENARIO_MARKS),
            ),
        )
        for scenario in SCENARIOS
    ],
)
@pytest.mark.asyncio
async def test_update_preparation_keeps_single_writer_and_progress(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    result = await explore(scenario, monkeypatch, tmp_path)
    print(
        f"{scenario.name}: {result['orders']}通り {result['seconds']:.1f}秒 結果={result['outcomes']}"
        f" 違反={ {name: list(order) for name, order in result['examples'].items()} }"
    )
    assert not result["examples"], result["examples"]


@pytest.mark.parametrize(
    "order",
    [
        order
        for order in itertools.permutations(("replace", "exit", "publish_new", "retire"))
        if order.index("exit") < order.index("retire")
    ],
)
def test_same_generation_cannot_publish_over_a_live_owner_or_retire_its_replacement(
    order: tuple[str, ...], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = GenerationRegistry(tmp_path)
    original, duplicate, newer = "100:1", "200:2", "300:3"
    live = {original, duplicate, newer}
    monkeypatch.setattr(agents_generation_index, "generation_process_alive", live.__contains__)
    (tmp_path / "A").mkdir()
    (tmp_path / "B").mkdir()
    registry.reserve("A", tmp_path / "A", "1.0.0")
    registry.publish("A", endpoint="first", process=original)
    registry.reserve("B", tmp_path / "B", "1.0.1")
    owner = original
    published = False
    for event in order:
        if event == "exit":
            live.remove(original)
        elif event == "publish_new":
            registry.publish("B", endpoint="newer", process=newer)
            published = True
        elif event == "retire":
            registry.retire("A", original)
        elif original in live:
            with pytest.raises(ValueError, match="同じ世代の管理サービスが既に稼働"):
                registry.publish("A", endpoint="duplicate", process=duplicate)
        else:
            registry.publish("A", endpoint="duplicate", process=duplicate)
            owner = duplicate
        assert registry.generations()["A"]["process"] == owner
        current = registry.current()
        assert current is not None and current["process"] == (newer if published else owner)
