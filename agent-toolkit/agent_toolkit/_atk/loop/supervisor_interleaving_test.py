"""スーパーバイザーの点検を、外部の操作の結果・会話の出来事・時間の経過の全ての組で進めて確かめる（有界の網羅検査）。

実際の`Supervisor`の点検を動かす。
agents_serverの操作は結果を選べる世界（`supervisor_world_support.py`の`World`）へ置き換え、工程の候補列、従量課金の可否、利用枠の観測も合成する。
到達した状態ごとに、性質の判定と、停止要求・環境の回復を試す分岐を行う。
性質、範囲、実行コマンドは`.claude/skills/process-loop-supervisor-interleavings/SKILL.md`にある。

pyfltr: allow-comment
"""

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
from agent_toolkit._atk.loop import periodic, supervisor_audit, supervisor_limits, supervisor_payg, supervisor_records
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop.supervisor_records import CommandResult
from agent_toolkit._atk.loop_state import drain, place_status
from agent_toolkit._testing import interleaving_mutants
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS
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
_MUTANT = interleaving_mutants.selected(
    "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
    (
        "launch-query-uncaught",
        "launch-left-behind",
        "handoff-starts-agent",
        "resumed-predecessor-replaced",
        "stop-ignored",
        "stage-candidate-return-ignored",
        "claude-recovery-ignored",
        "usage-wait-renewed",
        "command-result-dropped",
        "wake-timeout-ignored",
        "remote-audit-ignored",
        "drain-starts-audit",
        "drain-remains-ignored",
        "drain-never-stops",
    ),
)
"""既知の誤りの版。内容は`.claude/skills/process-loop-supervisor-interleavings/SKILL.md`「検査が働く証拠」にある。

pyfltr: allow-comment
"""
_LIMIT_RELEASE = 86400.0
_JOBS = tuple(job for job in periodic.JOBS if job.key in ("queue", periodic.EFFICIENCY_JOB))
"""コマンドで進める仕事は、処理の同じ仕事の代表として`queue`だけを動かす。  pyfltr: allow-comment"""


class _DrainExplorer(Explorer):
    """到達した状態から終了待ちにして、性質15から17を確かめる。  pyfltr: allow-comment"""

    def probe_drain(self, node: Node, *, busy: bool, failures: bool) -> None:
        """終了待ちにして外部の操作が成功すれば、担当が終わった時だけ止まること。

        `failures`では、最初の点検の外部の操作の1つが成功以外になる場合も全て調べる。
        途中でスーパーバイザーを起動し直しても、解除しても、同じ性質を保つ。  pyfltr: allow-comment
        """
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
                    self.violate("性質16: 担当が残る間に止まった", child)
            elif busy:
                child.trace = (*node.trace, label)
                self.violate("性質16: 担当が残る間に止まった", child)
            else:
                outcome = outcome if outcome == "stop" else self._drain_steps(child, RECOVERY_STEPS)
            child.trace = (*node.trace, label, "以後の外部の操作は全て成功")
            if child.world.new_work:
                self.violate("性質15: 終了待ちの間に新しい仕事を始めた", child)
            orchestrators = [s for s in child.world.sessions.values() if s.role == "orchestrator" and s.status == "running"]
            if outcome != "stop" or not child.world.disabled or drain.read(self.directory) is not None:
                self.violate("性質17: 残る仕事がなくなっても、サービスを無効にして止まらなかった", child)
            elif orchestrators:
                self.violate("性質17: 止まった後にオーケストレーターが残った", child)
        drain.clear(self.directory)

    def _drain_steps(self, node: Node, count: int) -> sv.Outcome:
        for _ in range(count):
            node.world.now += RECOVERY_STEP
            current = node.world.sessions.get(node.state.orchestrator or "")
            if current is not None and current.status == "running" and current.quota is None:
                current.status = "completed"
            node.world.hidden.clear()
            # 保存と読み直しを挟み、起動し直した時も続くことを合わせて確かめる。  # pyfltr: allow-comment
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
            self.violate("性質17: 解除の後に止まった", node)


