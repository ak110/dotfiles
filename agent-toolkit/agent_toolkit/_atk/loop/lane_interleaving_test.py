"""レーンの状態機械と作用の実行器を、外部の結果の全ての順序で動かして不変条件を確かめる有界の網羅検査。  pyfltr: allow-comment

状態の遷移は実物の`machine.step`・`lane_rules.lane_op`、作用は実物の`lanes.execute`（`launches`を含む）で動かす。
偽るのはagents_serverとWIキューの応答だけで、起動・配送・停止の結果は非決定の選択肢として列挙する。
手順と性質は`.claude/skills/lane-machine-interleavings/SKILL.md`にある。
"""

from __future__ import annotations

import dataclasses
import inspect
import os
import pathlib
import re
import subprocess
import textwrap
import time
import types
import typing
from collections.abc import Callable, Sequence

import pytest

from agent_toolkit._atk.loop import children, jobs, lane_rules, lanes, launches, machine, observe, sessions, work
from agent_toolkit._atk.loop import model as m
from agent_toolkit._testing.lane_interleaving_explore import Node, explore, step
from agent_toolkit._testing.lane_interleaving_world import (
    CURRENT,
    HEAD,
    NOW,
    REPO,
    SCHEDULER,
    Blocked,
    Registrations,
    Server,
    World,
    queue_snapshot,
    settled_states,
)

P = m.LanePhase


RESOURCES = m.LaneResources(record_path="/nonexistent/lane.json", repo_path="/repo", worktree="/wt", branch="b", ready=True)


def _lane(lane_id: str, phase: m.LanePhase, **fields: typing.Any) -> m.Lane:
    values: dict[str, typing.Any] = {
        "uid": f"{lane_id}-u",
        "repo": REPO,
        "wis": (f"{lane_id}.md",),
        "phase_since": NOW,
        "created_at": NOW,
        "leased": True,
        "resources": RESOURCES,
    }
    return m.Lane(lane_id=lane_id, phase=phase, **{**values, **fields})


def _node(*items: m.Lane, world: World, budget: Budget) -> Node:
    state = m.LoopState(scheduler_id=SCHEDULER, last_seq=1, lanes={item.lane_id: item for item in items})
    return Node(state=state, world=world, faults=budget.faults, users=budget.users, clock=NOW)


def _world(*items: m.Lane) -> World:
    return World(
        wis={item.lane_id: item.wis for item in items},
        queue={name: ("processing", SCHEDULER) for item in items for name in item.wis},
    )


def _working(lane_id: str, phase: m.LanePhase, **fields: typing.Any) -> tuple[m.Lane, World]:
    """担当が起動済みで、実装開始を受けたレーン。起動の記録も実物と同じく持つ。  pyfltr: allow-comment"""
    order = m.Order(delivery_id=f"{lane_id}-u-g0-order", verb="実装開始", text="実装を始める")
    item = _lane(lane_id, phase, launches=1, **fields)
    world = _world(item)
    sid = world.session(lane_id, ("実装開始", None))
    world.received.append((sid, "実装開始", None, order.delivery_id))
    world.deliveries[f"{sid}|{order.delivery_id}"] = "accepted"
    rid = launches.request_id(SCHEDULER, f"lane:{item.uid}:start:0")
    world.launches[rid] = {"lane": lane_id, "state": "started", "session": sid, "candidate": None}
    return item.model_copy(update={"session_id": sid, "order": order.model_copy(update={"delivered_to": sid})}), world


@dataclasses.dataclass(frozen=True)
class Budget:
    """外部の障害（起動・配送の不明、担当の終了、統括の停止など）とユーザーの要求の回数の上限。  pyfltr: allow-comment"""

    faults: int
    users: int


def _launching(budget: Budget) -> Node:
    item = _lane("lane-01", P.LAUNCHING)
    return _node(item, world=_world(item), budget=budget)


def _handoff(budget: Budget) -> Node:
    item, world = _working("lane-01", P.IMPLEMENTING)
    return _node(item, world=world, budget=budget)


