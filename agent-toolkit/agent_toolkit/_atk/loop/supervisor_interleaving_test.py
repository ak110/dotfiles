from __future__ import annotations

import contextlib
import copy
import dataclasses
import io
import itertools
import json
import os
import pathlib
import time
from typing import Any

import pytest

from agent_toolkit._atk import config_resolution, payg_launch
from agent_toolkit._atk.loop import (
    failure_kinds,
    periodic,
    supervisor_audit,
    supervisor_limits,
    supervisor_payg,
    supervisor_records,
    supervisor_streaks,
)
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_records import CommandResult
from agent_toolkit._atk.loop_state import drain, place_status
from agent_toolkit._testing import supervisor_explorer_support
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS
from agent_toolkit._testing.interleaving_mutants import Mutant, Mutants, Swap
from agent_toolkit._testing.interleaving_properties import Property
from agent_toolkit._testing.supervisor_explorer_support import ADVANCES, RECOVERY_STEP, RECOVERY_STEPS, Explorer, Node
from agent_toolkit._testing.supervisor_world_support import (
    AUDIT_PAYG_SUBMISSIONS,
    NOW,
    Choices,
    Supervisor,
    World,
    events,
    failure,
)

_ALL = os.environ.get("AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS") == "all"
_LIMIT_RELEASE = 86400.0
_JOBS = tuple(job for job in periodic.JOBS if job.key in ("queue", periodic.EFFICIENCY_JOB))


_NO_NEW_WORK = Property(
    "終了待ちに新しい仕事を始めない",
    "終了待ちの間は、監査役と新しい作業を生む定期コマンドを始めない",
    "止めるはずの場所の仕事が増え続ける",
)
_WAITS_FOR_WORK = Property(
    "担当が残る間は止まらない",
    "担当が残る間と、残る仕事を照会できない間は止まらない",
    "仕掛かりの仕事と担当の結果を失う",
)
_ENDS = Property(
    "残る仕事がなくなれば止まる",
    "残る仕事がなくなれば、サービスを無効にし、オーケストレーターを残さずに止まる。解除の後は止まらず通常の動作に戻る",
    "止まらずに利用枠を使い続けるか、PCの再起動で動き出すか、再開したつもりの場所が止まる",
)
_REFUSED_NOT_ASKED = Property(
    "断られた起動の結果を尋ねない",
    "終了待ちの間は、満員で断られて受付に記録のない起動の結果を尋ねない",
    "起動していない監査役を失敗とみなし、不要な警告を出す",
)
_ACCEPTED_COLLECTED = Property(
    "受け付けられた監査役を引き取る",
    "受け付けられた監査役の起動は、終了待ちの間に結果を尋ねて引き取る（満員で断られた後に受け付けられ、応答を失った場合を含む）",
    "動いている監査役を誰も受け取らず、終了待ちが進まない",
)


class _DrainExplorer(Explorer):
    def probe_drain(self, node: Node, *, busy: bool, failures: bool) -> None:
        prefixes: list[tuple[int, ...]] = [()]
        while prefixes:
            child = copy.deepcopy(node)
            child.world.new_work = False
            child.world.lane_running = busy
            child.world.now += ADVANCES[0]
            child.world.choices = choices = Choices(prefixes.pop())
            drain.clear(self.directory)
            drain.request(self.directory, NOW + 1, ())
            outcome = self.step(child)
            child.world.choices = None
            if failures and not choices.prefix:
                prefixes.extend(choices.alternatives())
            label = "終了待ち: " + ", ".join(name for name, _, _ in choices.taken)
            if busy and outcome != "stop":
                released = copy.deepcopy(child)
                outcome = self._drain_steps(child, 6)
                if outcome != "stop":
                    child.world.lane_running = False
                    child.world.end("lane", "completed")
                    self._resume_from(released, (*node.trace, label, "解除"))
                    drain.request(self.directory, NOW + 1, ())
                    outcome = self._drain_steps(child, RECOVERY_STEPS)
                else:
                    child.trace = (*node.trace, label)
                    self.violate(_WAITS_FOR_WORK.violated("担当が残る間に止まった"), child)
            elif busy:
                child.trace = (*node.trace, label)
                self.violate(_WAITS_FOR_WORK.violated("担当が残る間に止まった"), child)
            else:
                outcome = outcome if outcome == "stop" else self._drain_steps(child, RECOVERY_STEPS)
            child.trace = (*node.trace, label, "以後の外部の操作は全て成功")
            if child.world.new_work:
                self.violate(_NO_NEW_WORK.violated("終了待ちの間に新しい仕事を始めた"), child)
            if any(
                session.role == "audit" and session.status == "running" and session_id != child.state.audit_session
                for session_id, session in child.world.sessions.items()
            ):
                self.violate(_ACCEPTED_COLLECTED.violated("受け付けられた監査役の起動の結果を尋ねずに捨てた"), child)
            if child.world.asked_refused:
                self.violate(_REFUSED_NOT_ASKED.violated("満員で断られた起動の結果を尋ね、失敗とみなした"), child)
            orchestrators = [s for s in child.world.sessions.values() if s.role == "orchestrator" and s.status == "running"]
            if outcome != "stop" or not child.world.disabled or drain.read(self.directory) is not None:
                self.violate(_ENDS.violated("残る仕事がなくなっても、サービスを無効にして止まらなかった"), child)
            elif orchestrators:
                self.violate(_ENDS.violated("止まった後にオーケストレーターが残った"), child)
        drain.clear(self.directory)

    def _drain_steps(self, node: Node, count: int) -> sv.Outcome:
        for _ in range(count):
            node.world.now += RECOVERY_STEP
            current = node.world.sessions.get(node.state.orchestrator or "")
            if current is not None and current.status == "running" and current.quota is None:
                current.status = "completed"
            node.world.hidden.clear()
            node.state = supervisor_records.State(**json.loads(json.dumps(dataclasses.asdict(node.state))))
            if self.step(node) == "stop":
                return "stop"
        return "continue"

    def _resume_from(self, node: Node, trace: tuple[str, ...]) -> None:
        drain.resume(self.directory, running=True)
        node.world.lane_running = False
        node.trace = trace
        self.probe_recovery(node)
        if node.world.disabled:
            self.violate(_ENDS.violated("解除の後に止まった"), node)


