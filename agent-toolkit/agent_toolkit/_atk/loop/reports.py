"""進捗報告を状態から組む。LLMを呼ばず、文章は判断が返した要約を並べるだけにする。  pyfltr: allow-comment"""

from __future__ import annotations

from typing import Literal

from agent_toolkit._atk.loop import machine, work
from agent_toolkit._atk.loop import model as m
from agent_toolkit._common import display_time

_PHASE_LABELS = {
    m.LanePhase.LAUNCHING: "起動中",
    m.LanePhase.PLANNING: "計画中",
    m.LanePhase.PLAN_REVIEW: "計画の検収中",
    m.LanePhase.IMPLEMENTING: "実装中",
    m.LanePhase.INTEGRATION_REVIEW: "統合準備の検収中",
    m.LanePhase.INTEGRATING: "統合中",
    m.LanePhase.CLOSING: "片付け中",
    m.LanePhase.ESCALATED: "ユーザーの処置待ち",
}


_PUBLICATION_LABELS = {"working": "担当が作業中", "verifying": "検収中", "escalated": "判断待ち"}


def build_report(
    state: m.LoopState, *, report_id: str, kind: Literal["periodic", "escalation", "stopped"], since: float, now: float
) -> m.Report:
    closed = [lane for lane in state.closed_lanes if lane.at >= since]
    queue = state.queue or m.QueueSnapshot()
    lanes = tuple(work.lane_line(lane) for lane in state.lanes.values())
    overdue = sum(
        1
        for lane in state.lanes.values()
        if lane.phase in m.WORKING_PHASES and now - lane.phase_since > machine.PHASE_LIMIT_SECONDS
    )
    counts = m.Counts(
        published=sum(
            1 for pub in state.closed_publications if pub.at >= since and pub.outcome == "accepted" and pub.kind != "reflect"
        ),
        integrated=sum(1 for lane in closed if lane.outcome == "adopted"),
        closed_wis=sum(len(lane.wis) for lane in closed),
        in_lanes=sum(len(lane.wis) for lane in state.lanes.values()),
        ready_in_queue=len(queue.ready()),
        processing_in_queue=len(queue.processing()),
        overdue=overdue,
    )
    return m.Report(
        report_id=report_id,
        at=now,
        kind=kind,
        since=since,
        headline=_headline(state, counts),
        counts=counts,
        lanes=lanes,
        decisions=tuple(line for line in state.recent_decisions if line.at >= since),
        escalations=tuple(state.escalations.values()),
        notices=tuple(state.notices.values()),
        qcd=state.capacity,
        pending_requests=tuple(sorted(state.waiting_responses)),
        queue_problems=queue.problems,
        publications=tuple(state.publications.values()),
        retained=tuple(kept for kept in state.retained.values() if kept.cleanup is not None),
    )


def _headline(state: m.LoopState, counts: m.Counts) -> str:
    parts = [
        f"レーン{len(state.lanes)}本",
        f"処理可能{counts.ready_in_queue}件",
        f"処理中{counts.processing_in_queue}件",
        f"統合{counts.integrated}件",
        f"公開{counts.published}件",
    ]
    if state.escalations:
        parts.append(f"判断待ち{len(state.escalations)}件")
    if counts.overdue:
        parts.append(f"滞留{counts.overdue}本")
    if state.selection_hold:
        parts.append(f"選定を保留（{state.selection_hold}）")
    tail = {"draining": "（中断の要求中）", "stopped": "（停止）"}.get(state.mode, "")
    if state.mode == "running" and state.selection_paused:
        tail = "（選定は停止中）"
    return "、".join(parts) + tail


def _clock(stamp: float) -> str:
    return display_time.format_display_time(stamp)


def render_markdown(report: m.Report) -> str:
    lines = [f"# {report.headline}", "", f"{_clock(report.since)}〜{_clock(report.at)}（{report.report_id}）"]
    if report.lanes:
        lines += ["", "| レーン | リポジトリ | 相 | 開始 | WI |", "| --- | --- | --- | --- | --- |"]
        lines += [
            f"| {lane.lane_id} | {lane.repo} | {_PHASE_LABELS.get(lane.phase, lane.phase)} | {_clock(lane.since)} "
            f"| {', '.join(lane.wis)} |"
            for lane in report.lanes
        ]
    if report.publications:
        lines += ["", "## 公開と反映", ""]
        lines += [
            f"- {pub.key}: {_PUBLICATION_LABELS[pub.phase]}（{_clock(pub.since)}から）{pub.detail}"
            for pub in report.publications
        ]
    if report.escalations:
        lines += ["", "## 判断を求める問い", ""]
        lines += [f"- {line.lane_id or '全体'}: {line.question}" for line in report.escalations]
    if report.retained:
        lines += ["", "## 統合済みで回収を保持した資源（自動で再試行する）", ""]
        lines += [f"- {kept.lane_id}: {kept.cleanup}（{kept.record_path}）" for kept in report.retained]
    if report.decisions:
        lines += ["", "## 期間内の判断", ""]
        lines += [f"- {line.kind} {line.outcome}: {line.summary}" for line in report.decisions]
    if report.notices:
        lines += ["", "## 観測", ""]
        lines += [f"- {item.text}" for item in report.notices]
    problems = [*report.queue_problems, *(f"未処置の要求: {request}" for request in report.pending_requests)]
    if problems:
        lines += ["", "## 異常", ""]
        lines += [f"- {problem}" for problem in problems]
    lines += ["", f"容量: {report.qcd.limit()}レーン（{report.qcd.reason}）"]
    return "\n".join(lines) + "\n"