def _permits(budget: Budget) -> Node:
    """同じリポジトリで統合を承認済みの2レーン。先に承認したレーンへ統合許可を出した直後から始める。  pyfltr: allow-comment"""
    first, world = _working("lane-01", P.INTEGRATION_REVIEW, accepted=True, approved_head=HEAD, phase_since=NOW - 10)
    second, other = _working("lane-02", P.INTEGRATION_REVIEW, accepted=True, approved_head=HEAD)
    other.sessions = {"s-2": {**other.sessions.pop("s-1")}}
    other.received = [("s-2", verb, head, did) for _, verb, head, did in other.received]
    other.deliveries = {key.replace("s-1|", "s-2|"): value for key, value in other.deliveries.items()}
    other.launches = {rid: {**record, "session": "s-2"} for rid, record in other.launches.items()}
    second = second.model_copy(
        update={"session_id": "s-2", "order": second.order.model_copy(update={"delivered_to": "s-2"}) if second.order else None}
    )
    world.wis.update(other.wis)
    world.queue.update(other.queue)
    world.sessions.update(other.sessions)
    world.received += other.received
    world.deliveries.update(other.deliveries)
    world.launches.update(other.launches)
    world.counter = 2
    node = _node(first, second, world=world, budget=budget)
    return step(node, m.RunStarted(scheduler_id=SCHEDULER, pid=1, version="t"))


def _paused(budget: Budget) -> Node:
    """一時停止し、担当の停止に再試行の上限まで失敗したレーン。次の停止の失敗を少ない予算で調べる。  pyfltr: allow-comment"""
    item, world = _working("lane-01", P.IMPLEMENTING)
    lane = item.model_copy(
        update={"phase": P.ESCALATED, "resume_phase": P.IMPLEMENTING, "paused": True, "attempts": lane_rules.ATTEMPTS}
    )
    return dataclasses.replace(_node(lane, world=world, budget=budget), user_paused=frozenset({lane.lane_id}))


def _creating(budget: Budget) -> Node:
    """所有登録をまだ作っていないレーン。作成が返らない間の打ち切りと、作成後・記録前の停止を調べる。  pyfltr: allow-comment"""
    item = _lane("lane-01", P.LAUNCHING, resources=None)
    return _node(item, world=_world(item), budget=budget)


SCENARIOS: dict[str, Callable[[Budget], Node]] = {
    "create": _creating,
    "launch": _launching,
    "handoff": _handoff,
    "permits": _permits,
    "paused": _paused,
}
# 通常の試験（CI）の予算と、環境変数で選ぶ全量の予算。全量は数分かかるので通常の試験では動かさない。  # pyfltr: allow-comment
BUDGETS: dict[str, dict[str, Budget]] = {
    "ci": {
        "create": Budget(1, 1),
        "launch": Budget(1, 1),
        "handoff": Budget(1, 1),
        "permits": Budget(0, 1),
        "paused": Budget(1, 1),
    },
    "all": {
        "create": Budget(1, 1),
        "launch": Budget(2, 1),
        "handoff": Budget(2, 1),
        "permits": Budget(1, 1),
        "paused": Budget(2, 1),
    },
}
# 全量の実行で到達を確かめる遷移。障害の注入が検査の中で実際に起きたことを示す。  # pyfltr: allow-comment
_COMMON = {
    "*.send_to_lane[ambiguous_accepted,continue]->unconfirmed",
    "*.send_to_lane[ambiguous_lost,continue]->unconfirmed",
    "*.send_to_lane[accepted,crash]",
    "*.stop_worker[stopped,crash]",
    "*.stop_worker[still_running,continue]->failed",
    "judge.escalate[*->ask_user]",
    "judge.escalate[*->retry]",
    "user.resume_lane[*]",
    "user.abandon_lane[*]",
    "user.pause_lane[*]",
    "*.turn_ends",
    "*.lost",
    "runner.reads_ends",
    "runner.checks_gone",
}
_LAUNCHES = {
    "*.start_worker[pending,continue]->pending",
    "*.start_worker[started,crash]",
    "*.start_worker[unknown_candidate,continue]->unconfirmed",
    "*.start_worker[unknown_none,continue]->unconfirmed",
    "*.stop_worker[]->pending",
    "*.stop_worker[]->unconfirmed",
    "clock.passes_launch_wait",
}
REACHED: dict[str, set[str]] = {
    "create": {
        "*.create_lane[held]",
        "*.create_lane.returns[created,continue]->ok",
        "*.create_lane.harvest",
        "*.create_lane[created,crash]",
        "*.create_lane[prepare_failed]->failed",
        "*.create_lane[]->ok",
        "*.finish_lane[removed,continue]->ok",
        "*.finish_lane[retained]->retained",
        "user.abandon_lane[*]",
    },
    "launch": _COMMON | _LAUNCHES | {"*.start_worker[unknown_launched,continue]->unconfirmed", "*.start_worker[]->refused"},
    "handoff": _COMMON | _LAUNCHES | {"server.settles[handoff-*->started]", "*.stop_worker[held]", "*.stop_worker.harvest"},
    "permits": _COMMON,
    "paused": {
        "*.stop_worker[still_running,continue]->failed",
        "*.stop_worker[stopped,continue]->ok",
        "*.stop_worker[held]",
        "*.stop_worker.returns[stopped,continue]->ok",
        "*.stop_worker.harvest",
    },
}
MODE = "all" if os.environ.get("AGENT_TOOLKIT_LANE_MACHINE_INTERLEAVINGS") == "all" else "ci"


