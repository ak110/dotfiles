"""レーンの網羅検査の探索。外部の出来事を列挙し、実物の`machine.step`で畳み込んで不変条件を確かめる。  pyfltr: allow-comment

手順と性質は`.claude/skills/lane-machine-interleavings/SKILL.md`にある。
"""

from __future__ import annotations

import collections
import copy
import dataclasses
import json
import re
import threading
import typing
from collections.abc import Callable, Iterator

from agent_toolkit._atk.loop import jobs, lane_rules, lanes, machine, sessions, work
from agent_toolkit._atk.loop import model as m
from agent_toolkit._testing.lane_interleaving_world import (
    CURRENT,
    HEAD,
    KEYED_VERBS,
    NOW,
    Blocked,
    Crash,
    Held,
    Oracle,
    World,
    choices,
)

P = m.LanePhase


@dataclasses.dataclass(frozen=True)
class Job:
    """runnerが受け付けたレーンの仕事。返るまで結果が無く、返った後は周期が畳み込むまで結果を持つ。  pyfltr: allow-comment"""

    op: m.LaneOp
    lane: m.Lane
    result: m.LaneOpFinished | None = None


@dataclasses.dataclass(frozen=True)
class Node:
    state: m.LoopState
    world: World
    faults: int
    users: int
    clock: float
    cursor: int = 0
    user_paused: frozenset[str] = frozenset()
    early_reply: bool = False
    jobs: tuple[Job, ...] = ()
    """返らない呼び出しで残る仕事と、返ったが周期がまだ畳み込んでいない仕事。  pyfltr: allow-comment"""
    overlap: bool = False
    """同じレーンの仕事が残る間に、そのレーンの次の操作を受け付けた。  pyfltr: allow-comment"""
    judged: frozenset[tuple[str, str, str, str]] = frozenset()
    """相が変わらない間に判断へ上申した止まり方（レーンの実体、原因、止まった相、障害の詳細）。  pyfltr: allow-comment"""
    rejudged: bool = False
    """同じ止まり方を、相が変わらないまま判断へ再び上申した。  pyfltr: allow-comment"""


def step(node: Node, body: typing.Any, world: World | None = None, **budget: typing.Any) -> Node:
    event = m.Event(seq=node.state.last_seq + 1, at=node.clock, key="k", body=body)
    stepped = machine.step(node.state, event).state
    after = stepped.model_copy(update={"outbox": {}, "inflight": {}})
    world = world or node.world
    judged, rejudged = _judged(node.judged, stepped)
    return dataclasses.replace(
        node,
        state=after,
        world=world,
        early_reply=node.early_reply or _early_reply(node.state, body, stepped, world),
        judged=judged,
        rejudged=node.rejudged or rejudged,
        **budget,
    )


def _judged(
    before: frozenset[tuple[str, str, str, str]], after: m.LoopState
) -> tuple[frozenset[tuple[str, str, str, str]], bool]:
    """相が変わらない間の上申を積み、同じ止まり方の2回目の判断を見つける（判断の失敗の再判断は除く）。  pyfltr: allow-comment"""
    phases = {lane.uid: str(_phase(lane)) for lane in after.lanes.values()}
    kept = {item for item in before if phases.get(item[0]) == item[2]}
    again = False
    for effect in after.outbox.values():
        source = effect.input if isinstance(effect, m.StartJudgment) and effect.attempt == 1 else None
        if not isinstance(source, m.EscalateInput) or source.problem.lane_id not in after.lanes:
            continue
        lane = after.lanes[source.problem.lane_id]
        item = (lane.uid, source.problem.kind, str(_phase(lane)), source.problem.detail)
        again = again or item in kept
        kept.add(item)
    return frozenset(kept), again