def _uncaught_query(_real: Any) -> Any:
    def query_launch(
        supervisor: sv.Supervisor,
        _now: float,
        key: str,
        arguments: supervisor_records.LaunchArguments,
        replaces: str | None,
    ) -> supervisor_records.Launch | None:
        return supervisor.ops.start(key, arguments, replaces)

    return query_launch


def _uncaught_vacancy(_real: Any) -> Any:
    def offer(supervisor: sv.Supervisor, _now: float) -> None:
        with supervisor.ops.vacancy():
            pass

    return offer


def _expire_untried(_real: Any) -> Any:
    def reconcile(supervisor: sv.Supervisor, now: float) -> None:
        for key, streak in list(supervisor.state.failure_streaks.items()):
            if not supervisor_streaks.alive(key, streak, now):
                supervisor._failure_ended(key)  # noqa: SLF001

    return reconcile


def _save_midway(real: Any) -> Any:
    def ended(supervisor: sv.Supervisor, key: str) -> str | None:
        found = key in supervisor.state.failure_streaks
        proposal = real(supervisor, key)
        if found:
            supervisor._save()  # noqa: SLF001
        return proposal

    return ended


def _forget_predecessor(real: Any) -> Any:
    return lambda supervisor, now, key, arguments, _replaces: real(supervisor, now, key, arguments, None)


def _only_look(_real: Any) -> Any:
    return lambda supervisor, _now: supervisor.ops.info(supervisor.state.orchestrator) and None


def _renew_usage_wait(real: Any) -> Any:
    def note(supervisor: sv.Supervisor, *arguments: Any) -> None:
        supervisor.state.usage_wait_seen = None
        real(supervisor, *arguments)

    return note


def _keep_refusals(real: Any) -> Any:
    def admissions(supervisor: sv.Supervisor, now: float) -> Any:
        found = real(supervisor, now)
        if found is None or supervisor.state.launch_wait_engines is None:
            return found
        return [dataclasses.replace(item, reason=item.reason or "前の判定") for item in found]

    return admissions


def _audit_while_draining(real: Any) -> Any:
    def audit(supervisor: sv.Supervisor, now: float) -> None:
        kept, supervisor.state.drain = supervisor.state.drain, None
        try:
            real(supervisor, now)
        finally:
            supervisor.state.drain = kept

    return audit


def _forget_refusal(real: Any) -> Any:
    def audit(supervisor: sv.Supervisor, now: float) -> None:
        supervisor.state.audit_refused_full = False
        real(supervisor, now)

    return audit


def _keep_refusal(real: Any) -> Any:
    def audit(supervisor: sv.Supervisor, now: float) -> None:
        refused = supervisor.state.audit_refused_full and supervisor.state.drain is None
        real(supervisor, now)
        supervisor.state.audit_refused_full |= refused and supervisor.state.audit_launching

    return audit


def _forget_remains(real: Any) -> Any:
    def check(supervisor: sv.Supervisor, now: float, *, fresh: bool = False) -> None:
        real(supervisor, now, fresh=fresh)
        if supervisor.state.drain is not None:
            supervisor.state.drain["working"] = []

    return check


def _stage_candidates_for_test(explorer: Explorer, filtered: list[str] | None = None) -> tuple[str, str]:
    world = explorer.supervisor.ops
    assert isinstance(world, World)
    if world.other_candidate:
        return "claude:opus,codex:gpt-6.3-astra", "user"
    if filtered is not None:
        filtered.append("codex:gpt-6.3-astra")
    return "claude:opus", "user"


def _mock_stage_candidates(explorer: Explorer, monkeypatch: pytest.MonkeyPatch) -> None:
    def stage_candidates(_stage: str, *, filtered: list[str] | None = None) -> tuple[str, str]:
        return _stage_candidates_for_test(explorer, filtered)

    monkeypatch.setattr(config_resolution, "stage_model_candidates", stage_candidates)
    monkeypatch.setattr(supervisor_audit, "_paced", lambda _now: False)
    monkeypatch.setattr(supervisor_audit, "_execution_exhausted", lambda _now: False)
    monkeypatch.setattr(sv.supervisor_budget, "proposal", lambda: None)


