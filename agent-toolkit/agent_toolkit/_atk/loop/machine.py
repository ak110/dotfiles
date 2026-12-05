"""常駐スケジューラーの状態機械。時計と外部の観測を引数で受け取る純関数だけを置く。  pyfltr: allow-comment

`step`はイベント1件を畳み込み、次の状態と新しく生じた作用を返す。作用は状態の`outbox`へ積み、
実行の開始と終了もイベントとして畳み込むので、どの時点で落ちても記録から同じ状態へ戻る。
`due`は観測と時計から、追記すべきイベントを冪等キーと組で返す。
"""

from __future__ import annotations

import dataclasses
import datetime
import re
from collections.abc import Callable, Sequence
from typing import Any, cast

import pydantic

from agent_toolkit._atk.loop import capacity
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import publication_rules as publications

PHASE_LIMIT_SECONDS = 3 * 3600
SELECT_INTERVAL_SECONDS = 3600
ATTEMPTS = 2
COMMENT_SLOTS = 2
_RECENT = 50


@dataclasses.dataclass(frozen=True)
class Transition:
    state: m.LoopState
    effects: tuple[m.Effect, ...]


def step(state: m.LoopState, event: m.Event) -> Transition:
    work = _Work(state.model_copy(update={"last_seq": event.seq}), event)
    _HANDLERS[event.body.kind](work, event.body)
    work.settle()
    return Transition(work.state, tuple(work.effects))


def due(state: m.LoopState, now: float, observed: m.Observed | None, *, report_interval: float) -> list[tuple[str, Any]]:
    events: list[tuple[str, Any]] = []
    if observed is not None and (observed.queue != state.queue or _notices(observed).keys() != state.notices.keys()):
        events.append((f"observed:{state.last_seq}", observed))
    if state.mode != "stopped" and now - state.last_report_at >= report_interval:
        report_id = report_id_at(now)
        events.append((f"report:{report_id}", m.ClockTick(purpose="report", subject=report_id)))
    if state.mode == "running" and not state.selection_paused and now - state.last_select_at >= SELECT_INTERVAL_SECONDS:
        events.append((f"select:{int(now // SELECT_INTERVAL_SECONDS)}", m.ClockTick(purpose="select")))
    events.extend(
        (f"overdue:{lane.uid}:{lane.generation}", m.ClockTick(purpose="overdue", subject=lane.lane_id))
        for lane in state.lanes.values()
        if lane.phase in m.WORKING_PHASES and not lane.overdue_judged and now - lane.phase_since > PHASE_LIMIT_SECONDS
    )
    return events


def report_id_at(now: float) -> str:
    return "r-" + datetime.datetime.fromtimestamp(now).astimezone().strftime("%Y%m%d-%H%M")


def summary(state: m.LoopState) -> m.StateSummary:
    return m.StateSummary(
        mode=state.mode,
        selection_paused=state.selection_paused,
        lanes=[lane_line(lane) for lane in state.lanes.values()],
        capacity=state.capacity,
        ready_in_queue=len(state.queue.ready()) if state.queue else 0,
        pending_requests=len(state.requests),
    )


def lane_line(lane: m.Lane) -> m.LaneLine:
    return m.LaneLine(
        lane_id=lane.lane_id, repo=lane.repo, phase=lane.phase, since=lane.phase_since, wis=lane.wis, attempts=lane.attempts
    )


def allowed_actions(state: m.LoopState) -> list[m.ActionKind]:
    # 判断へ渡すのは、この段の実行器が最後まで実行できる操作だけにする。 pyfltr: allow-comment
    # レーンの操作と選定の再開は、レーンの作用を実行する段（S4）で加える。 pyfltr: allow-comment
    allowed: list[m.ActionKind] = ["set_priority", "submit_wi", "set_capacity_cap"]
    allowed.append("resume_selection" if state.selection_paused else "pause_selection")
    if any(lane.closing is None for lane in state.lanes.values()):
        allowed.append("abandon_lane")
    if any(_pausable(lane) for lane in state.lanes.values()):
        allowed.append("pause_lane")
    if any(_reachable(lane) for lane in state.lanes.values()):
        allowed.append("message_lane")
    if any(_resumable(lane) for lane in state.lanes.values()):
        allowed.append("resume_lane")
    if state.mode == "running":
        allowed.append("abort")
    return allowed


def _resumable(lane: m.Lane) -> bool:
    return lane.phase is m.LanePhase.ESCALATED and lane.resume_phase is not None


def _pausable(lane: m.Lane) -> bool:
    return lane.phase in m.WORKING_PHASES or lane.phase in m.REVIEW_PHASES


def _reachable(lane: m.Lane) -> bool:
    return lane.phase in m.WORKING_PHASES and lane.session_id is not None


def machine_checks(report: m.LaneReport, facts: m.ReportFacts) -> m.MachineChecks:
    return m.MachineChecks(
        head_is_tip=facts.head_is_tip,
        review_passed=report.review is not None and report.review.verdict == "pass",
        review_matches_head=report.review is not None and report.review.head == report.head,
        verification_passed=report.verification is not None and report.verification.passed,
    )


def _notices(observed: m.Observed) -> dict[str, m.Item]:
    return {item.id: item for item in observed.notices}


def _merges(queue: m.QueueSnapshot | None) -> tuple[m.QueueRow, ...]:
    return tuple(row for row in (queue.rows if queue else ()) if row.merge_branch and row.state == "inbox")


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")[:40] or "x"