def _early_reply(before: m.LoopState, body: typing.Any, after: m.LoopState, world: World) -> bool:
    """一時停止の成功を、担当が動いているうちに応答したか。  pyfltr: allow-comment"""
    targets = {waiting.request_id: lane_id for waiting in before.waiting_responses.values() for lane_id in waiting.lanes}
    if isinstance(body, m.RequestReceived) and body.request.lane is not None:
        targets[body.request.request_id] = typing.cast(typing.Any, body.request.action).lane_id
    for effect in after.outbox.values():
        if not isinstance(effect, m.WriteResponse):
            continue
        lane_id = targets.get(effect.response.request_id, "")
        paused = any(action.kind == "pause_lane" and action.ok for action in effect.response.actions)
        if paused and world.running(lane_id):
            return True
    return False


def _key_of(uid: str) -> str:
    return f"lane:{uid}"


def _reserved(node: Node) -> set[str]:
    """残る仕事を実物の`jobs.Jobs`へ積み直し、runnerが受け付けない鍵を返す。  pyfltr: allow-comment

    返った仕事は終わるまで待ち、返らない仕事は止めたまま、`busy`を問う。畳み込み（`harvest`）はしない。
    """
    if not node.jobs:
        return set()
    executor = jobs.Jobs(threading.Event())
    for job in node.jobs:
        if job.result is not None:
            executor.submit(_key_of(job.op.lane_uid), lambda: None, lambda _value: None)
    executor.settle()
    gate = threading.Event()
    for job in node.jobs:
        if job.result is None:
            executor.submit(_key_of(job.op.lane_uid), gate.wait, lambda _value: None)
    try:
        return {_key_of(job.op.lane_uid) for job in node.jobs if executor.busy(_key_of(job.op.lane_uid))}
    finally:
        gate.set()
        executor.settle()


def _ops(node: Node) -> Iterator[tuple[str, Node]]:
    """runnerと同じく、`jobs.Jobs`が受け付けるレーンだけ次の操作を実行する。  pyfltr: allow-comment"""
    reserved = _reserved(node)
    for lane in node.state.lanes.values():
        op = lane_rules.lane_op(lane)
        if op is None or _key_of(lane.uid) in reserved:
            continue
        if any(job.op.lane_uid == lane.uid for job in node.jobs):
            yield f"{lane.lane_id}.{op.kind}[again]", dataclasses.replace(node, overlap=True)
            continue
        yield from _run(node, op, lane, f"{lane.lane_id}.{op.kind}")


def _run(node: Node, op: m.LaneOp, lane: m.Lane, name: str, *, returning: bool = False) -> Iterator[tuple[str, Node]]:
    """受け付けた時のレーンで操作を実行する。返らなければ仕事として残し、返れば今の状態へ畳み込む。  pyfltr: allow-comment

    返らなかった仕事が後で返る時（`returning`）は、結果を仕事に残し、畳み込みは別の出来事（`harvest`）にする。
    """
    jobs_ = tuple(job for job in node.jobs if job.op.lane_uid != op.lane_uid)
    submitted = node.state.model_copy(update={"lanes": {lane.lane_id: lane}})

    def run(oracle: Oracle) -> tuple[World, typing.Any]:
        world = copy.deepcopy(node.world)
        CURRENT[:] = [(world, oracle)]
        try:
            return world, lanes.execute(op, submitted)
        except Crash:
            return world, None
        except Held:
            return world, Held

    for oracle, (world, result) in choices(run, node.faults):
        label = f"{name}[{','.join(oracle.labels)}]"
        if result is Held:
            yield label, dataclasses.replace(node, world=world, faults=oracle.faults, jobs=(*jobs_, Job(op, lane)))
            continue
        if result is None:
            yield label, dataclasses.replace(node, world=world, faults=oracle.faults, jobs=jobs_)
            continue
        finished = result
        if returning:
            done = (*jobs_, Job(op, lane, finished))
            yield f"{label}->{finished.outcome}", dataclasses.replace(node, world=world, faults=oracle.faults, jobs=done)
            continue
        yield f"{label}->{finished.outcome}", dataclasses.replace(step(node, finished, world, faults=oracle.faults), jobs=jobs_)