def _mutate(monkeypatch: pytest.MonkeyPatch) -> None:
    """既知の誤りを`Supervisor`へ当てる。

    pyfltr: allow-comment
    """
    if _MUTANT == "launch-query-uncaught":

        def uncaught(_real: Any) -> Any:
            def query_launch(
                supervisor: sv.Supervisor,
                _now: float,
                key: str,
                arguments: supervisor_records.LaunchArguments,
                replaces: str | None,
            ) -> supervisor_records.Launch | None:
                return supervisor.ops.start(key, arguments, replaces)

            return query_launch

        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_query_launch", _MUTANT, uncaught)
    elif _MUTANT == "launch-left-behind":
        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_withdraw_launch", _MUTANT, lambda _real: lambda *_args: True)
    elif _MUTANT == "handoff-starts-agent":

        def forgets_predecessor(real: Any) -> Any:
            return lambda supervisor, now, key, arguments, _replaces: real(supervisor, now, key, arguments, None)

        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_query_launch", _MUTANT, forgets_predecessor)
    elif _MUTANT == "resumed-predecessor-replaced":

        def looks_only(_real: Any) -> Any:
            return lambda supervisor, _now: supervisor.ops.info(supervisor.state.orchestrator) and None

        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_cancel_usage_handoff", _MUTANT, looks_only)
    elif _MUTANT == "wake-timeout-ignored":
        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_wake_expired", _MUTANT, lambda _real: lambda *_args: False)
    elif _MUTANT == "remote-audit-ignored":
        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_plan_audit", _MUTANT, lambda _real: lambda *_args: True)
    elif _MUTANT == "stop-ignored":
        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_take_stop", _MUTANT, lambda _real: lambda _supervisor: False)
    elif _MUTANT == "stage-candidate-return-ignored":
        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_stage_candidates", _MUTANT, lambda _real: lambda *_args: [])
    elif _MUTANT == "claude-recovery-ignored":
        interleaving_mutants.replace(
            monkeypatch, sv.Supervisor, "_release_recovered_claude", _MUTANT, lambda _real: lambda *_args: None
        )
    elif _MUTANT == "usage-wait-renewed":

        def renewed(real: Any) -> Any:
            def note(supervisor: sv.Supervisor, *arguments: Any) -> None:
                supervisor.state.usage_wait_seen = None
                real(supervisor, *arguments)

            return note

        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_note_usage_wait", _MUTANT, renewed)
    elif _MUTANT == "drain-starts-audit":

        def with_audit(real: Any) -> Any:
            def audit(supervisor: sv.Supervisor, now: float) -> None:
                kept, supervisor.state.drain = supervisor.state.drain, None
                try:
                    real(supervisor, now)
                finally:
                    supervisor.state.drain = kept

            return audit

        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_audit", _MUTANT, with_audit)
    elif _MUTANT == "drain-remains-ignored":

        def forgetful(real: Any) -> Any:
            def check(supervisor: sv.Supervisor, now: float, *, fresh: bool = False) -> None:
                real(supervisor, now, fresh=fresh)
                if supervisor.state.drain is not None:
                    supervisor.state.drain["working"] = []

            return check

        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_check_drain", _MUTANT, forgetful)
    elif _MUTANT == "drain-never-stops":
        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_drained", _MUTANT, lambda _real: lambda *_a, **_k: False)
    elif _MUTANT == "command-result-dropped":

        def dropped(real: Any) -> Any:
            return lambda supervisor, key, _result: real(supervisor, key, CommandResult(False))

        interleaving_mutants.replace(monkeypatch, sv.Supervisor, "_finish_command", _MUTANT, dropped)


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
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: False)
    explorer = Explorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    if _MUTANT == "stage-candidate-return-ignored":
        _mutate(monkeypatch)
    state = explorer.supervisor.state
    state.rejected_engines = {"claude": NOW + 3600}
    state.launch_wait_until = NOW + 3600
    state.launch_wait_engines = ["claude"]
    state.launch_wait_candidates = []
    world = World()
    world.state = state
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
@pytest.mark.parametrize("recorded", [True, False])
def test_early_recovery_ends_the_claude_wait(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, wait: str, recorded: bool
) -> None:
    """後任を起動できずに待つ時、止まった会話の解除を待つ時、解除を待つ会話を残す時の、回復の前後の2点検を列挙する。

    `recorded`が偽なら、確認の起点を書かない版が保存した状態から起動し直す。  pyfltr: allow-comment
    """
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: False)
    explorer = Explorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    if _MUTANT in {"claude-recovery-ignored", "usage-wait-renewed"}:
        _mutate(monkeypatch)
    state = explorer.supervisor.state
    if recorded:
        state.claude_rejection = {"at": NOW, "limit_type": "seven_day"}
    world = World()
    world.state = state
    if wait == "launch":
        state.rejected_engines = {"claude": NOW + 4 * _LIMIT_RELEASE}
        state.launch_wait_until = NOW + 4 * _LIMIT_RELEASE
    elif wait == "kept-conversation":
        state.orchestrator = world._launch("orchestrator:0")  # noqa: SLF001
        world.sessions[state.orchestrator].quota = failure("running-wait", NOW)
        state.launch_attempt = 1
        state.claude_rejection = None
        if not recorded:
            state.rejected_engines = {"claude": NOW + _LIMIT_RELEASE}
    else:
        state.usage_limit_until = NOW + 4 * _LIMIT_RELEASE
        state.usage_wait_claude = True
        state.orchestrator = world._launch("orchestrator:0")  # noqa: SLF001
        world.sessions[state.orchestrator].status = "failed"
        state.launch_attempt = 1
    node = Node(state, world, ())
    if recorded and wait != "kept-conversation":
        world.note_claude_wait({})
    else:
        explorer.step(node)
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