def _target(lane: m.Lane) -> dict[str, Any]:
    return {"lane_id": lane.lane_id, "lane_uid": lane.uid, "generation": lane.generation}


_NUMBERS_HELD = "レーン番号の空きが無い（資源を残したレーンの所有登録を`atk lane delete`で回収すると空く）"


class _Work:
    def __init__(self, state: m.LoopState, event: m.Event) -> None:
        self.state = state
        self.event = event
        self.now = event.at
        self.effects: list[m.Effect] = []

    def update(self, **fields: object) -> None:
        self.state = self.state.model_copy(update=fields)

    def effect_id(self) -> str:
        return f"{self.event.seq}-{len(self.effects) + 1}"

    def emit(self, factory: Callable[[str], m.Effect]) -> None:
        effect = factory(self.effect_id())
        self.effects.append(effect)
        self.update(outbox={**self.state.outbox, effect.effect_id: effect})

    def put_lane(self, lane: m.Lane) -> None:
        self.update(lanes={**self.state.lanes, lane.lane_id: lane})

    def move(self, lane: m.Lane, phase: m.LanePhase, **fields: object) -> m.Lane:
        generation = lane.generation + 1
        moved = lane.model_copy(
            update={
                "phase": phase,
                "phase_since": self.now,
                "attempts": 0,
                "overdue_judged": False,
                "generation": generation,
                **fields,
            }
        )
        self.put_lane(moved)
        # 前の相へ積んで未実行の作用（後任の起動を含む）は、相が変わると宛先の工程が無くなる。  # pyfltr: allow-comment
        dropped = [
            effect
            for effect in self.state.outbox.values()
            if isinstance(effect, m.LANE_EFFECTS) and effect.lane_uid == lane.uid
        ]
        self.update(outbox={key: effect for key, effect in self.state.outbox.items() if effect not in dropped})
        if any(_is_message(effect) for effect in dropped):
            self.lane_settled(lane.lane_id, ok=False, detail="相が進んだため伝言を送らなかった", kind="message_lane")
        for pending in [j for j in self.state.judgments.values() if j.lane is not None and j.lane.uid == lane.uid]:
            self.expire(pending)
        return moved

    def expire(self, pending: m.PendingJudgment, *, running: bool = True) -> None:
        self.update(judgments={key: value for key, value in self.state.judgments.items() if key != pending.judgment_id})
        self.decide(pending, "stale", "レーンの相が進んだため、前の相への判断を捨てた")
        if running:
            self.emit(lambda effect_id: m.StopJudgment(effect_id=effect_id, judgment_id=pending.judgment_id))

    def selectable(self) -> bool:
        return self.state.mode == "running" and not self.state.selection_paused

    def create_lane(self, repo: str, wis: Sequence[str]) -> bool:
        # 返したレーンは成果を残すため所有登録が残る。その番号は所有登録が消えるまで使わない。  # pyfltr: allow-comment
        used = self.state.lanes.keys() | self.state.retained.keys()
        numbers = (f"lane-{number:02d}" for number in range(1, m.LANE_NUMBERS + 1))
        lane_id = next((name for name in numbers if name not in used), None)
        if lane_id is None:
            self.update(selection_hold=_NUMBERS_HELD)
            return False
        lane = m.Lane(
            lane_id=lane_id,
            uid=f"{lane_id}-{self.event.seq}",
            repo=repo,
            wis=tuple(wis),
            phase=m.LanePhase.LAUNCHING,
            phase_since=self.now,
            created_at=self.now,
        )
        self.put_lane(lane)
        self.emit(lambda effect_id: m.AcquireLease(effect_id=effect_id, wis=lane.wis, **_target(lane)))
        return True

    def close(self, lane: m.Lane, outcome: str) -> None:
        # 回収は担当の停止を確かめてから資源を片付ける。結果種別は再開や後の打ち切りでも変えない。  # pyfltr: allow-comment
        closing = lane.closing or cast(m.CloseOutcome, outcome)
        moved = self.move(lane, m.LanePhase.CLOSING, accepted=False, closing=closing)
        self.emit(lambda effect_id: m.StopWorker(effect_id=effect_id, **_target(moved)))
        self.update(escalations={key: line for key, line in self.state.escalations.items() if line.lane_id != lane.lane_id})

    def send(self, lane: m.Lane, verb: str, text: str, *, approved_head: str | None = None) -> None:
        self.emit(
            lambda effect_id: m.SendToLane(
                effect_id=effect_id,
                verb=cast(Any, verb),
                text=text,
                delivery_id=f"{lane.uid}-{effect_id}",
                approved_head=approved_head,
                **_target(lane),
            )
        )

    def judge(self, kind: m.JudgmentKind, subject: str, build: Callable[[str], Any], *, attempt: int = 1) -> None:
        judgment_id = f"{kind}-{_slug(subject)}-{self.event.seq}-{attempt}"
        source = build(judgment_id)
        lane = self.state.lanes.get(subject) if kind != "comment" else None
        pending = m.PendingJudgment(
            judgment_id=judgment_id,
            kind=kind,
            subject=subject,
            attempt=attempt,
            started_at=self.now,
            input=source,
            lane=lane.ref() if lane else None,
            lanes={key: value.ref() for key, value in self.state.lanes.items()} if kind == "comment" else {},
        )
        self.update(judgments={**self.state.judgments, judgment_id: pending})
        self.emit(lambda effect_id: m.StartJudgment(effect_id=effect_id, attempt=attempt, input=source))

    def rejudge(self, pending: m.PendingJudgment) -> None:
        def build(judgment_id: str) -> Any:
            return pending.input.model_copy(update={"judgment_id": judgment_id, "created_at": self.now})

        self.judge(pending.kind, pending.subject, build, attempt=pending.attempt + 1)

    def escalate(
        self,
        lane: m.Lane | None,
        problem: str,
        detail: str,
        *,
        publication: str | None = None,
        attempts: int | None = None,
    ) -> None:
        state = summary(self.state)
        if attempts is None:
            attempts = lane.attempts if lane else 0

        def build(judgment_id: str) -> m.EscalateInput:
            return m.EscalateInput(
                judgment_id=judgment_id,
                created_at=self.now,
                kind="escalate",
                problem=m.EscalateProblem(
                    kind=problem,
                    lane_id=lane.lane_id if lane else None,
                    publication=publication,
                    detail=detail[:2000] or problem,
                    attempts=attempts,
                ),
                state=state,
            )

        self.judge("escalate", publication or (lane.lane_id if lane else "loop"), build)

    def stall(self, lane: m.Lane, problem: str, detail: str) -> None:
        resume = lane.resume_phase if lane.phase is m.LanePhase.ESCALATED else lane.phase
        moved = self.move(lane, m.LanePhase.ESCALATED, resume_phase=resume, attempts=lane.attempts)
        self.lane_settled(lane.lane_id, ok=False, detail=f"レーンが止まった: {detail[:200]}")
        self.escalate(moved, problem, detail)
        self.publish("escalation", f"{report_id_at(self.now)}-{_slug(lane.lane_id)}-{self.event.seq}")

    def lane_settled(self, lane_id: str, *, ok: bool, detail: str, kind: str | None = None) -> None:
        """処置が待つレーンの操作が終わった（kindが待つ種類と一致した、またはレーンが止まった）。  pyfltr: allow-comment"""
        for waiting in list(self.state.waiting_responses.values()):
            expected = waiting.lanes.get(lane_id)
            if expected is None or (kind is not None and kind != expected):
                continue
            action = m.AppliedAction(kind=expected, ok=ok, detail=detail)
            lanes = {key: value for key, value in waiting.lanes.items() if key != lane_id}
            self.respond_when_settled(waiting.model_copy(update={"actions": (*waiting.actions, action), "lanes": lanes}))

    def respond_when_settled(self, waiting: m.WaitingResponse) -> None:
        rest = {key: value for key, value in self.state.waiting_responses.items() if key != waiting.request_id}
        if waiting.lanes or waiting.queue:
            self.update(waiting_responses={**rest, waiting.request_id: waiting})
            return
        self.update(waiting_responses=rest)
        status = "handled" if all(action.ok for action in waiting.actions) else "failed"
        self.respond(waiting.request_id, status, waiting.text, waiting.judgment_id, waiting.actions)

    def ask_user(self, lane: m.Lane | None, question: str) -> None:
        if lane is not None and lane.phase is not m.LanePhase.ESCALATED:
            lane = self.move(lane, m.LanePhase.ESCALATED, resume_phase=lane.phase)
        escalation_id = f"esc-{lane.lane_id if lane else 'loop'}-{self.event.seq}"
        line = m.EscalationLine(
            escalation_id=escalation_id, lane_id=lane.lane_id if lane else None, question=question, at=self.now
        )
        self.update(escalations={**self.state.escalations, escalation_id: line})
        self.publish("escalation", f"{report_id_at(self.now)}-{_slug(escalation_id)}")

    def publish(self, kind: str, report_id: str) -> None:
        since = self.state.last_report_at or self.state.started_at
        self.emit(
            lambda effect_id: m.PublishReport(
                effect_id=effect_id, report_id=report_id, report_kind=cast(Any, kind), since=since, at=self.now
            )
        )
        title = {"periodic": "process-loopの進捗報告", "escalation": "process-loopが判断を求めている"}.get(
            kind, "process-loopが停止した"
        )
        self.emit(lambda effect_id: m.Notify(effect_id=effect_id, report_id=report_id, title=title))
        if kind == "periodic":
            self.update(last_report_at=self.now)

    def respond(
        self,
        request_id: str,
        status: str,
        text: str,
        judgment_id: str | None = None,
        actions: Sequence[m.AppliedAction] = (),
    ) -> None:
        response = m.Response(
            request_id=request_id,
            at=self.now,
            status=cast(Any, status),
            text=text,
            judgment_id=judgment_id,
            actions=tuple(actions),
        )
        self.emit(lambda effect_id: m.WriteResponse(effect_id=effect_id, response=response))
        self.update(requests={key: value for key, value in self.state.requests.items() if key != request_id})

    def decide(self, pending: m.PendingJudgment, outcome: str, text: str) -> None:
        line = m.DecisionLine(
            judgment_id=pending.judgment_id, kind=pending.kind, outcome=outcome, summary=text[:800], at=self.now
        )
        self.update(recent_decisions=(*self.state.recent_decisions, line)[-_RECENT:])

    def maybe_select(self) -> None:
        state = self.state
        if not self.selectable():
            return
        exhausted = state.free() <= 0 < state.capacity.limit() - len(state.lanes)
        if (_NUMBERS_HELD if exhausted else None) != state.selection_hold:
            self.update(selection_hold=_NUMBERS_HELD if exhausted else None)
        if state.free() <= 0 or any(j.kind == "select" for j in state.judgments.values()):
            return
        taken = {wi for lane in state.lanes.values() for wi in lane.wis}
        queue = [row for row in (state.queue.ready() if state.queue else ()) if row.file not in taken]
        if not queue:
            return
        self.update(last_select_at=self.now)
        lanes = [lane_line(lane) for lane in state.lanes.values()]
        decisions = list(state.recent_decisions[-10:])

        def build(judgment_id: str) -> m.SelectInput:
            return m.SelectInput(
                judgment_id=judgment_id,
                created_at=self.now,
                kind="select",
                queue=queue,
                lanes=lanes,
                free=state.free(),
                qcd=state.capacity,
                recent_decisions=decisions,
            )

        self.judge("select", "all", build)

    def accept(self, lane: m.Lane, stage: str, checks: m.MachineChecks | None) -> None:
        report = lane.last_report
        if report is None:
            return
        line = lane_line(lane)

        def build(judgment_id: str) -> m.AcceptInput:
            return m.AcceptInput(
                judgment_id=judgment_id,
                created_at=self.now,
                kind="accept",
                stage=cast(Any, stage),
                lane=line,
                report=report,
                diff_stat="",
                checks=checks,
                plan_files=list(report.plan_files),
                review_records=[report.review.record] if report.review else [],
            )

        self.judge("accept", lane.lane_id, build)

    def start_comments(self) -> None:
        running = {j.subject for j in self.state.judgments.values() if j.kind == "comment"}
        waiting = sorted(
            (r for r in self.state.requests.values() if r.request_id not in running),
            key=lambda r: (not r.urgent, r.at),
        )
        state = summary(self.state)
        allowed = allowed_actions(self.state)
        free = max(0, COMMENT_SLOTS - len(running))
        urgent = [r for r in waiting if r.urgent]
        for request in [*urgent, *[r for r in waiting if not r.urgent][:free]]:

            def build(judgment_id: str, request: m.Request = request) -> m.CommentInput:
                return m.CommentInput(
                    judgment_id=judgment_id,
                    created_at=self.now,
                    kind="comment",
                    request=request,
                    report=None,
                    state=state,
                    allowed_actions=allowed,
                )

            self.judge("comment", request.request_id, build)

    def launch_merges(self) -> None:
        if not self.selectable():
            return
        held = {wi for lane in self.state.lanes.values() for wi in lane.wis} | set(self.state.launched_merges)
        for row in _merges(self.state.queue):
            if row.file not in held and self.create_lane(row.repo, (row.file,)):
                self.update(launched_merges=(*self.state.launched_merges, row.file))

    def settle(self) -> None:
        lanes = self.state.lanes.values()
        if self.state.mode == "running":
            busy = {lane.repo for lane in lanes if lane.phase is m.LanePhase.INTEGRATING}
            waiting = sorted((lane for lane in lanes if lane.accepted), key=lambda lane: lane.phase_since)
            for lane in waiting:
                if lane.repo not in busy:
                    busy.add(lane.repo)
                    wait = self.now - lane.accepted_at if lane.accepted_at is not None else None
                    moved = self.move(lane, m.LanePhase.INTEGRATING, accepted=False, integration_wait=wait)
                    self.send(moved, "統合許可", "統合を許可する", approved_head=moved.approved_head)
        self.launch_merges()
        self.start_comments()
        publications.start_due(self)
        if (
            self.state.mode == "draining"
            and not any(lane.phase in (m.LanePhase.INTEGRATING, m.LanePhase.CLOSING) for lane in lanes)
            and not publications.busy(self.state)
        ):
            self.update(mode="stopped")
            self.publish("stopped", f"{report_id_at(self.now)}-stopped")