def _job_events(node: Node) -> Iterator[tuple[str, Node]]:
    """返らなかった呼び出しが返る（受付時のレーンで同じ操作を実行し直す）か、返った仕事を畳み込む。  pyfltr: allow-comment"""
    for job in node.jobs:
        if job.result is None:
            yield from _run(node, job.op, job.lane, f"{job.op.lane_id}.{job.op.kind}.returns", returning=True)
            continue
        rest = tuple(other for other in node.jobs if other is not job)
        yield f"{job.op.lane_id}.{job.op.kind}.harvest", dataclasses.replace(step(node, job.result), jobs=rest)


def _phase(lane: m.Lane) -> m.LanePhase:
    return lane.resume_phase if lane.phase is P.ESCALATED and lane.resume_phase else lane.phase


_EXPECTED = {P.PLANNING: "plan_ready", P.IMPLEMENTING: "integration_ready", P.INTEGRATING: "integrated"}


def _reports(world: World, sid: str) -> list[tuple[str, bool]]:
    """担当が出せる報告。受けた指示に応じて1種類ずつ1回。blockedは障害として数える。  pyfltr: allow-comment"""
    item = world.sessions[sid]
    verbs = {verb for verb, _ in item["received"]}
    found = []
    if "plan_ready" not in item["reported"] and "実装開始" not in verbs:
        found.append(("plan_ready", False))
    if "integration_ready" not in item["reported"] and "実装開始" in verbs:
        found.append(("integration_ready", False))
    if "integrated" not in item["reported"] and "統合許可" in verbs:
        found += [("integrated", False), ("integrated", True)]
    if "blocked" not in item["reported"]:
        found.append(("blocked", True))
    return found


def _report(lane_id: str, phase: str, contained: bool) -> m.LaneReported:
    report = m.LaneReport(
        lane_id=lane_id,
        phase=typing.cast(typing.Any, phase),
        head=HEAD,
        summary="報告",
        review=m.ReviewEvidence(verdict="pass", record="r", head=HEAD),
        verification=m.VerificationEvidence(commands=[["t"]], passed=True, record="r"),
        integrated_head=HEAD if phase == "integrated" else None,
        blocker=m.Blocker(kind="question", detail="判断が要る") if phase == "blocked" else None,
    )
    return m.LaneReported(
        lane_id=lane_id, file=phase, report=report, facts=m.ReportFacts(head_is_tip=True, integrated_contained=contained)
    )


def _worker_events(node: Node) -> Iterator[tuple[str, Node]]:
    for sid, item in node.world.sessions.items():
        if item["status"] != "running" or item["lane"] not in node.state.lanes:
            continue
        lane = node.state.lanes[item["lane"]]
        for phase, flag in _reports(node.world, sid):
            # 今の相に合わない報告は、理由の追い指示で出し直せるので障害として数える。  # pyfltr: allow-comment
            mismatched = lane.phase in m.WORKING_PHASES and phase not in (_EXPECTED[lane.phase], "blocked")
            faulty = phase == "blocked" or (phase == "integrated" and not flag) or mismatched
            if faulty and node.faults <= 0:
                continue
            world = copy.deepcopy(node.world)
            world.sessions[sid]["reported"].append(phase)
            if phase == "integrated":
                # 担当は統合とともにWIを採用する。後の打ち切りでも採用は戻らない。  # pyfltr: allow-comment
                for name in world.wis[item["lane"]]:
                    world.queue.pop(name, None)
                    world.settled[name] = "adopted"
            if phase == "integrated" and flag:
                world.integrated.add(item["lane"])
            contained = phase == "integrated" and flag
            label = f"{sid}.report[{phase}{'+contained' if contained else ''}]"
            yield label, step(node, _report(item["lane"], phase, contained), world, faults=node.faults - faulty)
        if node.faults > 0:
            # 報告なしのturnの終了（待機記録にcompletedの行が残る）と、会話の消失（行は残らない）。  # pyfltr: allow-comment
            world = copy.deepcopy(node.world)
            world.turn_ends(sid, node.clock)
            yield f"{sid}.turn_ends", dataclasses.replace(node, world=world, faults=node.faults - 1)
            world = copy.deepcopy(node.world)
            world.sessions[sid]["status"] = "lost"
            yield f"{sid}.lost", dataclasses.replace(node, world=world, faults=node.faults - 1)