def test_sequences_from_caller_only_wait_check_candidate_recovery(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: False)
    explorer = Explorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    MUTANTS.apply(request)
    state = explorer.supervisor.state
    state.launch_wait_engines = ["claude"]
    world = World()
    world.state = state
    world.reject("claude", NOW + 3600, at=NOW)
    world.waiting = True
    node = Node(state, world, ())
    visited = set()
    candidate_events = {"なし", "他エンジンの候補が復帰"}
    for first in sorted(events(world).keys() & candidate_events):
        for child, _outcome, _choices in explorer.branches(node, supervisor_payg.CHECK_SECONDS, first):
            explorer.judge(child)
            for second in sorted(events(child.world).keys() & candidate_events):
                for outcome, _status, choices in explorer.branches(child, supervisor_payg.CHECK_SECONDS, second):
                    explorer.judge(outcome)
                    if "他エンジンの候補が復帰" in (first, second):
                        visited.update(label.split()[0] for label, _, _ in choices.taken)
    assert not explorer.violations, _report(explorer)
    assert "start" in visited


@pytest.mark.parametrize("wait", ["launch", "conversation", "kept-conversation"])
def test_early_recovery_ends_the_claude_wait(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, wait: str
) -> None:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: False)
    explorer = Explorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    MUTANTS.apply(request)
    state = explorer.supervisor.state
    world = World()
    world.state = state
    if wait == "launch":
        world.reject("claude", NOW + 4 * _LIMIT_RELEASE, at=NOW)
    elif wait == "kept-conversation":
        state.orchestrator = world._launch("orchestrator:0")  # noqa: SLF001
        world.sessions[state.orchestrator].quota = failure("running-wait", NOW)
        state.launch_attempt = 1
    else:
        world.reject("claude", NOW + 4 * _LIMIT_RELEASE, waits=True, at=NOW)
        state.orchestrator = world._launch("orchestrator:0")  # noqa: SLF001
        world.sessions[state.orchestrator].status = "failed"
        state.launch_attempt = 1
        state.pending_handoff = {"predecessor": state.orchestrator, "reason": "利用上限", "note": ""}
    node = Node(state, world, ())
    if wait == "kept-conversation":
        explorer.step(node)
    else:
        world.waiting = True
        world.note_claude_wait({})
    recovery = {"なし", "Claudeの枠が早く回復"}
    launched = set()
    for first, elapsed in itertools.product(
        sorted(events(world).keys() & recovery), (supervisor_payg.CHECK_SECONDS, ADVANCES[1])
    ):
        for child, _outcome, _choices in explorer.branches(node, elapsed, first):
            explorer.judge(child)
            for second in sorted(events(child.world).keys() & recovery):
                for outcome, _status, choices in explorer.branches(child, supervisor_payg.CHECK_SECONDS, second):
                    explorer.judge(outcome)
                    if any(label.startswith("start orchestrator") for label, _, _ in choices.taken):
                        launched.add((first, second))
    assert not explorer.violations, _report(explorer)
    assert ("なし", "Claudeの枠が早く回復") in launched
    assert ("なし", "なし") not in launched


def test_an_open_vacancy_question_is_closed_only_after_a_success(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: False)
    monkeypatch.setattr(periodic, "JOBS", _JOBS)
    explorer = Explorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    MUTANTS.apply(request)
    node = Node(explorer.supervisor.state, World(), ())
    explorer.step(node)
    world, orchestrator = node.world, str(node.state.orchestrator)
    pick = world._pick
    with monkeypatch.context() as patch:
        patch.setattr(world, "_pick", lambda name, *options: "failed" if name == "vacancy" else pick(name, *options))
        for _ in range(2):
            world.now += supervisor_records.FAILURE_NOTICE_SECONDS
            world.sessions[orchestrator].status = "completed"
            explorer.step(node)
    assert "uwi" in node.state.failure_streaks["vacancy"]
    world.sessions[orchestrator].status = "running"
    closed = set()
    for advance in ADVANCES:
        for event in events(world):
            for child, _outcome, _choices in explorer.branches(node, advance, event, limit=2):
                explorer.judge(child)
                closed.add("vacancy" not in child.state.failure_streaks)
    assert not explorer.violations, _report(explorer)
    assert closed == {False, True}


def test_audit_after_a_full_refusal_is_settled_by_the_drain(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: False)
    monkeypatch.setattr(periodic, "JOBS", _JOBS)
    explorer = _DrainExplorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    MUTANTS.apply(request)
    node = Node(explorer.supervisor.state, World(), ())
    explorer.step(node)
    key = f"audit:{node.state.audit_attempt}"
    node.state.audit_launching = node.state.audit_refused_full = True
    node.state.audit_started_at = node.world.now
    node.world.refused_full.add(key)
    answered = set()
    for child, _outcome, choices in explorer.branches(node, ADVANCES[0], "なし", limit=2):
        explorer.judge(child)
        answered.update(label for label, _, _ in choices.taken if label.startswith(f"start {key}"))
        explorer.probe_drain(child, busy=False, failures=False)
    assert not explorer.violations, _report(explorer)
    assert {f"start {key}=full", f"start {key}=lost-response"} <= answered