def _run_started(work: _Work, body: m.RunStarted) -> None:
    work.update(
        scheduler_id=work.state.scheduler_id or body.scheduler_id,
        mode="running" if work.state.mode == "stopped" else work.state.mode,
        started_at=work.state.started_at or work.now,
        # 配布物の版の変化で起動し直した時は、選定の停止・再開をそのまま引き継ぐ。  # pyfltr: allow-comment
        selection_paused=work.state.selection_paused if body.restarted_from else not body.selection,
    )


def _observed(work: _Work, body: m.Observed) -> None:
    before = work.state.queue
    merges = {row.file for row in _merges(body.queue)}
    work.update(
        queue=body.queue,
        notices=_notices(body),
        launched_merges=tuple(name for name in work.state.launched_merges if name in merges),
    )
    if before is not None and {row.file for row in body.queue.ready()} - {row.file for row in before.ready()}:
        work.maybe_select()


def _clock(work: _Work, body: m.ClockTick) -> None:
    if body.purpose == "report":
        work.publish("periodic", body.subject)
    elif body.purpose == "select":
        work.update(last_select_at=work.now)
        work.maybe_select()
    elif (lane := work.state.lanes.get(body.subject)) and lane.phase in m.WORKING_PHASES and not lane.overdue_judged:
        work.put_lane(lane.model_copy(update={"overdue_judged": True}))
        work.escalate(lane, "overdue", f"{lane.phase}の相に{int((work.now - lane.phase_since) // 60)}分とどまっている")