def _runner_call(node: Node, call: Callable[[], typing.Any]) -> typing.Any:
    """runnerの読むだけの照会（待機記録、会話の状態）を実物の関数で行う。  pyfltr: allow-comment"""
    CURRENT[:] = [(node.world, Oracle((), 0))]
    return call()


def _gone(node: Node) -> list[tuple[str, m.LaneSessionEnded]]:
    if not any(
        lane.session_id and node.world.sessions.get(lane.session_id, {}).get("status") not in ("running", "completed")
        for lane in node.state.lanes.values()
    ):
        return []
    return _runner_call(node, lambda: sessions.gone(node.state, node.clock))


def _runner_events(node: Node) -> Iterator[tuple[str, Node]]:
    """runnerの取り込み。待機記録を読み位置から読む周期と、会話の状態を照会する周期。  pyfltr: allow-comment"""
    if any(row["seq"] > node.cursor for row in node.world.journal):
        ends, latest = _runner_call(node, lambda: sessions.ended(node.state, node.cursor))
        after = dataclasses.replace(node, cursor=latest)
        for _, body in ends:
            after = step(after, body)
        yield "runner.reads_ends", after
    gone = _gone(node)
    if gone:
        after = node
        for _, body in gone:
            after = step(after, body)
        yield "runner.checks_gone", after


def _server_events(node: Node) -> Iterator[tuple[str, Node]]:
    """受付済みの起動が確定する。引き継ぎの候補はその担当で確定するか止まる。  pyfltr: allow-comment"""
    for rid, record in node.world.launches.items():
        if record["state"] != "pending":
            continue
        for result in ("started", "failed", "unknown"):
            world = copy.deepcopy(node.world)
            settled = world.launches[rid]
            settled["state"] = result
            candidate = settled["candidate"]
            if result == "started":
                settled["session"] = candidate or world.session(settled["lane"])
                settled["candidate"] = None
            elif result == "failed" and candidate:
                world.sessions[candidate]["status"] = "failed"
                settled["candidate"] = None
            yield f"server.settles[{rid[:12]}->{result}]", dataclasses.replace(node, world=world)
    if node.clock == NOW and any(r["state"] == "pending" for r in node.world.launches.values()):
        yield "clock.passes_launch_wait", dataclasses.replace(node, clock=NOW + lane_rules.LAUNCH_WAIT_SECONDS + 1)


def _judgments(node: Node) -> Iterator[tuple[str, Node]]:
    for pending in node.state.judgments.values():
        results: list[dict[str, typing.Any]]
        if pending.kind == "accept":
            stage = typing.cast(m.AcceptInput, pending.input).stage
            results = [{"verdict": "accept", "reasons": ["可"]}]
            if stage == "integration":
                results.append({"verdict": "abandon", "reasons": ["不要"]})
        elif pending.kind == "escalate":
            results = [
                {"action": "retry", "reason": "再試行"},
                {"action": "ask_user", "question": "どうするか", "reason": "不明"},
                {"action": "abandon_lane", "reason": "打ち切る"},
            ]
        else:
            continue
        for result in results:
            body = m.JudgmentFinished(judgment_id=pending.judgment_id, outcome="ok", result=result)
            word = result.get("verdict") or result["action"]
            yield f"judge.{pending.kind}[{pending.subject}->{word}]", step(node, body)