@pytest.mark.parametrize("requested", [False, True])
def test_a_predecessor_that_resumed_is_not_replaced(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, requested: bool
) -> None:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: False)
    explorer = Explorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    MUTANTS.apply(request)
    state, world = explorer.supervisor.state, World()
    world.state = state
    world.other_candidate = True
    state.orchestrator = predecessor = world._launch("orchestrator:0")  # noqa: SLF001
    world.sessions[predecessor].quota = failure("running-wait", NOW)
    state.launch_attempt = 1
    world.reject("claude", NOW + 3600, at=NOW)
    state.pending_handoff = {
        "predecessor": predecessor,
        "reason": "利用上限",
        "note": "",
        "kind": supervisor_records.HANDOFF_USAGE,
    }
    if requested:
        world.keys["orchestrator:1"], world.replacing["orchestrator:1"] = "pending", predecessor
        state.launch_since = NOW
    node = Node(state, world, ())
    ends = set()
    wanted = {"なし", f"{predecessor}が解除で再開"}
    for first in sorted(events(world).keys() & wanted):
        for child, _outcome, _choices in explorer.branches(node, ADVANCES[0], first):
            explorer.judge(child)
            for second in sorted(events(child.world).keys() & wanted):
                for outcome, _status, _picked in explorer.branches(child, ADVANCES[0], second):
                    explorer.judge(outcome)
                    ends.add((first != "なし" or second != "なし", outcome.world.sessions[predecessor].conversation))
    assert not explorer.violations, _report(explorer)
    assert {(True, 1), (False, 2)} <= ends


@pytest.mark.parametrize("handoff", [False, True])
def test_a_crash_after_any_save_keeps_the_started_conversation(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, handoff: bool
) -> None:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: False)
    monkeypatch.setattr(periodic, "JOBS", _JOBS)
    explorer = Explorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    MUTANTS.apply(request)
    state, world = explorer.supervisor.state, World()
    world.state = state
    for key in failure_kinds.KINDS.keys() - {failure_kinds.STATE, failure_kinds.STEP}:
        state.failure_streaks[key] = {"reason": "失敗", "since": NOW - 60, "notified": False, "last": NOW - 60}
    if handoff:
        state.orchestrator = predecessor = world._launch("orchestrator:0")  # noqa: SLF001
        world.sessions[predecessor].status = "failed"
        state.generation = state.launch_attempt = 1
        state.pending_handoff = {"predecessor": predecessor, "reason": "交代", "note": ""}
        world.replacing["orchestrator:1"] = predecessor
    requested = f"orchestrator:{state.launch_attempt}"
    world.keys[requested], state.launch_since = "pending", NOW
    world.last_request = (requested, state.generation)
    node = Node(state, world, ())
    crashed = set()
    for elapsed in (ADVANCES[0], supervisor_records.LAUNCH_TIMEOUT_SECONDS):
        for child, _outcome, _choices in explorer.branches(node, elapsed, "なし", limit=3, crashes=True):
            explorer.judge(child)
            crashed.add(("強制終了" in child.trace[-1], f"status {requested}=started" in child.trace[-1]))
            for later, _status, _picked in explorer.branches(child, ADVANCES[0], "なし", limit=child.deviations + 1):
                explorer.judge(later)
    assert not explorer.violations, _report(explorer)
    assert crashed == set(itertools.product((False, True), repeat=2))


def _explore(
    request: pytest.FixtureRequest,
    directory: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    bounds: tuple[int, int],
    payg: bool,
    *,
    drain_failures: bool | None = None,
) -> Explorer:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: payg)
    monkeypatch.setattr(supervisor_limits, "observed_reset", lambda _engine, now: now + _LIMIT_RELEASE if payg else None)
    monkeypatch.setattr(periodic, "JOBS", _JOBS)
    MUTANTS.apply(request)
    AUDIT_PAYG_SUBMISSIONS.clear()
    started = time.monotonic()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        explorer = _DrainExplorer(directory)

        _mock_stage_candidates(explorer, monkeypatch)

        def drained(node: Node) -> None:
            assert drain_failures is not None
            for busy in (False, True):
                explorer.probe_drain(node, busy=busy, failures=drain_failures)

        states = explorer.explore(*bounds, probe=None if drain_failures is None else drained, crashes=bounds[0] == 2)
    seconds = time.monotonic() - started
    print(
        f"点検{bounds[0]}回・出来事と失敗{bounds[1]}個、従量課金{payg}: 状態{states}、点検{explorer.steps}回、{seconds:.1f}秒"
    )
    print("  " + ", ".join(f"{key} {count}" for key, count in sorted(explorer.outcomes.items())))
    print("  監査役の起動の送信: " + ", ".join(f"{key} {count}" for key, count in sorted(AUDIT_PAYG_SUBMISSIONS.items())))
    return explorer


def _report(explorer: Explorer) -> str:
    return "\n".join(f"{name}\n  " + "\n  ".join(trace) for name, trace in sorted(explorer.violations.items()))


@pytest.mark.parametrize("payg", [False, True])
@pytest.mark.parametrize(
    "bounds",
    [
        pytest.param((2, 2), id="short", marks=pytest.mark.cpu_limit(8.0, reason="点検2回までの組を列挙する")),
        *(
            pytest.param(
                bounds,
                id=name,
                marks=[
                    pytest.mark.skipif(
                        not _ALL,
                        reason="重い検査のため通常の試験から外す。"
                        "実行方法は.claude/skills/process-loop-supervisor-interleavings/SKILL.md",
                    ),
                    *HEAVY_SCENARIO_MARKS,
                ],
            )
            for name, bounds in (("wide", (3, 3)), ("deep", (4, 2)))
        ),
    ],
)
def test_every_sequence_keeps_the_supervisor_alive_and_stoppable(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, bounds: tuple[int, int], payg: bool
) -> None:
    explorer = _explore(request, tmp_path / "supervisor", monkeypatch, bounds, payg)
    assert explorer.outcomes and not explorer.violations, _report(explorer)


