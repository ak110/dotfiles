"""レーンの状態機械と作用の実行器を、外部の結果の全ての順序で動かして不変条件を確かめる有界の網羅検査。  pyfltr: allow-comment

状態の遷移は実物の`machine.step`・`lane_rules.lane_op`、作用は実物の`lanes.execute`（`launches`を含む）で動かす。
偽るのはagents_serverとWIキューの応答だけで、起動・配送・停止の結果は非決定の選択肢として列挙する。
手順と性質は`.claude/skills/lane-machine-interleavings/SKILL.md`にある。
"""

from __future__ import annotations

import collections
import copy
import dataclasses
import datetime
import inspect
import json
import os
import pathlib
import re
import subprocess
import textwrap
import time
import types
import typing
from collections.abc import Callable, Iterator, Sequence

import pytest

from agent_toolkit._atk.loop import children, lane_rules, lanes, launches, machine, observe, sessions, work
from agent_toolkit._atk.loop import model as m

P = m.LanePhase
NOW = 1_800_000_000.0
HEAD = "a" * 40
SCHEDULER = "x"
REPO = "r"
_KEYED_VERBS = frozenset({"実装開始", "統合許可"})
_REDO_VERBS = frozenset({"報告の不足", "続行", "レビュー指摘の対応をせよ"})


class Crash(BaseException):
    """作用の途中でスケジューラーが止まった（外部の結果は残り、操作の結果は記録されない）。  pyfltr: allow-comment"""


class Blocked(BaseException):
    """作用が統括のスレッドで待とうとした。  pyfltr: allow-comment"""


@dataclasses.dataclass
class World:
    """agents_serverとWIキューの実物の状態。  pyfltr: allow-comment"""

    wis: dict[str, tuple[str, ...]]
    queue: dict[str, tuple[str, str | None]]
    launches: dict[str, dict[str, typing.Any]] = dataclasses.field(default_factory=dict)
    sessions: dict[str, dict[str, typing.Any]] = dataclasses.field(default_factory=dict)
    deliveries: dict[str, str] = dataclasses.field(default_factory=dict)
    received: list[tuple[str, str, str | None, str]] = dataclasses.field(default_factory=list)
    integrated: set[str] = dataclasses.field(default_factory=set)
    journal: list[dict[str, typing.Any]] = dataclasses.field(default_factory=list)
    counter: int = 0

    def session(self, lane_id: str, *received: tuple[str, str | None]) -> str:
        self.counter += 1
        sid = f"s-{self.counter}"
        self.sessions[sid] = {"lane": lane_id, "status": "running", "received": list(received), "reported": [], "turns": 0}
        return sid

    def turn_ends(self, sid: str, clock: float) -> None:
        """担当がturnを終える。agents_serverは待機記録に終了の行（completed）を追記する。  pyfltr: allow-comment"""
        item = self.sessions[sid]
        item["status"] = "completed"
        item["turns"] += 1
        at = datetime.datetime.fromtimestamp(clock, tz=datetime.UTC).isoformat()
        row = {"seq": len(self.journal) + 1, "keys": [f"end:{sid}:{item['turns']}:{at}"], "row": {"status": "completed"}}
        self.journal.append(row)

    def running(self, lane_id: str) -> list[str]:
        return [sid for sid, item in self.sessions.items() if item["lane"] == lane_id and item["status"] == "running"]

    def key(self) -> object:
        return [
            sorted(self.queue.items()),
            sorted(self.launches.items()),
            sorted(self.sessions.items()),
            sorted(self.deliveries.items()),
            sorted(self.received),
            sorted(self.integrated),
            self.journal,
        ]


class Oracle:
    """作用の中の非決定の選択。強制した列の後は先頭を選び、選んだ位置と幅を記録する。  pyfltr: allow-comment"""

    def __init__(self, forced: Sequence[int], faults: int) -> None:
        self.forced = list(forced)
        self.taken: list[int] = []
        self.widths: list[int] = []
        self.faults = faults
        self.labels: list[str] = []

    def pick(self, *options: str) -> str:
        """先頭は正常、それ以降は障害の選択肢。障害の予算が尽きたら正常だけにする。  pyfltr: allow-comment"""
        allowed = options if self.faults > 0 else options[:1]
        index = self.forced[len(self.taken)] if len(self.taken) < len(self.forced) else 0
        self.taken.append(index)
        self.widths.append(len(allowed))
        if index > 0:
            self.faults -= 1
        self.labels.append(allowed[index])
        return allowed[index]