def _request(work: _Work, body: m.RequestReceived) -> None:
    request = body.request
    if request.kind == "abort":
        if work.state.mode == "running":
            work.update(mode="draining")
        work.respond(request.request_id, "handled", "新しい選定を止め、統合中のレーンと公開の終了を待って停止する")
    elif request.kind == "abort_cancel":
        if work.state.mode == "draining":
            work.update(mode="running")
            work.respond(request.request_id, "handled", "中断を取り消し、巡回を続ける")
        else:
            work.respond(request.request_id, "rejected", "中断の要求中ではないため、取り消すものが無い")
    else:
        work.update(requests={**work.state.requests, request.request_id: request})


def _lane_report(work: _Work, body: m.LaneReported) -> None:
    lane = work.state.lanes.get(body.lane_id)
    report = body.report
    if lane is None or report.lane_id != lane.lane_id:
        return
    if report.phase == "blocked" and lane.phase in m.WORKING_PHASES:
        lane = lane.model_copy(update={"last_report": report})
        blocker = report.blocker
        if blocker is not None and blocker.kind == "conflict":
            work.update(conflicts_at=(*work.state.conflicts_at, work.now)[-_RECENT:])
        work.stall(lane, blocker.kind if blocker else "blocked", blocker.detail if blocker else report.summary)
    elif report.phase == "plan_ready" and lane.phase is m.LanePhase.PLANNING:
        work.accept(work.move(lane, m.LanePhase.PLAN_REVIEW, last_report=report), "plan", None)
    elif report.phase == "integration_ready" and lane.phase is m.LanePhase.IMPLEMENTING:
        checks = machine_checks(report, body.facts)
        if checks.passed():
            work.accept(work.move(lane, m.LanePhase.INTEGRATION_REVIEW, last_report=report), "integration", checks)
        else:
            work.put_lane(lane.model_copy(update={"last_report": report}))
            missing = [name for name, ok in checks.model_dump().items() if not ok]
            work.send(lane, "報告の不足", "統合準備の報告が機械検査に通らない: " + "、".join(missing))
    elif report.phase == "integrated" and lane.phase is m.LanePhase.INTEGRATING:
        if report.head != lane.approved_head:
            detail = f"統合したHEAD {report.head}が、統合の検収で承認したHEAD {lane.approved_head}と異なる"
            work.stall(lane.model_copy(update={"last_report": report}), "unapproved_head", detail)
        elif body.facts.integrated_contained:
            work.close(lane.model_copy(update={"last_report": report}), "adopted")
        else:
            work.send(lane, "報告の不足", "統合先がintegrated_headを含まない")