@pytest.mark.parametrize("payg", [False, True])
@pytest.mark.parametrize(
    ("bounds", "failures"),
    [
        pytest.param((2, 1), True, id="short", marks=pytest.mark.cpu_limit(8.0, reason="終了待ちの後の点検も列挙する")),
        *(
            pytest.param(
                bounds,
                failures,
                id=name,
                marks=[
                    pytest.mark.skipif(
                        not _ALL,
                        reason="重い検査のため通常の試験から外す。"
                        "実行方法は.claude/skills/process-loop-supervisor-interleavings/SKILL.md",
                    ),
                    *HEAVY_SCENARIO_MARKS,
                ],
            )
            for name, bounds, failures in (("failures", (2, 2), True), ("deep", (3, 2), False))
        ),
    ],
)
def test_draining_place_stops_exactly_when_the_work_is_done(
    request: pytest.FixtureRequest,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    bounds: tuple[int, int],
    failures: bool,
    payg: bool,
) -> None:
    explorer = _explore(request, tmp_path / "supervisor", monkeypatch, bounds, payg, drain_failures=failures)
    assert explorer.outcomes and not explorer.violations, _report(explorer)


_WAKE_DEADLINE = Property(
    "渡らない伝言は期限で交代する",
    "会話が動かないまま、伝言を足せないか受け取らない状態が900秒続けば、交代して後任へ項目を渡す",
    "終わった担当の成果がいつまでも届かず、WIの処理が止まる",
)


@pytest.mark.parametrize("failure", ["waiting", "refused"])
@pytest.mark.parametrize("duration", [899, 900])
@pytest.mark.parametrize("payg", [False, True])
def test_wake_deadline(
    request: pytest.FixtureRequest,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    duration: int,
    payg: bool,
) -> None:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: payg)
    explorer = Explorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    MUTANTS.apply(request)
    world = World()
    node = Node(explorer.supervisor.state, world, ())
    explorer.step(node)
    original, generation = node.state.orchestrator, node.state.generation
    assert original
    world.sessions[original].status = "completed"
    world.end("worker", "failed")
    pick = world._pick
    stuck = {"deliver": failure, "row": "waiting"}
    monkeypatch.setattr(world, "_pick", lambda name, *options: stuck.get(name) or pick(name, *options))
    explorer.step(node)
    world.now += 30
    explorer.step(node)
    world.now += duration
    explorer.step(node)
    changed = node.state.generation != generation or node.state.pending_handoff is not None
    assert changed == (duration == 900), _WAKE_DEADLINE.violated("渡らない伝言が期限で交代に至らない")
    monkeypatch.setattr(world, "_pick", pick)
    for _ in range(4):
        if "worker" in world.delivered:
            break
        world.now += 30
        explorer.step(node)
    assert "worker" in world.delivered, _WAKE_DEADLINE.violated("交代の後任へ項目が渡らない")
    explorer.judge(node)
    explorer.probe_recovery(node)
    assert not explorer.violations, _report(explorer)


_REMOTE_AUDIT = Property(
    "別の場所の監査と分担する",
    "この場所を含む進行中か成功した監査を見て見送ったら、相手の次の起動時刻を避けて照会する。失敗や対象外なら待たない",
    "同じ範囲を複数の場所で点検して利用枠を使うか、別の場所の失敗の後も監査が欠ける",
)


@pytest.mark.parametrize("status", ["running", "success", "failed"])
@pytest.mark.parametrize("age, retry", [(0, 600), (2880, 600), (3000, 480), (3119, 361), (3120, 600), (3599, 121), (3600, 0)])
@pytest.mark.parametrize("covered", [True, False])
def test_remote_audit_retry(request, tmp_path, monkeypatch, status, age, retry, covered):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    places = [supervisor_audit.local_key()] if covered else []
    remote = place_status.RemoteState(
        "peer", "peer", place_status.RUNNING, "Linux", {"age": age, "status": status, "places": places}
    )
    monkeypatch.setattr(world, "audit_remotes", lambda: [remote])
    deferred = covered and status != "failed" and age < 3600
    assert supervisor._plan_audit(NOW) is not deferred, _REMOTE_AUDIT.violated("別の場所の監査を見落とした")
    monkeypatch.setattr(world, "audit_remotes", lambda: [])
    delay = retry if deferred else 0
    if delay:
        assert not supervisor._plan_audit(NOW + delay - 1), _REMOTE_AUDIT.violated("待つ期限の前に起動する")
    assert supervisor._plan_audit(NOW + delay), _REMOTE_AUDIT.violated("待つ期限の後も起動しない")


def test_remote_audit_renews_before_the_deferred_place_rechecks(request, tmp_path, monkeypatch):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    interval = supervisor_records.AUDIT_INTERVAL_SECONDS
    audit = {"age": 0, "status": "success", "places": [supervisor_audit.local_key()]}
    remote = place_status.RemoteState("peer", "peer", place_status.RUNNING, "Linux", audit)
    monkeypatch.setattr(world, "audit_remotes", lambda: [remote])
    for hour in range(2):
        for age in range(0, interval + 61, 30):
            audit["age"] = age
            assert not supervisor._plan_audit(NOW + hour * (interval + 60) + age), _REMOTE_AUDIT.violated(
                "相手の次の起動と重なる"
            )
    audit["age"] = interval + 120
    assert supervisor._plan_audit(NOW + 2 * interval + 180), _REMOTE_AUDIT.violated("相手が次を始めなくても待ち続ける")