@pytest.fixture(name="world_server", autouse=True)
def _world_server(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    def server(args: Sequence[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        world, oracle = CURRENT[0]
        return Server(world, oracle)(args, **kwargs)

    def blocked(_seconds: float) -> None:
        raise Blocked

    clock = types.SimpleNamespace(monotonic=time.monotonic, time=time.time, sleep=blocked)
    monkeypatch.setattr(children, "atk", server)
    monkeypatch.setattr(children, "ensure_service", lambda _session: None)
    journal = types.SimpleNamespace(journal=lambda _scheduler: CURRENT[0][0].journal)
    monkeypatch.setattr(children, "agents_server", lambda: journal)
    monkeypatch.setattr(launches, "time", clock, raising=False)
    monkeypatch.setattr(lanes, "time", clock, raising=False)
    monkeypatch.setattr(lanes, "lane_directory", lambda lane_id: tmp_path / "lanes" / lane_id)
    monkeypatch.setattr(lanes, "_fresh", lambda lane: {"cwd": str(tmp_path), "lane": lane.lane_id})
    monkeypatch.setattr(observe, "read_queue", lambda: queue_snapshot(CURRENT[0][0]))
    monkeypatch.setattr(observe, "settled_states", lambda names: settled_states(CURRENT[0][0], names))
    absent = types.SimpleNamespace(absent=True)
    monkeypatch.setattr(lanes.lane_records, "common", lambda _repo: "/repo/.git")
    monkeypatch.setattr(lanes.lane_records, "resource_state", lambda _record: absent)
    monkeypatch.setattr(lanes.lane_records, "session_directory", lambda _session: Registrations())
    target = types.SimpleNamespace(worktree=pathlib.Path("/repo"), branch="main", default_branch="main")
    monkeypatch.setattr(lanes, "repository", lambda _repo: target)


@pytest.mark.timeout(600)
@pytest.mark.cpu_limit(
    4.0,
    reason="有界の網羅検査。通常の試験の予算で最大のlaunch（約5,200状態）を約3秒で列挙する。全量は環境変数で別に実行する",
)
@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_every_order_keeps_the_lane_invariants(scenario: str) -> None:
    budget = BUDGETS[MODE][scenario]
    result = explore(SCENARIOS[scenario](budget))
    print(f"{scenario}（{MODE}、{budget}）: 到達状態 {result.states}、回収 {sorted(result.closed)}")
    print("  到達した遷移: " + "、".join(sorted(result.covered)))
    if result.counterexample is not None:
        print(f"反例 {result.counterexample[0]}: {' / '.join(result.counterexample[1])}")
    assert result.counterexample is None, result.counterexample
    assert {"*:adopted", "*:returned"} <= {re.sub(r"lane-\d\d", "*", name) for name in result.closed}
    if MODE == "all":
        assert REACHED[scenario] <= result.covered, sorted(REACHED[scenario] - result.covered)


def _mutate(monkeypatch: pytest.MonkeyPatch, owner: typing.Any, name: str, edits: Sequence[tuple[str, str]]) -> None:
    """実物の関数の源を書き換えて差し替える。修正を戻した版で検査が落ちることを確かめる。  pyfltr: allow-comment"""
    function = getattr(owner, name)
    source = textwrap.dedent(inspect.getsource(function))
    for old, new in edits:
        assert source.count(old) == 1, f"{name}に対照の書き換え元が無い: {old}"
        source = source.replace(old, new)
    module = inspect.getmodule(function)
    namespace = dict(vars(module))
    exec(compile(source, f"<対照 {name}>", "exec"), namespace)  # noqa: S102  # pylint: disable=exec-used
    monkeypatch.setattr(owner, name, namespace[name])
    for kind, handler in list(machine._HANDLERS.items()):  # pylint: disable=protected-access
        if handler is function:
            monkeypatch.setitem(machine._HANDLERS, kind, namespace[name])  # pylint: disable=protected-access


CONTROLS: dict[str, tuple[str, int, str, typing.Any, str, list[tuple[str, str]]]] = {
    "key-released-before-harvest": (
        "create",
        1,
        "one-job",
        jobs.Jobs,
        "_run",
        [
            (
                "        self._done.append((key, finish))",
                "        del self._reserved[key]\n        self._done.append((key, finish))",
            )
        ],
    ),
    "unprepared-registration-starts": (
        "create",
        1,
        "start-prepared",
        lane_rules,
        "lane_op",
        [("if lane.resources is None or not lane.resources.ready:", "if lane.resources is None:")],
    ),
    "registration-only-from-create": (
        "create",
        1,
        "keep-record",
        lanes,
        "execute",
        [
            (
                "resources = _registered(lane, session) if lane.resources is None or not lane.resources.ready else None",
                "resources = _registered(lane, session) if isinstance(op, m.CreateLane) else None",
            )
        ],
    ),
    "pause-reply-before-stop": (
        "handoff",
        1,
        "pause-reply",
        machine,
        "_apply_lane_action",
        [
            (
                "            launch_pending_since=None,\n        )\n        return None",
                "            launch_pending_since=None,\n        )\n"
                '        return m.AppliedAction(kind=action.kind, ok=True, detail="止めた")',
            )
        ],
    ),
    "paused-stop-failure-judged": (
        "paused",
        1,
        "pause",
        lane_rules,
        "lane_op_finished",
        [("elif lane.paused and isinstance(op, m.StopWorker):", "elif False:")],
    ),
    "paused-successor-runs": (
        "handoff",
        2,
        "pause-stopped",
        lane_rules,
        "lane_op",
        [
            (
                "if lane.paused and not lane.stopped and not lane.launch_unconfirmed:",
                "if lane.paused and lane.session_id is not None and not (lane.stopped or lane.session_ended):",
            )
        ],
    ),
    "unregistered-end-dropped": (
        "launch",
        2,
        "progress",
        sessions,
        "_ends",
        [("if parts[1] in known:", "if parts[1] in known or parts[1] not in lanes:")],
    ),
    "escalated-end-dropped": (
        "handoff",
        2,
        "progress",
        lane_rules,
        "_ended",
        [("if lane.phase is m.LanePhase.ESCALATED and lane.resume_phase in m.WORKING_PHASES:", "if False:")],
    ),
    "blocking-handoff-start": (
        "handoff",
        1,
        "blocking",
        launches,
        "handoff",
        [
            (
                'return _submit(scheduler_id, _handoff_id(predecessor), lambda: {"handoff_from": predecessor}, directory)',
                'path = directory / "handoff.json"\n'
                "    path.parent.mkdir(parents=True, exist_ok=True)\n"
                '    path.write_text(json.dumps({"handoff_from": predecessor}), encoding="utf-8")\n'
                '    children.atk(["agents", "start", "--arguments-file", str(path)], session_id=scheduler_id)\n'
                "    return _status(scheduler_id, _handoff_id(predecessor))",
            )
        ],
    ),
    "unknown-candidate": (
        "handoff",
        2,
        "pause-reply",
        lanes,
        "_workers",
        [
            ("else record.candidate", "else None"),
            ('elif record.state == "unknown":\n            unknown.append(record.request_id)', "elif False:\n            pass"),
        ],
    ),
    "paused-report-advances": (
        "handoff",
        1,
        "pause",
        machine,
        "_lane_report",
        [("if lane.paused and not finished:", "if False:")],
    ),
    "resume-reissues-permit": (
        "permits",
        1,
        "one-id",
        machine,
        "_resume",
        [
            ("order=lane.order, nudge=nudge,", "order=lane.order if undelivered_before else None, nudge=None,"),
            (
                "    nudge = lane.nudge if",
                "    undelivered_before = lane.order is not None and (\n"
                "        lane.order.delivered_to != lane.session_id or lane.session_ended\n"
                "    )\n"
                "    nudge = lane.nudge if",
            ),
            (
                'work.nudge(resumed, "続行", "エスカレーションが解けた。相の作業を再開する")',
                'work.order(resumed, "統合許可" if phase is m.LanePhase.INTEGRATING else "続行", "再開", '
                "approved_head=resumed.approved_head)",
            ),
            ("nudge is None and not undelivered and not resumed.session_ended", "order is None"),
        ],
    ),
    "paused-lane-gets-permit": (
        "permits",
        1,
        "pause",
        work.Work,
        "settle",
        [("lane.accepted and lane.phase is m.LanePhase.INTEGRATION_REVIEW", "lane.accepted")],
    ),
    "slot-by-phase": (
        "permits",
        1,
        "one-permit",
        work.Work,
        "settle",
        [("if lane.integration}", "if lane.phase is m.LanePhase.INTEGRATING}")],
    ),
    "blocking-launch-wait": (
        "launch",
        1,
        "blocking",
        lanes,
        "_launched",
        [('    if found.state == "pending":\n', '    if found.state == "pending":\n        time.sleep(2.0)\n')],
    ),
    "integrated-retention-released": (
        "create",
        1,
        "keep-record",
        lane_rules,
        "_close",
        [('(op.outcome != "adopted" or cleanup is not None)', '(op.outcome != "adopted")')],
    ),
    "early-report-dropped": (
        "launch",
        1,
        "progress",
        machine,
        "_lane_report",
        [('if phase is m.LanePhase.LAUNCHING and report.phase in ("plan_ready", "blocked"):', "if False:")],
    ),
    "stall-judged-again": (
        "handoff",
        1,
        "judged-once",
        work.Work,
        "stall",
        [("if lane.paused or (seen is not None and lane.judged_stall == seen):", "if lane.paused:")],
    ),
    "undelivered-nudge-dropped": (
        "handoff",
        2,
        "progress",
        machine,
        "_resume",
        [("lane.nudge.delivered_to != lane.session_id", "lane.nudge.unconfirmed_to is not None")],
    ),
}

# 1つの対照で併せて戻す修正。同じ止まり方の繰り返しは、採用済みのWIを認めない回収の失敗で起きる。  # pyfltr: allow-comment
ALSO: dict[str, list[tuple[typing.Any, str, list[tuple[str, str]]]]] = {
    "paused-stop-failure-judged": [
        (work.Work, "stall", [("if lane.paused or (seen", "if (seen")]),
    ],
    "stall-judged-again": [
        (lanes, "_disposition", [('return _SETTLED.get(settled or "", "キューに無い")', 'return "キューに無い"')]),
    ],
}


@pytest.mark.cpu_limit(3.0, reason="陰性対照は最初の反例で止まる。最大のescalated-end-droppedは約5,500状態を列挙する")
@pytest.mark.parametrize("control", sorted(CONTROLS))
def test_the_check_fails_when_a_fix_is_reverted(monkeypatch: pytest.MonkeyPatch, control: str) -> None:
    scenario, faults, violation, owner, name, edits = CONTROLS[control]
    _mutate(monkeypatch, owner, name, edits)
    for also in ALSO.get(control, ()):
        _mutate(monkeypatch, *also)
    result = explore(SCENARIOS[scenario](Budget(faults, 1)))
    assert result.counterexample is not None, f"{control}: 反例が無い（{result.states}状態）"
    print(f"{control}: {result.counterexample[0]}（{result.states}状態）: {' / '.join(result.counterexample[1])}")
    assert result.counterexample[0] == violation