def _lane_session(work: _Work, body: m.LaneSessionEnded) -> None:
    lane = work.state.lanes.get(body.lane_id)
    if lane is None or lane.phase not in m.WORKING_PHASES or lane.session_id != body.session_id or lane.session_ended:
        # 同じ終了は待機記録とagents_serverの状態の両方から届きうる。後任の起動を待つ間は数えない。  # pyfltr: allow-comment
        return
    if body.ended_at and body.ended_at < lane.phase_since:
        # 前の相のturnの終了が遅れて届いた。今の相の作業はまだ終わっていない。  # pyfltr: allow-comment
        return
    if lane.attempts + 1 >= ATTEMPTS:
        work.stall(lane, "session_ended", f"担当の会話が報告なしに{lane.attempts + 1}回終了した")
        return
    if body.terminal:
        waiting = lane.model_copy(update={"attempts": lane.attempts + 1, "session_ended": True})
        work.put_lane(waiting)
        work.emit(lambda effect_id: m.StartWorker(effect_id=effect_id, handoff_from=body.session_id, **_target(waiting)))
    else:
        work.put_lane(lane.model_copy(update={"attempts": lane.attempts + 1}))
        work.send(lane, "続行", "報告がまだ無い。相の作業を続け、区切りで報告する")


def _publication_observed(work: _Work, body: m.PublicationObserved) -> None:
    publications.observed(work, body)


def _capacity(work: _Work, body: m.CapacityObserved) -> None:
    observed = capacity.window(work.state, work.now, cpu_pressure=body.cpu_pressure, usage_headroom=body.usage_headroom)
    before = work.state.capacity.limit()
    work.update(capacity=capacity.next_capacity(work.state.capacity, observed, work.now))
    if work.state.capacity.limit() > before:
        work.maybe_select()


def _judgment(work: _Work, body: m.JudgmentFinished) -> None:
    pending = work.state.judgments.get(body.judgment_id)
    if pending is None:
        return
    lane = work.state.lanes.get(pending.subject)
    if pending.lane is not None and (lane is None or lane.ref() != pending.lane):
        work.expire(pending, running=False)
        return
    work.update(judgments={key: value for key, value in work.state.judgments.items() if key != body.judgment_id})
    result = None
    detail = body.detail
    if body.outcome == "ok":
        try:
            result = m.RESULT_TYPES[pending.kind].model_validate(body.result, context={"input": pending.input})
        except pydantic.ValidationError as error:
            detail = str(error)[:800]
    if result is None:
        _judgment_failed(work, pending, detail or body.outcome)
        return
    _RESULT_HANDLERS[pending.kind](work, pending, result)


def _judgment_failed(work: _Work, pending: m.PendingJudgment, detail: str) -> None:
    work.decide(pending, "failed", detail)
    if pending.attempt < ATTEMPTS:
        work.rejudge(pending)
        return
    if pending.kind == "comment":
        work.respond(pending.subject, "failed", f"判断が2回失敗した: {detail[:300]}", pending.judgment_id)
        return
    lane = work.state.lanes.get(pending.subject)
    work.ask_user(lane, f"判断{pending.kind}が2回失敗した: {detail[:300]}")