_REMOTE_SILENCE = Property(
    "稼働中だった場所の無応答を照会し直す",
    "直前に稼働中だった場所が1回答えない時は10分以内に照会し直してから決め、続けて答えないか初回から答えない時は監査を始める",
    "一時的な照会の失敗で同じ範囲を両方の場所で点検するか、相手に届かない間に監査が欠ける",
)


@pytest.mark.parametrize("silence", ["unanswered", "exception"])
@pytest.mark.parametrize("second", ["covering", "silent", "idle"])
def test_remote_silence_is_rechecked_once(request, tmp_path, monkeypatch, silence, second):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    local = supervisor_audit.local_key()
    covering = place_status.RemoteState(
        "peer", "peer", place_status.RUNNING, "Linux", {"age": 600, "status": "success", "places": [local]}
    )
    idle = place_status.RemoteState("peer", "peer", place_status.RUNNING, "Linux", {"age": 0, "status": "failed", "places": []})
    unanswered = place_status.RemoteState("peer", "peer", place_status.UNANSWERED)

    def silent():
        if silence == "exception":
            raise OSError("timeout")
        return [unanswered]

    monkeypatch.setattr(world, "audit_remotes", lambda: [covering])
    assert not supervisor._plan_audit(NOW), _REMOTE_SILENCE.violated("別の場所の監査を見落とした")
    retry = supervisor.state.audit_retry_at
    monkeypatch.setattr(world, "audit_remotes", silent)
    assert not supervisor._plan_audit(retry), _REMOTE_SILENCE.violated("1回の無応答で監査を始める")
    recheck = supervisor.state.audit_retry_at
    assert retry < recheck <= retry + 600, _REMOTE_SILENCE.violated("照会し直しが10分以内でない")
    assert not supervisor._plan_audit(recheck - 1), _REMOTE_SILENCE.violated("照会し直す前に監査を始める")
    answer = {"covering": lambda: [covering], "silent": silent, "idle": lambda: [idle]}[second]
    monkeypatch.setattr(world, "audit_remotes", answer)
    started = supervisor._plan_audit(recheck)
    assert started == (second != "covering"), _REMOTE_SILENCE.violated(
        "照会し直しの結果を使わない" if second == "covering" else "続けて答えない時に監査を始めない"
    )
    if second == "silent":
        monkeypatch.setattr(world, "audit_remotes", silent)
        assert supervisor._plan_audit(recheck + 3600), _REMOTE_SILENCE.violated("初回から答えない時に監査を始めない")


def test_remote_silence_recheck_avoids_the_next_remote_start(request, tmp_path, monkeypatch):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    local = supervisor_audit.local_key()
    interval = supervisor_records.AUDIT_INTERVAL_SECONDS
    margin = supervisor_audit._REMOTE_START_MARGIN
    unanswered = place_status.RemoteState("peer", "peer", place_status.UNANSWERED)
    for age in range(interval - 1020, interval - margin, 30):
        supervisor = Supervisor(tmp_path / f"supervisor-{age}", world)
        audit = {"age": age, "status": "success", "places": [local]}
        monkeypatch.setattr(
            world,
            "audit_remotes",
            lambda audit=audit: [place_status.RemoteState("peer", "peer", place_status.RUNNING, "Linux", audit)],
        )
        assert not supervisor._plan_audit(NOW), _REMOTE_SILENCE.violated("別の場所の監査を見落とした")
        retry = supervisor.state.audit_retry_at
        start = NOW + interval - age
        monkeypatch.setattr(world, "audit_remotes", lambda: [unanswered])
        if retry >= start - margin:
            continue
        assert not supervisor._plan_audit(retry), _REMOTE_SILENCE.violated("1回の無応答で監査を始める")
        recheck = supervisor.state.audit_retry_at
        assert abs(recheck - start) >= margin and recheck <= retry + 600, _REMOTE_SILENCE.violated(
            "照会し直しが相手の次の起動と重なる"
        )


def test_remote_silence_after_a_late_recheck_is_rechecked_again(request, tmp_path, monkeypatch):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    local = supervisor_audit.local_key()
    covering = place_status.RemoteState(
        "peer", "peer", place_status.RUNNING, "Linux", {"age": 600, "status": "success", "places": [local]}
    )
    monkeypatch.setattr(world, "audit_remotes", lambda: [covering])
    supervisor._plan_audit(NOW)
    monkeypatch.setattr(world, "audit_remotes", lambda: [place_status.RemoteState("peer", "peer", place_status.UNANSWERED)])
    assert not supervisor._plan_audit(supervisor.state.audit_retry_at)
    late = supervisor.state.audit_retry_at + 3600
    assert not supervisor._plan_audit(late), _REMOTE_SILENCE.violated("遅れた照会し直しの無応答で監査を始める")
    assert supervisor._plan_audit(supervisor.state.audit_retry_at), _REMOTE_SILENCE.violated("続けて答えない時に監査を始めない")


def test_remote_silence_of_another_place_is_rechecked(request, tmp_path, monkeypatch):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    local = supervisor_audit.local_key()

    def running(name, places):
        return place_status.RemoteState(
            name, name, place_status.RUNNING, "Linux", {"age": 600, "status": "success", "places": places}
        )

    def silent(name):
        return place_status.RemoteState(name, name, place_status.UNANSWERED)

    monkeypatch.setattr(world, "audit_remotes", lambda: [running("a", [local]), running("b", [])])
    assert not supervisor._plan_audit(NOW)
    monkeypatch.setattr(world, "audit_remotes", lambda: [silent("a"), running("b", [])])
    assert not supervisor._plan_audit(supervisor.state.audit_retry_at)
    monkeypatch.setattr(world, "audit_remotes", lambda: [running("a", []), silent("b")])
    assert not supervisor._plan_audit(supervisor.state.audit_retry_at), _REMOTE_SILENCE.violated(
        "別の場所の1回の無応答で監査を始める"
    )
    assert supervisor._plan_audit(supervisor.state.audit_retry_at), _REMOTE_SILENCE.violated("続けて答えない時に監査を始めない")