def _user(node: Node) -> Iterator[tuple[str, Node]]:
    if node.users <= 0:
        return
    for lane in node.state.lanes.values():
        intents = []
        if lane.phase is P.ESCALATED and lane.resume_phase is not None:
            intents.append("resume_lane")
        if lane.closing is None:
            intents.append("abandon_lane")
        if work.pausable(lane):
            intents.append("pause_lane")
        for intent in intents:
            fields = {"kind": intent, "lane_id": lane.lane_id} | (
                {"reason": "ユーザーの指示"} if intent == "abandon_lane" else {}
            )
            request = m.Request(
                request_id=f"q{node.users}",
                at=node.clock,
                kind="action",
                action=m.ACTION.validate_python(fields),
                lane=lane.ref(),
            )
            after = step(node, m.RequestReceived(request=request), users=node.users - 1)
            # ユーザーの一時停止を覚え、ユーザーの再開か打ち切りだけが解けるとする。  # pyfltr: allow-comment
            paused = after.state.lanes.get(lane.lane_id)
            held = set(node.user_paused)
            if intent == "pause_lane" and paused is not None and paused.paused:
                held.add(lane.lane_id)
            elif intent in ("resume_lane", "abandon_lane"):
                held.discard(lane.lane_id)
            yield f"user.{intent}[{lane.lane_id}]", dataclasses.replace(after, user_paused=frozenset(held))


def _successors(node: Node) -> Iterator[tuple[str, Node]]:
    yield from _ops(node)
    yield from _job_events(node)
    yield from _worker_events(node)
    yield from _runner_events(node)
    yield from _server_events(node)
    yield from _judgments(node)
    yield from _user(node)


def _violation(node: Node) -> str | None:
    world, state = node.world, node.state
    ids: dict[tuple[str, str, str | None], set[str]] = collections.defaultdict(set)
    for sid, verb, head, did in world.received:
        if verb in KEYED_VERBS:
            ids[sid, verb, head].add(did)
    if any(len(found) > 1 for found in ids.values()):
        return "one-id"
    permits = {
        world.sessions[sid]["lane"]
        for sid, verb, _, _ in world.received
        if verb == "統合許可"
        and world.sessions[sid]["status"] == "running"
        and world.sessions[sid]["lane"] not in world.integrated
    }
    if len(permits) > 1:
        return "one-permit"
    if any(len(world.running(lane_id)) > 1 for lane_id in world.wis):
        return "one-worker"
    for name, (queued, _) in world.queue.items():
        lane_ids = [lane_id for lane_id, names in world.wis.items() if name in names]
        if queued == "inbox" and any(world.running(lane_id) for lane_id in lane_ids):
            return "stopped-before-return"
    if node.overlap:
        return "one-job"
    if node.rejudged:
        return "judged-once"
    for lane_id, record in world.records.items():
        if not record["ready"] and any(item["lane"] == lane_id for item in world.sessions.values()):
            return "start-prepared"
    for lane_id in world.records:
        closed = [c for c in state.closed_lanes if c.lane_id == lane_id]
        if lane_id not in state.lanes and lane_id not in state.retained and closed:
            return "keep-record"
    if node.early_reply:
        return "pause-reply"
    if any(lane.paused and lane.phase is not P.ESCALATED for lane in state.lanes.values()):
        return "pause"
    for lane_id in node.user_paused:
        lane = state.lanes.get(lane_id)
        if lane is not None and lane.closing is None and not lane.paused:
            return "pause"
    for lane in state.lanes.values():
        # 一時停止は停止を確かめるか、確かめられないことをユーザーへ上申するまで操作を続ける。  # pyfltr: allow-comment
        asked = any(line.lane_id == lane.lane_id for line in state.escalations.values())
        settled = lane.stopped or (lane_rules.lane_op(lane) is None and not asked)
        if lane.paused and settled and world.running(lane.lane_id):
            return "pause-stopped"
    for lane in state.lanes.values():
        if not _progress(node, lane):
            return "progress"
    return None