def _select_result(work: _Work, pending: m.PendingJudgment, result: Any) -> None:
    work.decide(pending, "ok", result.summary)
    taken = {wi for lane in work.state.lanes.values() for wi in lane.wis}
    for allocation in result.allocations[: work.state.free()]:
        wis = [wi for wi in allocation.wis if wi not in taken]
        if wis and work.selectable():
            taken.update(wis)
            work.create_lane(allocation.repo, wis)


def _accept_result(work: _Work, pending: m.PendingJudgment, result: Any) -> None:
    work.decide(pending, result.verdict, "；".join(result.reasons))
    lane = work.state.lanes.get(pending.subject)
    if lane is None or lane.phase not in m.REVIEW_PHASES:
        return
    plan = lane.phase is m.LanePhase.PLAN_REVIEW
    if result.verdict == "accept":
        if plan:
            work.send(work.move(lane, m.LanePhase.IMPLEMENTING), "実装開始", "計画を検収した。実装を始める")
        else:
            assert isinstance(pending.input, m.AcceptInput)
            accepted = {"accepted": True, "accepted_at": work.now, "approved_head": pending.input.report.head}
            work.put_lane(lane.model_copy(update=accepted))
    elif result.verdict == "revise":
        phase = m.LanePhase.PLANNING if plan else m.LanePhase.IMPLEMENTING
        work.send(work.move(lane, phase), "レビュー指摘の対応をせよ", result.message)
    elif result.verdict == "abandon":
        work.close(lane, "returned")
    else:
        work.ask_user(lane, result.question)


def _escalate_result(work: _Work, pending: m.PendingJudgment, result: Any) -> None:
    work.decide(pending, result.action, result.reason)
    if (publication := work.state.publications.get(pending.subject)) is not None:
        publications.escalate_result(work, publication, result)
        return
    lane = work.state.lanes.get(pending.subject)
    if result.action == "ask_user":
        work.ask_user(lane, result.question)
    elif lane is None:
        return
    elif result.action == "abandon_lane":
        work.close(lane, "returned")
    elif lane.phase is m.LanePhase.ESCALATED and lane.resume_phase is not None:
        _resume(work, lane, lane.resume_phase)


def _resume(work: _Work, lane: m.Lane, phase: m.LanePhase) -> None:
    resumed = work.move(lane, phase, resume_phase=None)
    work.update(escalations={key: line for key, line in work.state.escalations.items() if line.lane_id != lane.lane_id})
    if phase in m.REVIEW_PHASES:
        work.accept(resumed, "plan" if phase is m.LanePhase.PLAN_REVIEW else "integration", None)
    elif phase is m.LanePhase.CLOSING:
        # 回収だけを再開する。担当の停止の確認から始め直し、資源の片付けは実物と照合して冪等に行う。  # pyfltr: allow-comment
        work.emit(lambda effect_id: m.StopWorker(effect_id=effect_id, **_target(resumed)))
    elif phase is m.LanePhase.LAUNCHING and resumed.session_id is None:
        work.emit(lambda effect_id: m.AcquireLease(effect_id=effect_id, wis=lane.wis, **_target(resumed)))
    else:
        work.emit(lambda effect_id: m.StartWorker(effect_id=effect_id, handoff_from=lane.session_id, **_target(resumed)))


def _comment_result(work: _Work, pending: m.PendingJudgment, result: Any) -> None:
    assert isinstance(pending.input, m.CommentInput)
    quote = pending.input.request.body
    work.decide(pending, "ok", result.response)
    applied: list[m.AppliedAction] = []
    lanes: dict[str, str] = {}
    for action in result.actions:
        if action.kind in m.QUEUE_ACTIONS:
            continue
        if action.kind in _LANE_ACTIONS:
            done = _apply_lane_action(work, pending, action)
            if done is None:
                lanes[action.lane_id] = action.kind
                continue
            applied.append(done)
        else:
            applied.append(_apply_action(work, action))
    queue = tuple(action for action in result.actions if action.kind in m.QUEUE_ACTIONS)
    rows = {row.file: row.priority for row in (work.state.queue.rows if work.state.queue else ())}
    expected = {
        action.file: cast(Any, rows[action.file])
        for action in queue
        if isinstance(action, m.SetPriority) and rows.get(action.file) in ("urgent", "normal")
    }
    if queue:
        work.emit(
            lambda effect_id: m.ApplyActions(
                effect_id=effect_id,
                request_id=pending.subject,
                judgment_id=pending.judgment_id,
                text=result.response,
                quote=quote,
                applied=tuple(applied),
                actions=queue,
                expected_priorities=expected,
            )
        )
    work.update(requests={key: value for key, value in work.state.requests.items() if key != pending.subject})
    waiting = m.WaitingResponse(
        request_id=pending.subject,
        judgment_id=pending.judgment_id,
        text=result.response,
        actions=() if queue else tuple(applied),
        lanes=lanes,
        queue=bool(queue),
    )
    work.respond_when_settled(waiting)


_LANE_ACTIONS = frozenset({"abandon_lane", "resume_lane", "pause_lane", "message_lane"})