def test_audit_plan_logs_each_place(request, tmp_path, monkeypatch, capsys):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    local = supervisor_audit.local_key()
    covering = place_status.RemoteState(
        "peer", "peer", place_status.RUNNING, "Linux", {"age": 600, "status": "success", "places": [local]}
    )
    other = place_status.RemoteState("other", "other", place_status.STOPPED)
    monkeypatch.setattr(world, "audit_remotes", lambda: [covering, other])
    supervisor._plan_audit(NOW)
    monkeypatch.setattr(
        world, "audit_remotes", lambda: [place_status.RemoteState("peer", "peer", place_status.UNANSWERED), other]
    )
    supervisor._plan_audit(supervisor.state.audit_retry_at)
    supervisor._plan_audit(supervisor.state.audit_retry_at)
    lines = [line for line in capsys.readouterr().out.splitlines() if "監査役の起動の判断:" in line]
    assert len(lines) == 3, _REMOTE_SILENCE.violated("判断の照会結果がログにない")
    assert all("other 停止" in line for line in lines), _REMOTE_SILENCE.violated("判断の照会結果がログにない")
    assert "peer 稼働中（監査 success 600秒前" in lines[0] and "見送る" in lines[0]
    assert "peer 応答なし" in lines[1] and "照会し直す" in lines[1]
    assert "peer 応答なし" in lines[2] and "起動する" in lines[2]


def test_remote_silence_from_the_start_audits(request, tmp_path, monkeypatch):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    monkeypatch.setattr(world, "audit_remotes", lambda: [place_status.RemoteState("peer", "peer", place_status.UNANSWERED)])
    assert supervisor._plan_audit(NOW), _REMOTE_SILENCE.violated("初回から答えない時に監査を始めない")