def _progress(node: Node, lane: m.Lane) -> bool:
    """レーンに、統括が進める操作か、判断・上申・担当・サービスの次の出来事があるか。  pyfltr: allow-comment"""
    state, world = node.state, node.world
    if lane_rules.lane_op(lane) is not None or any(job.op.lane_uid == lane.uid for job in node.jobs):
        return True
    if any(j.subject == lane.lane_id for j in state.judgments.values()):
        return True
    if any(line.lane_id == lane.lane_id for line in state.escalations.values()):
        return True
    if lane.paused:
        # ユーザーが止めたレーンは、ユーザーの再開を待つ（上申と同じく人が次の操作を持つ）。  # pyfltr: allow-comment
        return True
    if any(r["lane"] == lane.lane_id and r["state"] == "pending" for r in world.launches.values()):
        return True
    if any(row["seq"] > node.cursor for row in world.journal):
        return True
    if any(ended.lane_id == lane.lane_id for _, ended in _gone(node)):
        return True
    if lane.accepted and any(other.repo == lane.repo for other in state.lanes.values() if other is not lane):
        return True
    expected = _EXPECTED.get(_phase(lane))
    return any(phase == expected for sid in world.running(lane.lane_id) for phase, _ in _reports(world, sid))


_RENAME = re.compile(r"lane-\d\d-u-g\d+-(?:order|n\d+)|\bs-\d+")


def _key(node: Node) -> str:
    state = node.state
    lanes_ = []
    for lane in state.lanes.values():
        value = lane.model_dump(
            mode="json", exclude={"phase_since", "created_at", "generation", "overdue_from", "last_report", "nudges"}
        )
        value["report"] = lane.last_report.phase if lane.last_report else None
        lanes_.append(value)
    judgments = sorted(
        (
            j.kind,
            j.subject,
            j.attempt,
            j.lane is None or (j.subject in state.lanes and state.lanes[j.subject].ref() == j.lane),
            json.dumps(j.input.model_dump(mode="json", exclude={"judgment_id", "created_at", "state", "lane", "request"})),
        )
        for j in state.judgments.values()
    )
    text = json.dumps(
        [
            lanes_,
            judgments,
            sorted(line.lane_id or "" for line in state.escalations.values()),
            sorted(json.dumps(w.lanes, sort_keys=True) for w in state.waiting_responses.values()),
            [(c.lane_id, c.outcome) for c in state.closed_lanes],
            state.mode,
            sorted((end.session_id, end.terminal) for end in state.held_ends.values()),
            node.world.key(),
            node.faults,
            node.users,
            node.clock,
            node.cursor,
            sorted(node.user_paused),
            [
                (
                    job.op.model_dump_json(),
                    job.lane.model_dump_json(exclude={"phase_since", "created_at"}),
                    job.result.model_dump_json() if job.result else None,
                )
                for job in node.jobs
            ],
            node.overlap,
            sorted(node.judged),
            node.rejudged,
        ],
        sort_keys=True,
        default=list,
        ensure_ascii=False,
    )
    names: dict[str, str] = {}
    return _RENAME.sub(lambda found: names.setdefault(found.group(0), f"#{len(names)}"), text)


@dataclasses.dataclass
class Exploration:
    states: int
    counterexample: tuple[str, tuple[str, ...]] | None
    closed: set[str]
    covered: set[str]


_LABEL_IDS = re.compile(r"\blane-\d\d|\bs-\d+|\b[0-9a-f]{8}-[0-9a-f]{3}")


def explore(start: Node, limit: int = 300_000) -> Exploration:
    queue: collections.deque[tuple[Node, tuple[str, ...]]] = collections.deque([(start, ())])
    seen = {_key(start)}
    closed: set[str] = set()
    covered: set[str] = set()
    while queue:
        node, trace = queue.popleft()
        try:
            successors = list(_successors(node))
        except Blocked:
            return Exploration(len(seen), ("blocking", trace), closed, covered)
        for label, after in successors:
            path = (*trace, label)
            if (problem := _violation(after)) is not None:
                return Exploration(len(seen), (problem, path), closed, covered)
            covered.add(_LABEL_IDS.sub("*", label))
            closed.update(f"{c.lane_id}:{c.outcome}" for c in after.state.closed_lanes)
            key = _key(after)
            if key not in seen:
                seen.add(key)
                queue.append((after, path))
                assert len(seen) < limit, "状態数が上限を超えた"
    return Exploration(len(seen), None, closed, covered)