def _apply_lane_action(work: _Work, pending: m.PendingJudgment, action: Any) -> m.AppliedAction | None:
    """レーンの操作を判断の時点のレーンと照合して作用を積む。作用の終了を待つ時はNoneを返す。  pyfltr: allow-comment"""
    lane = work.state.lanes.get(action.lane_id)
    seen = pending.lanes.get(action.lane_id)
    if lane is None or seen is None or lane.uid != seen.uid:
        detail = f"{action.lane_id}は判断の時点のレーンと別の実体か、稼働中のレーンに無い。古い判断として適用しない"
        return m.AppliedAction(kind=action.kind, ok=False, detail=detail)
    if action.kind == "abandon_lane":
        if lane.closing is not None:
            return m.AppliedAction(kind=action.kind, ok=False, detail=f"{lane.lane_id}は回収中")
        work.close(lane, "returned")
        return None
    if lane.generation != seen.generation:
        detail = f"{lane.lane_id}は判断の後に相が変わった（{lane.phase}）。古い判断として再開しない"
        return m.AppliedAction(kind=action.kind, ok=False, detail=detail)
    if action.kind == "pause_lane":
        if not _pausable(lane):
            return m.AppliedAction(kind=action.kind, ok=False, detail=f"{lane.lane_id}は止められる相でない（{lane.phase}）")
        paused = work.move(lane, m.LanePhase.ESCALATED, resume_phase=lane.phase)
        work.emit(lambda effect_id: m.StopWorker(effect_id=effect_id, **_target(paused)))
        return m.AppliedAction(
            kind=action.kind, ok=True, detail=f"{lane.lane_id}の担当を止めた。resume_laneで{lane.phase}から再開する"
        )
    if action.kind == "message_lane":
        if not _reachable(lane):
            return m.AppliedAction(kind=action.kind, ok=False, detail=f"{lane.lane_id}に作業中の担当がいない（{lane.phase}）")
        work.send(lane, "ユーザーからの伝言", action.text)
        return None
    if not _resumable(lane):
        return m.AppliedAction(kind=action.kind, ok=False, detail=f"{lane.lane_id}はエスカレーション中でない（{lane.phase}）")
    assert lane.resume_phase is not None
    _resume(work, lane, lane.resume_phase)
    if lane.resume_phase in m.REVIEW_PHASES:
        return m.AppliedAction(
            kind=action.kind, ok=True, detail=f"{lane.lane_id}を{lane.resume_phase}へ戻し、検収の判断を起こした"
        )
    return None


def _apply_action(work: _Work, action: Any) -> m.AppliedAction:
    def done(detail: str, *, ok: bool = True) -> m.AppliedAction:
        return m.AppliedAction(kind=action.kind, ok=ok, detail=detail)

    if action.kind == "pause_selection":
        work.update(selection_paused=True)
        return done("新しい選定を止めた")
    if action.kind == "resume_selection":
        if work.state.mode != "running":
            return done("中断の要求中か停止済みのため、選定を再開しない", ok=False)
        work.update(selection_paused=False)
        work.maybe_select()
        return done("新しい選定を再開した")
    if action.kind == "set_capacity_cap":
        work.update(capacity=work.state.capacity.model_copy(update={"cap": action.max, "changed_at": work.now}))
        return done("並行レーン数の上限を外した" if action.max is None else f"並行レーン数の上限を{action.max}にした")
    if action.kind == "abort":
        if work.state.mode != "running":
            return done("中断の要求中か停止済みのため、何もしない", ok=False)
        work.update(mode="draining")
        return done("新しい選定を止め、統合中のレーンと公開の終了を待って停止する")
    return done(f"{action.kind}はこの段では適用しない", ok=False)


def _actions_finished(work: _Work, effect: m.ApplyActions, body: m.EffectFinished) -> None:
    try:
        results = _APPLIED.validate_json(body.detail) if body.ok else []
    except pydantic.ValidationError:
        results = []
    if not results:
        results = [
            m.AppliedAction(kind=action.kind, ok=False, detail=body.detail[:300] or "結果不明") for action in effect.actions
        ]
    waiting = work.state.waiting_responses.get(effect.request_id) or m.WaitingResponse(
        request_id=effect.request_id, judgment_id=effect.judgment_id, text=effect.text
    )
    actions = (*effect.applied, *waiting.actions, *results)
    work.respond_when_settled(waiting.model_copy(update={"actions": actions, "queue": False}))


def _effect_started(work: _Work, body: m.EffectStarted) -> None:
    effect = work.state.outbox.get(body.effect_id)
    if effect is None:
        return
    work.update(
        outbox={key: value for key, value in work.state.outbox.items() if key != body.effect_id},
        inflight={**work.state.inflight, body.effect_id: effect},
    )


def _effect_finished(work: _Work, body: m.EffectFinished) -> None:
    effect = work.state.inflight.get(body.effect_id) or work.state.outbox.get(body.effect_id)
    if effect is None:
        return
    work.update(
        outbox={key: value for key, value in work.state.outbox.items() if key != body.effect_id},
        inflight={key: value for key, value in work.state.inflight.items() if key != body.effect_id},
    )
    if isinstance(effect, m.ApplyActions):
        _actions_finished(work, effect, body)
        return
    if isinstance(effect, m.PUBLICATION_EFFECTS):
        publications.effect_finished(work, effect, body)
        return
    if isinstance(effect, m.StartJudgment):
        if not body.ok and (pending := work.state.judgments.get(effect.input.judgment_id)):
            work.update(judgments={k: v for k, v in work.state.judgments.items() if k != pending.judgment_id})
            _judgment_failed(work, pending, body.detail or "判断を起動できない")
        return
    if not isinstance(effect, m.LANE_EFFECTS):
        return
    lane = work.state.lanes.get(effect.lane_id)
    if lane is None or lane.uid != effect.lane_uid or lane.generation != effect.generation:
        # 積んだ後にレーンが回収されたか相が変わった。結果は今の工程に属さない。  # pyfltr: allow-comment
        if _is_message(effect):
            detail = "担当へ伝えた（送信中に相が進んだ）" if body.ok else f"伝言を送れなかった: {body.detail}"
            work.lane_settled(effect.lane_id, ok=body.ok, detail=detail, kind="message_lane")
        return
    if body.ok:
        _lane_effect_ok(work, lane, effect, body.detail)
    elif lane.attempts < ATTEMPTS:
        # 再試行は同じ配送IDのまま積み直すので、先の試行が届いていても二重には届かない。  # pyfltr: allow-comment
        work.put_lane(lane.model_copy(update={"attempts": lane.attempts + 1}))
        work.emit(lambda effect_id: effect.model_copy(update={"effect_id": effect_id}))
    else:
        work.stall(lane, f"{effect.kind}_failed", body.detail or effect.kind)