@pytest.mark.parametrize("requested", [False, True])
def test_a_predecessor_that_resumed_is_not_replaced(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, requested: bool
) -> None:
    """利用上限で決めた交代がまだ始まらない間に前任が再開する順序を、2点検分列挙する。

    `requested`が真なら、担当のプロセスが引き受けていない交代の依頼がある。  pyfltr: allow-comment
    """
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: False)
    explorer = Explorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    if _MUTANT == "resumed-predecessor-replaced":
        _mutate(monkeypatch)
    state, world = explorer.supervisor.state, World()
    world.state = state
    world.other_candidate = True
    state.orchestrator = predecessor = world._launch("orchestrator:0")  # noqa: SLF001
    world.sessions[predecessor].quota = failure("running-wait", NOW)
    state.launch_attempt = 1
    state.rejected_engines = {"claude": NOW + 3600}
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


def _explore(
    directory: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    bounds: tuple[int, int],
    payg: bool,
    *,
    drain_failures: bool | None = None,
) -> Explorer:
    """`drain_failures`を渡すと、停止要求と回復の代わりに終了待ちを試す。  pyfltr: allow-comment"""
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: payg)
    monkeypatch.setattr(supervisor_limits, "observed_reset", lambda _engine, now: now + _LIMIT_RELEASE if payg else None)
    monkeypatch.setattr(periodic, "JOBS", _JOBS)
    _mutate(monkeypatch)
    AUDIT_PAYG_SUBMISSIONS.clear()
    started = time.monotonic()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        explorer = _DrainExplorer(directory)

        _mock_stage_candidates(explorer, monkeypatch)

        def drained(node: Node) -> None:
            assert drain_failures is not None
            for busy in (False, True):
                explorer.probe_drain(node, busy=busy, failures=drain_failures)

        states = explorer.explore(*bounds, probe=None if drain_failures is None else drained)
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
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, bounds: tuple[int, int], payg: bool
) -> None:
    explorer = _explore(tmp_path / "supervisor", monkeypatch, bounds, payg)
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
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, bounds: tuple[int, int], failures: bool, payg: bool
) -> None:
    explorer = _explore(tmp_path / "supervisor", monkeypatch, bounds, payg, drain_failures=failures)
    assert explorer.outcomes and not explorer.violations, _report(explorer)


@pytest.mark.parametrize("failure", ["waiting", "refused"])
@pytest.mark.parametrize("duration", [899, 900])
@pytest.mark.parametrize("payg", [False, True])
def test_wake_deadline(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failure: str, duration: int, payg: bool
) -> None:
    monkeypatch.setattr(payg_launch, "available", lambda _engine, _role: payg)
    explorer = Explorer(tmp_path / "supervisor")
    _mock_stage_candidates(explorer, monkeypatch)
    if _MUTANT == "wake-timeout-ignored":
        _mutate(monkeypatch)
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
    # 会話が動いていないと初めて見た点検から数える。  # pyfltr: allow-comment
    world.now += 30
    explorer.step(node)
    world.now += duration
    explorer.step(node)
    changed = node.state.generation != generation or node.state.pending_handoff is not None
    assert changed == (duration == 900), "性質14: 渡らない伝言が期限で交代に至らない"
    monkeypatch.setattr(world, "_pick", pick)
    for _ in range(4):
        if "worker" in world.delivered:
            break
        world.now += 30
        explorer.step(node)
    assert "worker" in world.delivered
    explorer.judge(node)
    explorer.probe_recovery(node)
    assert not explorer.violations, _report(explorer)


@pytest.mark.parametrize("status", ["running", "success", "failed"])
@pytest.mark.parametrize("age", [0, 3599, 3600])
@pytest.mark.parametrize("covered", [True, False])
def test_remote_audit_retry(tmp_path, monkeypatch, status, age, covered):
    if _MUTANT == "remote-audit-ignored":
        _mutate(monkeypatch)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    places = [supervisor_audit.local_key()] if covered else []
    remote = place_status.RemoteState(
        "peer", "peer", place_status.RUNNING, "Linux", {"age": age, "status": status, "places": places}
    )
    monkeypatch.setattr(world, "audit_remotes", lambda: [remote])
    deferred = covered and status != "failed" and age < 3600
    assert supervisor._plan_audit(NOW) is not deferred, "別の場所の監査を見落とした"
    monkeypatch.setattr(world, "audit_remotes", lambda: [])
    delay = min(600, 3600 - age) if deferred else 0
    if delay:
        assert not supervisor._plan_audit(NOW + delay - 1)
    assert supervisor._plan_audit(NOW + delay)
