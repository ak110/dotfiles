"""状態機械の遷移が状態を読み書きする文脈（`Work`）と、状態から求める表示・許可の値。  pyfltr: allow-comment

`machine`・`lane_rules`・`publication_rules`の遷移はこの文脈を通して状態を更新し、作用を積む。
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Callable, Sequence
from typing import Any, cast

from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import publication_rules as publications

COMMENT_SLOTS = 2


RECENT = 50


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
    if not state.selection_paused:
        allowed.append("pause_selection")
    elif state.operating:
        allowed.append("resume_selection")
    if any(lane.closing is None for lane in state.lanes.values()):
        allowed.append("abandon_lane")
    if any(pausable(lane) for lane in state.lanes.values()):
        allowed.append("pause_lane")
    if any(reachable(lane) for lane in state.lanes.values()):
        allowed.append("message_lane")
    if any(resumable(lane) for lane in state.lanes.values()):
        allowed.append("resume_lane")
    if state.mode == "running":
        allowed.append("abort")
    return allowed


def resumable(lane: m.Lane) -> bool:
    return lane.phase is m.LanePhase.ESCALATED and lane.resume_phase is not None


def pausable(lane: m.Lane) -> bool:
    return lane.phase in m.WORKING_PHASES or lane.phase in m.REVIEW_PHASES


def reachable(lane: m.Lane) -> bool:
    return lane.phase in m.WORKING_PHASES and lane.session_id is not None


def merges(queue: m.QueueSnapshot | None) -> tuple[m.QueueRow, ...]:
    return tuple(row for row in (queue.rows if queue else ()) if row.merge_branch and row.state == "inbox")


def slug(value: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")[:40] or "x"


NUMBERS_HELD = "レーン番号の空きが無い（資源を残したレーンの所有登録を`atk lane delete`で回収すると空く）"


class Work:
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
        # 上申の間は指示を凍結して再開の相へ持ち越す。配送の成否が確定しない指示を別IDで作り直さない。  # pyfltr: allow-comment
        held = phase is m.LanePhase.ESCALATED
        update: dict[str, object] = {
            "phase": phase,
            "phase_since": self.now,
            "attempts": 0,
            "overdue_judged": False,
            "overdue_from": 0,
            "generation": lane.generation + 1,
            "order": lane.order if held else None,
            "nudge": lane.nudge if held else None,
        }
        if lane.phase is m.LanePhase.ESCALATED and not held:
            update["resume_phase"] = None
            self.update(escalations={k: v for k, v in self.state.escalations.items() if v.lane_id != lane.lane_id})
        moved = lane.model_copy(update={**update, **fields})
        self.put_lane(moved)
        dropped = moved.nudge != lane.nudge
        if dropped and is_message(lane.nudge) and lane.nudge is not None and lane.nudge.delivered_to != lane.session_id:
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
        return self.state.operating and self.state.mode == "running" and not self.state.selection_paused

    def create_lane(self, repo: str, wis: Sequence[str]) -> bool:
        # 返したレーンは成果を残すため所有登録が残る。その番号は所有登録が消えるまで使わない。  # pyfltr: allow-comment
        used = self.state.lanes.keys() | self.state.retained.keys()
        numbers = (f"lane-{number:02d}" for number in range(1, m.LANE_NUMBERS + 1))
        lane_id = next((name for name in numbers if name not in used), None)
        if lane_id is None:
            self.update(selection_hold=NUMBERS_HELD)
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
        return True

    def close(self, lane: m.Lane, outcome: str) -> None:
        # 回収は担当の停止を確かめてから資源を片付ける。結果種別は再開や後の打ち切りでも変えない。  # pyfltr: allow-comment
        closing = lane.closing or cast(m.CloseOutcome, outcome)
        # 統合を確かめた回収は統合の枠を空ける。打ち切りは担当の停止を確かめるまで枠を持つ。  # pyfltr: allow-comment
        integration = lane.integration and outcome != "adopted"
        # 一時停止で止めた後に起動された担当がありうるので、回収では停止を確かめ直す。  # pyfltr: allow-comment
        self.move(
            lane, m.LanePhase.CLOSING, accepted=False, closing=closing, integration=integration, stopped=False, paused=False
        )
        self.update(escalations={key: line for key, line in self.state.escalations.items() if line.lane_id != lane.lane_id})

    def order(self, lane: m.Lane, verb: str, text: str, *, approved_head: str | None = None) -> None:
        """相の担当への指示を置く。配送IDはレーンの実体と世代で決まり、後任へも同じIDで届ける。  pyfltr: allow-comment"""
        order = m.Order(
            delivery_id=f"{lane.uid}-g{lane.generation}-order",
            verb=cast(Any, verb),
            text=text,
            approved_head=approved_head,
        )
        self.put_lane(lane.model_copy(update={"order": order}))

    def nudge(self, lane: m.Lane, verb: str, text: str) -> None:
        """今の担当だけへの追い指示を置く。未配送の前の追い指示は新しいもので置き換える。  pyfltr: allow-comment"""
        number = lane.nudges + 1
        nudge = m.Order(delivery_id=f"{lane.uid}-g{lane.generation}-n{number}", verb=cast(Any, verb), text=text)
        self.put_lane(lane.model_copy(update={"nudge": nudge, "nudges": number}))

    def judge(
        self,
        kind: m.JudgmentKind,
        subject: str,
        build: Callable[[str], Any],
        *,
        attempt: int = 1,
        publication_uid: str | None = None,
    ) -> None:
        judgment_id = f"{kind}-{slug(subject)}-{self.event.seq}-{attempt}"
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
            publication_uid=publication_uid,
        )
        self.update(judgments={**self.state.judgments, judgment_id: pending})
        self.emit(lambda effect_id: m.StartJudgment(effect_id=effect_id, attempt=attempt, input=source))

    def rejudge(self, pending: m.PendingJudgment) -> None:
        def build(judgment_id: str) -> Any:
            return pending.input.model_copy(update={"judgment_id": judgment_id, "created_at": self.now})

        self.judge(pending.kind, pending.subject, build, attempt=pending.attempt + 1, publication_uid=pending.publication_uid)

    def escalate(
        self,
        lane: m.Lane | None,
        problem: str,
        detail: str,
        *,
        publication: m.Publication | None = None,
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
                    publication=publication.key if publication else None,
                    detail=detail[:2000] or problem,
                    attempts=attempts,
                ),
                state=state,
            )

        if publication is not None:
            self.judge("escalate", publication.key, build, publication_uid=publication.uid)
        else:
            self.judge("escalate", lane.lane_id if lane else "loop", build)

    def stall(self, lane: m.Lane, problem: str, detail: str) -> None:
        resume = lane.resume_phase if lane.phase is m.LanePhase.ESCALATED else lane.phase
        moved = self.move(lane, m.LanePhase.ESCALATED, resume_phase=resume, attempts=lane.attempts)
        self.lane_settled(lane.lane_id, ok=False, detail=f"レーンが止まった: {detail[:200]}")
        self.escalate(moved, problem, detail)
        self.publish("escalation", f"{report_id_at(self.now)}-{slug(lane.lane_id)}-{self.event.seq}")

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
        self.publish("escalation", f"{report_id_at(self.now)}-{slug(escalation_id)}")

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
        self.update(recent_decisions=(*self.state.recent_decisions, line)[-RECENT:])

    def maybe_select(self) -> None:
        state = self.state
        if not self.selectable():
            return
        exhausted = state.free() <= 0 < state.capacity.limit() - len(state.lanes)
        if (NUMBERS_HELD if exhausted else None) != state.selection_hold:
            self.update(selection_hold=NUMBERS_HELD if exhausted else None)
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
        for row in merges(self.state.queue):
            if row.file not in held and self.create_lane(row.repo, (row.file,)):
                self.update(launched_merges=(*self.state.launched_merges, row.file))

    def settle(self) -> None:
        lanes = self.state.lanes.values()
        if self.state.mode == "running":
            # 統合の枠は相でなく許可で数える。上申中も、許可の結果が不明な間は先の担当が統合しうる。  # pyfltr: allow-comment
            busy = {lane.repo for lane in lanes if lane.integration}
            # 上申中・一時停止中のレーンには許可を出さない（承認は再開の後の検収の相で使う）。  # pyfltr: allow-comment
            accepted = (lane for lane in lanes if lane.accepted and lane.phase is m.LanePhase.INTEGRATION_REVIEW)
            waiting = sorted(accepted, key=lambda lane: lane.phase_since)
            for lane in waiting:
                if lane.repo not in busy:
                    busy.add(lane.repo)
                    wait = self.now - lane.accepted_at if lane.accepted_at is not None else None
                    moved = self.move(lane, m.LanePhase.INTEGRATING, accepted=False, integration_wait=wait, integration=True)
                    self.order(moved, "統合許可", "統合を許可する", approved_head=moved.approved_head)
        self.launch_merges()
        self.start_comments()
        publications.start_due(self)
        if (
            self.state.mode == "draining"
            and not any(lane.integration or lane.phase is m.LanePhase.CLOSING for lane in lanes)
            and not publications.busy(self.state)
        ):
            self.update(mode="stopped")
            self.publish("stopped", f"{report_id_at(self.now)}-stopped")


def is_message(order: m.Order | None) -> bool:
    return order is not None and order.verb == "ユーザーからの伝言"