MUTANTS = Mutants(
    "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
    (
        Mutant(
            "remote-silence-trusted",
            "直前に稼働中だった場所が1回答えないだけで、照会し直さずに監査役を起動する。",
            _REMOTE_SILENCE,
            (Swap(supervisor_audit, "_silenced", lambda _real: lambda *_args: []),),
            ("test_remote_silence_is_rechecked_once",),
            detail="1回の無応答で監査を始める",
        ),
        Mutant(
            "remote-silence-always-rechecked",
            "直前に稼働中でなかった場所の無応答でも照会し直し、監査役の起動を5分待つ。",
            _REMOTE_SILENCE,
            (Swap(supervisor_audit, "_silenced", lambda real: lambda *args: real(*args) or ["peer"]),),
            ("test_remote_silence_is_rechecked_once", "test_remote_silence_from_the_start_audits"),
            detail="初回から答えない時に監査を始めない",
        ),
        Mutant(
            "remote-audit-synchronized",
            "見送った場所が相手の次の起動と同時に照会する。",
            _REMOTE_AUDIT,
            (Swap(supervisor_audit, "_REMOTE_START_MARGIN", lambda _: 0),),
            ("test_remote_audit_renews_before_the_deferred_place_rechecks",),
            detail="相手の次の起動と重なる",
        ),
        Mutant(
            "remote-audit-ignored",
            "別の場所の監査を無視して、監査役を起動する。",
            _REMOTE_AUDIT,
            (Swap(sv.Supervisor, "_plan_audit", lambda _real: lambda *_args: True),),
            ("test_remote_audit_retry",),
            detail="別の場所の監査を見落とした",
        ),
        Mutant(
            "launch-query-uncaught",
            "起動の照会の例外を捕まえない。",
            supervisor_explorer_support.ALIVE,
            (Swap(sv.Supervisor, "_query_launch", _uncaught_query),),
            detail="点検が想定外の例外を出した",
        ),
        Mutant(
            "vacancy-query-uncaught",
            "空きの確認の例外を捕まえない。",
            supervisor_explorer_support.ALIVE,
            (Swap(sv.Supervisor, "_offer_vacancy", _uncaught_vacancy),),
            ("test_every_sequence_keeps_the_supervisor_alive_and_stoppable",),
            detail="点検が想定外の例外を出した",
        ),
        Mutant(
            "untried-failure-expired",
            "試していない時間を、失敗が止んだとみなす。",
            supervisor_explorer_support.QUESTION_KEPT,
            (Swap(sv.Supervisor, "_reconcile_stops", _expire_untried),),
            ("test_an_open_vacancy_question_is_closed_only_after_a_success",),
            detail="成功していない空きの確認のUWIを閉じた",
        ),
        Mutant(
            "failure-end-saved-midway",
            "失敗の記録を終えるたびに、呼び出し元の値がそろう前に状態を保存する。",
            supervisor_explorer_support.ADOPTED,
            (Swap(sv.Supervisor, "_failure_ended", _save_midway),),
            ("test_a_crash_after_any_save_keeps_the_started_conversation",),
            detail="始まった起動の会話を採用する前に、次の番号で起動した",
        ),
        Mutant(
            "stop-ignored",
            "停止要求を読まない。",
            supervisor_explorer_support.STOPPABLE,
            (Swap(sv.Supervisor, "_take_stop", lambda _real: lambda _supervisor: False),),
            detail="停止要求に従わなかった",
        ),
        Mutant(
            "launch-left-behind",
            "引き受けられた起動も取り下げたとみなして、次を起動する。",
            supervisor_explorer_support.OWNED,
            (Swap(sv.Supervisor, "_withdraw_launch", lambda _real: lambda *_args: True),),
            detail="誰も持たない会話が残った",
        ),
        Mutant(
            "handoff-starts-agent",
            "交代で前任の会話を替えず、前任を残したまま別の担当を起動する。",
            supervisor_explorer_support.ONE_WRITER,
            (Swap(sv.Supervisor, "_query_launch", _forget_predecessor),),
            detail="前任を破棄する前に、別の担当を後任として起動した",
        ),
        Mutant(
            "resumed-predecessor-replaced",
            "前任が解除で再開しても、交代を取り消さない。",
            supervisor_explorer_support.RESUMED_KEPT,
            (Swap(sv.Supervisor, "_cancel_usage_handoff", _only_look),),
            ("test_a_predecessor_that_resumed_is_not_replaced",),
            detail="利用上限の解除で再開した前任を、交代で止めた",
        ),
        Mutant(
            "stage-candidate-return-ignored",
            "待ち始めた時の判定を使い続け、候補の復帰を無視する。",
            supervisor_explorer_support.CANDIDATE_RETURN,
            (Swap(sv.Supervisor, "_admissions", _keep_refusals),),
            ("test_sequences_from_caller_only_wait_check_candidate_recovery",),
            detail="使える候補が戻っても起動を試さなかった",
        ),
        Mutant(
            "claude-recovery-ignored",
            "Claudeの枠の回復を確かめない。",
            supervisor_explorer_support.CLAUDE_RETURN,
            (Swap(sv.Supervisor, "_release_recovered_claude", lambda _real: lambda *_args: None),),
            ("test_early_recovery_ends_the_claude_wait",),
            detail="Claudeの枠が回復しても、除外と起動の待ちを終えなかった",
        ),
        Mutant(
            "usage-wait-renewed",
            "会話を残して解除を待つ間、点検のたびに同じ拒否を記録し直す。",
            supervisor_explorer_support.CLAUDE_RETURN,
            (Swap(sv.Supervisor, "_note_usage_wait", _renew_usage_wait),),
            ("test_early_recovery_ends_the_claude_wait",),
            detail="Claudeの枠が回復しても、除外と起動の待ちを終えなかった",
        ),
        Mutant(
            "wake-timeout-ignored",
            "伝言を受け取らない会話の期限を無視する。",
            _WAKE_DEADLINE,
            (Swap(sv.Supervisor, "_wake_expired", lambda _real: lambda *_args: False),),
            ("test_wake_deadline",),
            detail="渡らない伝言が期限で交代に至らない",
        ),
        Mutant(
            "drain-starts-audit",
            "終了待ちの間も、監査役を起動する。",
            _NO_NEW_WORK,
            (Swap(sv.Supervisor, "_audit", _audit_while_draining),),
            ("test_draining_place_stops_exactly_when_the_work_is_done",),
            detail="終了待ちの間に新しい仕事を始めた",
        ),
        Mutant(
            "drain-remains-ignored",
            "終了待ちで、残る担当を無視する。",
            _WAITS_FOR_WORK,
            (Swap(sv.Supervisor, "_check_drain", _forget_remains),),
            ("test_draining_place_stops_exactly_when_the_work_is_done",),
            detail="担当が残る間に止まった",
        ),
        Mutant(
            "drain-never-stops",
            "残る仕事がなくなっても、終了待ちを終えない。",
            _ENDS,
            (Swap(sv.Supervisor, "_drained", lambda _real: lambda *_args, **_options: False),),
            ("test_draining_place_stops_exactly_when_the_work_is_done",),
            detail="残る仕事がなくなっても、サービスを無効にして止まらなかった",
        ),
        Mutant(
            "drain-asks-refused-audit",
            "監査役の起動が満員で断られたことを忘れる。",
            _REFUSED_NOT_ASKED,
            (Swap(sv.Supervisor, "_audit", _forget_refusal),),
            ("test_draining_place_stops_exactly_when_the_work_is_done",),
            detail="満員で断られた起動の結果を尋ね、失敗とみなした",
        ),
        Mutant(
            "drain-drops-accepted-audit",
            "満員の後の起動が応答を失っても、満員の印を残す。",
            _ACCEPTED_COLLECTED,
            (Swap(sv.Supervisor, "_audit", _keep_refusal),),
            ("test_audit_after_a_full_refusal_is_settled_by_the_drain",),
            detail="受け付けられた監査役の起動の結果を尋ねずに捨てた",
        ),
        Mutant(
            "command-result-dropped",
            "定期の仕事のコマンドの、渡すと決まった結果も、渡すものなしとして扱う。",
            supervisor_explorer_support.COMMAND_RESULT,
            (
                Swap(
                    sv.Supervisor,
                    "_finish_command",
                    lambda real: lambda supervisor, key, _result: real(supervisor, key, CommandResult(False)),
                ),
            ),
            detail="コマンドを重ねて動かした、渡すと決まった結果を失った、又は不要な結果を渡した",
        ),
    ),
    judged_in=(supervisor_explorer_support,),
)
