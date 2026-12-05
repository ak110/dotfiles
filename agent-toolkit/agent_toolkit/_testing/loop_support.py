"""process-loopの判断の入力を、試験が型どおりに組むための補助。  pyfltr: allow-comment"""

from __future__ import annotations

import time

from agent_toolkit._atk.loop import model

HEAD = "a" * 40


def summary() -> model.StateSummary:
    return model.StateSummary(
        mode="running", selection_paused=True, lanes=[], capacity=model.Capacity(), ready_in_queue=0, pending_requests=0
    )


def accept_input(judgment_id: str, *, stage: str = "plan") -> model.AcceptInput:
    return model.AcceptInput(
        judgment_id=judgment_id,
        kind="accept",
        created_at=time.time(),
        stage="plan" if stage == "plan" else "integration",
        lane=model.LaneLine(lane_id="lane-01", repo="r", phase=model.LanePhase.PLAN_REVIEW, since=time.time(), wis=("w.md",)),
        report=model.LaneReport(lane_id="lane-01", phase="plan_ready", head=HEAD, summary="計画を書いた"),
        diff_stat="1 file changed",
        checks=None,
    )


def request() -> model.InboxRequest:
    return model.InboxRequest(
        request_id="q1", at=time.time(), kind="action", action=model.PauseSelection(kind="pause_selection")
    )


def waiting() -> model.WaitingResponse:
    return model.WaitingResponse(request_id="q1", queue=True)