def _is_message(effect: m.Effect) -> bool:
    return isinstance(effect, m.SendToLane) and effect.verb == "ユーザーからの伝言"


def _lane_effect_ok(work: _Work, lane: m.Lane, effect: Any, detail: str) -> None:
    if isinstance(effect, m.AcquireLease) and lane.phase is m.LanePhase.LAUNCHING:
        work.emit(lambda effect_id: m.CreateLane(effect_id=effect_id, repo=lane.repo, wis=lane.wis, **_target(lane)))
    elif isinstance(effect, m.CreateLane) and lane.phase is m.LanePhase.LAUNCHING:
        try:
            resources = m.LaneResources.model_validate_json(detail)
        except pydantic.ValidationError as error:
            work.stall(lane, "create_lane_failed", f"所有登録の作成結果を読めない: {str(error)[:300]}")
            return
        created = lane.model_copy(update={"resources": resources})
        work.put_lane(created)
        work.emit(lambda effect_id: m.StartWorker(effect_id=effect_id, **_target(created)))
    elif isinstance(effect, m.StartWorker):
        updated = lane.model_copy(update={"session_id": detail or lane.session_id, "session_ended": False})
        if lane.phase is m.LanePhase.LAUNCHING:
            work.move(updated, m.LanePhase.PLANNING)
        else:
            work.put_lane(updated)
            work.lane_settled(lane.lane_id, ok=True, detail=f"{lane.lane_id}の担当を起動し直した", kind="resume_lane")
            if lane.phase is m.LanePhase.INTEGRATING:
                # 起動し直した担当へ、レーンの相に属する統合許可を送り直す。  # pyfltr: allow-comment
                work.send(updated, "統合許可", "前任が受けた統合許可を引き継ぐ", approved_head=lane.approved_head)
    elif _is_message(effect):
        work.lane_settled(lane.lane_id, ok=True, detail=f"{lane.lane_id}の担当へ伝えた", kind="message_lane")
    elif isinstance(effect, m.StopWorker) and lane.phase is m.LanePhase.CLOSING and lane.closing is not None:
        outcome = lane.closing
        work.emit(lambda effect_id: m.FinishLane(effect_id=effect_id, outcome=outcome, **_target(lane)))
    elif isinstance(effect, m.FinishLane) and lane.phase is m.LanePhase.CLOSING:
        closed = m.ClosedLane(
            lane_id=lane.lane_id,
            repo=lane.repo,
            wis=lane.wis,
            outcome=effect.outcome,
            at=work.now,
            created_at=lane.created_at,
            integration_wait=lane.integration_wait,
        )
        retained = dict(work.state.retained)
        if effect.outcome != "adopted" and lane.record_path is not None:
            retained[lane.lane_id] = m.RetainedLane(
                lane_id=lane.lane_id, uid=lane.uid, record_path=lane.record_path, at=work.now
            )
        work.update(
            lanes={key: value for key, value in work.state.lanes.items() if key != lane.lane_id},
            closed_lanes=(*work.state.closed_lanes, closed)[-_RECENT:],
            retained=retained,
        )
        # 回収の終わりを待つのは打ち切りと、回収の途中で止まったレーンの再開だけである。  # pyfltr: allow-comment
        done = "資源を回収した" if effect.outcome == "adopted" else "WIを受付へ戻した（成果を残すため資源は保持）"
        work.lane_settled(lane.lane_id, ok=True, detail=f"{lane.lane_id}の担当を止め、{done}")
        work.maybe_select()


def _lane_released(work: _Work, body: m.LaneReleased) -> None:
    kept = work.state.retained.get(body.lane_id)
    if kept is None or kept.uid != body.uid:
        return
    work.update(retained={key: value for key, value in work.state.retained.items() if key != body.lane_id})
    work.maybe_select()


_APPLIED = pydantic.TypeAdapter(list[m.AppliedAction])
_HANDLERS: dict[str, Callable[[_Work, Any], None]] = {
    "run_started": _run_started,
    "observed": _observed,
    "clock": _clock,
    "request": _request,
    "lane_report": _lane_report,
    "lane_released": _lane_released,
    "lane_session": _lane_session,
    "publication_observed": _publication_observed,
    "capacity": _capacity,
    "judgment": _judgment,
    "effect_started": _effect_started,
    "effect_finished": _effect_finished,
}
_RESULT_HANDLERS: dict[str, Callable[[_Work, m.PendingJudgment, Any], None]] = {
    "select": _select_result,
    "accept": _accept_result,
    "escalate": _escalate_result,
    "comment": _comment_result,
}