def _choices(run: Callable[[Oracle], typing.Any], faults: int) -> Iterator[tuple[Oracle, typing.Any]]:
    stack: list[list[int]] = [[]]
    while stack:
        forced = stack.pop()
        oracle = Oracle(forced, faults)
        yield oracle, run(oracle)
        for position in range(len(forced), len(oracle.widths)):
            for alternative in range(1, oracle.widths[position]):
                stack.append([*oracle.taken[:position], alternative])


def _done(payload: dict[str, typing.Any], code: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, json.dumps(payload, ensure_ascii=False), stderr)


class Server:
    """`atk agents`・`atk wi`の応答。要求IDと配送IDの記録は実物と同じく冪等にする。  pyfltr: allow-comment"""

    def __init__(self, world: World, oracle: Oracle) -> None:
        self.world = world
        self.oracle = oracle

    def crash_point(self) -> None:
        if self.oracle.pick("continue", "crash") == "crash":
            raise Crash

    def __call__(self, args: Sequence[str], **_kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        args = list(args)
        verb = tuple(args[:2])
        handler = {
            ("agents", "start-status"): self._status,
            ("agents", "start-submit"): self._submit,
            ("agents", "start"): self._handoff,
            ("agents", "send-message"): self._send,
            ("agents", "kill"): self._kill,
            ("agents", "show"): self._show,
            ("wi", "return-to-inbox"): self._return,
        }.get(verb)
        return handler(args) if handler else _done({})

    def _status(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        rid = json.loads(args[3])["request_id"]
        record = self.world.launches.get(rid)
        if record is None:
            return _done({"request_id": rid, "request_status": "not_found"})
        value: dict[str, typing.Any] = {"request_id": rid, "request_status": record["state"]}
        if record["state"] == "started":
            value["session_id"] = record["session"]
        if record["candidate"] and record["state"] in ("pending", "unknown"):
            value["handoff_candidate"] = record["candidate"]
        if record["state"] == "failed":
            value["diagnostics"] = ["起動に失敗した"]
        return _done(value)

    def _submit(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        payload = json.loads(pathlib.Path(args[3]).read_text(encoding="utf-8"))
        rid = payload["request_id"]
        if "handoff_from" in payload["arguments"]:
            return self._submit_handoff(rid, payload["arguments"]["handoff_from"])
        lane_id = payload["arguments"]["lane"]
        if rid not in self.world.launches:
            choice = self.oracle.pick("started", "pending", "unknown_launched", "unknown_none", "refused")
            record: dict[str, typing.Any] = {"lane": lane_id, "state": "pending", "session": None, "candidate": None}
            if choice == "started":
                record.update(state="started", session=self.world.session(lane_id))
            elif choice.startswith("unknown"):
                record["state"] = "unknown"
                if choice == "unknown_launched":
                    self.world.session(lane_id)
            elif choice == "refused":
                record["state"] = "failed"
            self.world.launches[rid] = record
            self.crash_point()
        return self._status(["", "", "", json.dumps({"request_id": rid})])

    def _handoff(self, _args: list[str]) -> subprocess.CompletedProcess[str]:
        """同期のstart。サービスは後任の起動の完了まで応答しないので、統括のスレッドで待つことになる。  pyfltr: allow-comment"""
        raise Blocked

    def _submit_handoff(self, rid: str, predecessor: str) -> subprocess.CompletedProcess[str]:
        """引き継ぎの非同期受付。前任ごとの記録を予約してから応答し、後任の起動は応答の後に進む。  pyfltr: allow-comment"""
        if rid in self.world.launches:
            return self._status(["", "", "", json.dumps({"request_id": rid})])
        lane_id = self.world.sessions[predecessor]["lane"]
        choice = self.oracle.pick("started", "pending", "unknown_candidate", "unknown_none", "failed")
        record: dict[str, typing.Any] = {"lane": lane_id, "state": "failed", "session": None, "candidate": None}
        if choice == "started":
            record.update(state="started", session=self.world.session(lane_id))
        elif choice in ("pending", "unknown_candidate"):
            record.update(state=choice.removesuffix("_candidate"), candidate=self.world.session(lane_id))
        elif choice == "unknown_none":
            record["state"] = "unknown"
        self.world.launches[rid] = record
        self.crash_point()
        return self._status(["", "", "", json.dumps({"request_id": rid})])

    def _send(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        arguments = json.loads(args[3])
        sid, did = arguments["session_id"], arguments["delivery_id"]
        target = self.world.sessions.get(sid)
        if target is None or target["status"] == "lost":
            return _done({}, 1, f"unknown session: {sid}")
        if target["status"] not in ("running", "completed"):
            return _done({"delivery": "reply_handoff_required"})
        known = self.world.deliveries.get(f"{sid}|{did}")
        if known is not None:
            return _done({"delivery": "reply_duplicate" if known == "accepted" else "reply_ambiguous"})
        choice = self.oracle.pick("accepted", "ambiguous_accepted", "ambiguous_lost", "failed")
        if choice != "failed":
            verb = arguments.get("instruction") or arguments["prompt"].split(":")[0]
            found = re.search(r"承認HEAD: ([0-9a-f]{40})", arguments.get("supplement", ""))
            head = found.group(1) if found else None
            accepted = choice != "ambiguous_lost"
            self.world.deliveries[f"{sid}|{did}"] = "accepted" if accepted else "reserved"
            self.world.received.append((sid, verb, head, did))
            if accepted:
                # turnを終えた担当は、受けた入力で次のturnを始める。  # pyfltr: allow-comment
                target["status"] = "running"
                target["received"].append((verb, head))
                if verb in _REDO_VERBS:
                    # 追い指示を受けた担当は相の作業をやり直し、同じ種類の報告をもう一度出せる。  # pyfltr: allow-comment
                    target["reported"] = [kind for kind in target["reported"] if kind == "blocked"]
        self.crash_point()
        delivery = {"accepted": "reply_started", "failed": "reply_failed"}.get(choice, "reply_ambiguous")
        return _done({"delivery": delivery})

    def _kill(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        target = self.world.sessions.get(json.loads(args[3])["session_id"])
        if target is not None and target["status"] == "running":
            target["status"] = "interrupted"
        self.crash_point()
        return _done({})

    def _show(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        target = self.world.sessions.get(args[2])
        if target is None or target["status"] == "lost":
            return _done({}, 1, f"unknown session: {args[2]}")
        return _done({"status": target["status"]})

    def _return(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        for name in args[2:]:
            if self.world.queue.get(name, ("", None))[1] == SCHEDULER:
                self.world.queue[name] = ("inbox", None)
        self.crash_point()
        return _done({})


def _queue(world: World) -> m.QueueSnapshot:
    rows = tuple(
        m.QueueRow(
            file=name, repo=REPO, type="task", state=state, ready=state == "inbox", priority="normal", summary="s", owner=owner
        )
        for name, (state, owner) in sorted(world.queue.items())
    )
    return m.QueueSnapshot(rows=rows)


@dataclasses.dataclass(frozen=True)
class Node:
    state: m.LoopState
    world: World
    faults: int
    users: int
    clock: float
    cursor: int = 0
    user_paused: frozenset[str] = frozenset()


def _step(node: Node, body: typing.Any, world: World | None = None, **budget: typing.Any) -> Node:
    event = m.Event(seq=node.state.last_seq + 1, at=node.clock, key="k", body=body)
    after = machine.step(node.state, event).state.model_copy(update={"outbox": {}, "inflight": {}})
    return dataclasses.replace(node, state=after, world=world or node.world, **budget)


_CURRENT: list[tuple[World, Oracle]] = []


def _ops(node: Node) -> Iterator[tuple[str, Node]]:
    for lane in node.state.lanes.values():
        op = lane_rules.lane_op(lane)
        if op is None:
            continue

        def run(oracle: Oracle, op: m.LaneOp = op) -> tuple[World, typing.Any]:
            world = copy.deepcopy(node.world)
            _CURRENT[:] = [(world, oracle)]
            try:
                return world, lanes.execute(op, node.state)
            except Crash:
                return world, None

        for oracle, (world, result) in _choices(run, node.faults):
            label = f"{lane.lane_id}.{op.kind}[{','.join(oracle.labels)}]"
            if result is None:
                yield label, dataclasses.replace(node, world=world, faults=oracle.faults)
                continue
            outcome, detail = result
            body = m.LaneOpFinished(
                lane_id=op.lane_id, lane_uid=op.lane_uid, generation=op.generation, op=op.kind, outcome=outcome, detail=detail
            )
            yield f"{label}->{outcome}", _step(node, body, world, faults=oracle.faults)


def _phase(lane: m.Lane) -> m.LanePhase:
    return lane.resume_phase if lane.phase is P.ESCALATED and lane.resume_phase else lane.phase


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
        for phase, flag in _reports(node.world, sid):
            faulty = phase == "blocked" or (phase == "integrated" and not flag)
            if faulty and node.faults <= 0:
                continue
            world = copy.deepcopy(node.world)
            world.sessions[sid]["reported"].append(phase)
            if phase == "integrated" and flag:
                world.integrated.add(item["lane"])
            contained = phase == "integrated" and flag
            label = f"{sid}.report[{phase}{'+contained' if contained else ''}]"
            yield label, _step(node, _report(item["lane"], phase, contained), world, faults=node.faults - faulty)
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
    _CURRENT[:] = [(node.world, Oracle((), 0))]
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
            after = _step(after, body)
        yield "runner.reads_ends", after
    gone = _gone(node)
    if gone:
        after = node
        for _, body in gone:
            after = _step(after, body)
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
        elif pending.kind == "comment":
            intent, lane_id = typing.cast(m.CommentInput, pending.input).request.body.split(" ")
            action: dict[str, typing.Any] = {"kind": intent, "lane_id": lane_id}
            if intent == "abandon_lane":
                action["reason"] = "ユーザーの指示"
            results = [{"response": "処置した", "actions": [action]}]
        else:
            continue
        for result in results:
            body = m.JudgmentFinished(judgment_id=pending.judgment_id, outcome="ok", result=result)
            word = result.get("verdict") or result.get("action") or result["actions"][0]["kind"]
            after = _step(node, body)
            if pending.kind == "comment":
                # ユーザーの一時停止を覚え、ユーザーの再開か打ち切りだけが解けるとする。  # pyfltr: allow-comment
                target = result["actions"][0]["lane_id"]
                paused = after.state.lanes.get(target)
                held = set(node.user_paused)
                if word == "pause_lane" and paused is not None and paused.paused:
                    held.add(target)
                elif word in ("resume_lane", "abandon_lane"):
                    held.discard(target)
                after = dataclasses.replace(after, user_paused=frozenset(held))
            yield f"judge.{pending.kind}[{pending.subject}->{word}]", after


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
            request = m.Request(
                request_id=f"q{node.users}",
                at=node.clock,
                kind="comment",
                body=f"{intent} {lane.lane_id}",
                origin="user",
                channel="cli",
            )
            yield f"user.{intent}[{lane.lane_id}]", _step(node, m.RequestReceived(request=request), users=node.users - 1)


def _successors(node: Node) -> Iterator[tuple[str, Node]]:
    yield from _ops(node)
    yield from _worker_events(node)
    yield from _runner_events(node)
    yield from _server_events(node)
    yield from _judgments(node)
    yield from _user(node)


def _violation(node: Node) -> str | None:
    world, state = node.world, node.state
    ids: dict[tuple[str, str, str | None], set[str]] = collections.defaultdict(set)
    for sid, verb, head, did in world.received:
        if verb in _KEYED_VERBS:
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
    if lane_rules.lane_op(lane) is not None:
        return True
    if any(j.subject == lane.lane_id or j.kind == "comment" for j in state.judgments.values()):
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
    expected = {P.PLANNING: "plan_ready", P.IMPLEMENTING: "integration_ready", P.INTEGRATING: "integrated"}.get(_phase(lane))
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
            sorted(r.body for r in state.requests.values()),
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


RESOURCES = m.LaneResources(record_path="/nonexistent/lane.json", repo_path="/repo", worktree="/wt", branch="b")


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
    return _step(node, m.RunStarted(scheduler_id=SCHEDULER, pid=1, version="t"))


SCENARIOS: dict[str, Callable[[Budget], Node]] = {"launch": _launching, "handoff": _handoff, "permits": _permits}
# 通常の試験（CI）の予算と、環境変数で選ぶ全量の予算。全量は数分かかるので通常の試験では動かさない。  # pyfltr: allow-comment
BUDGETS: dict[str, dict[str, Budget]] = {
    "ci": {"launch": Budget(1, 1), "handoff": Budget(1, 1), "permits": Budget(0, 1)},
    "all": {"launch": Budget(2, 1), "handoff": Budget(2, 1), "permits": Budget(1, 1)},
}
# 全量の実行で到達を確かめる遷移。障害の注入が検査の中で実際に起きたことを示す。  # pyfltr: allow-comment
_COMMON = {
    "*.send_to_lane[ambiguous_accepted,continue]->unconfirmed",
    "*.send_to_lane[ambiguous_lost,continue]->unconfirmed",
    "*.send_to_lane[accepted,crash]",
    "*.stop_worker[crash]",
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
    "launch": _COMMON | _LAUNCHES | {"*.start_worker[unknown_launched,continue]->unconfirmed", "*.start_worker[]->refused"},
    "handoff": _COMMON | _LAUNCHES | {"server.settles[handoff-*->started]"},
    "permits": _COMMON,
}
MODE = "all" if os.environ.get("AGENT_TOOLKIT_LANE_MACHINE_INTERLEAVINGS") == "all" else "ci"


@pytest.fixture(name="world_server", autouse=True)
def _world_server(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    def server(args: Sequence[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        world, oracle = _CURRENT[0]
        return Server(world, oracle)(args, **kwargs)

    def blocked(_seconds: float) -> None:
        raise Blocked

    clock = types.SimpleNamespace(monotonic=time.monotonic, time=time.time, sleep=blocked)
    monkeypatch.setattr(children, "atk", server)
    monkeypatch.setattr(children, "ensure_service", lambda _session: None)
    journal = types.SimpleNamespace(journal=lambda _scheduler: _CURRENT[0][0].journal)
    monkeypatch.setattr(children, "agents_server", lambda: journal)
    monkeypatch.setattr(launches, "time", clock, raising=False)
    monkeypatch.setattr(lanes, "time", clock)
    monkeypatch.setattr(lanes, "lane_directory", lambda lane_id: tmp_path / "lanes" / lane_id)
    monkeypatch.setattr(lanes, "_fresh", lambda lane: {"cwd": str(tmp_path), "lane": lane.lane_id})
    monkeypatch.setattr(observe, "read_queue", lambda: _queue(_CURRENT[0][0]))
    absent = types.SimpleNamespace(absent=True)
    monkeypatch.setattr(lanes.lane_records, "common", lambda _repo: "/repo/.git")
    monkeypatch.setattr(lanes.lane_records, "resource_state", lambda _record: absent)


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
    if owner is machine and name in {handler.__name__ for handler in machine._HANDLERS.values()}:  # pylint: disable=protected-access
        kind = next(k for k, v in machine._HANDLERS.items() if v.__name__ == name)  # pylint: disable=protected-access
        monkeypatch.setitem(machine._HANDLERS, kind, namespace[name])  # pylint: disable=protected-access


CONTROLS: dict[str, tuple[str, int, str, typing.Any, str, list[tuple[str, str]]]] = {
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
        "stopped-before-return",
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
    "early-report-dropped": (
        "launch",
        1,
        "progress",
        machine,
        "_lane_report",
        [('if phase is m.LanePhase.LAUNCHING and report.phase in ("plan_ready", "blocked"):', "if False:")],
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


@pytest.mark.cpu_limit(3.0, reason="陰性対照は最初の反例で止まる。最大のescalated-end-droppedは約5,500状態を列挙する")
@pytest.mark.parametrize("control", sorted(CONTROLS))
def test_the_check_fails_when_a_fix_is_reverted(monkeypatch: pytest.MonkeyPatch, control: str) -> None:
    scenario, faults, violation, owner, name, edits = CONTROLS[control]
    _mutate(monkeypatch, owner, name, edits)
    result = explore(SCENARIOS[scenario](Budget(faults, 1)))
    assert result.counterexample is not None, f"{control}: 反例が無い（{result.states}状態）"
    print(f"{control}: {result.counterexample[0]}（{result.states}状態）: {' / '.join(result.counterexample[1])}")
    assert result.counterexample[0] == violation
