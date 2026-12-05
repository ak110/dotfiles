"""終わった判断の回収が、この起動のrun-skillが検証した完了記録だけを成功にすることを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import time

from agent_toolkit._atk.loop import judgment_runs, judgments
from agent_toolkit._atk.loop import model as m
from agent_toolkit._testing import loop_support

_NO_SUCH_PID = 2**22 + 7
_RESULT = json.dumps({"response": "起票する。", "actions": []})


def _finished_launch(judgment_id: str) -> m.LoopState:
    source = m.CommentInput(
        judgment_id=judgment_id,
        created_at=time.time(),
        kind="comment",
        request=loop_support.request(),
        report=None,
        state=loop_support.summary(),
        allowed_actions=["submit_wi"],
    )
    judgments.write_input(source)
    judgment_runs.launch_path(judgment_id).write_text(
        json.dumps({"pid": _NO_SUCH_PID, "create_time": 0.0, "at": time.time(), "launch": "L1"}), encoding="utf-8"
    )
    pending = m.PendingJudgment(
        judgment_id=judgment_id, kind="comment", subject="q1", attempt=1, started_at=time.time(), input=source
    )
    return m.LoopState(judgments={judgment_id: pending})


def _outcome(state: m.LoopState) -> str:
    (finished,) = judgment_runs.finished(state, time.time())
    return finished.outcome


def test_result_without_a_confirmed_record_is_not_applied() -> None:
    state = _finished_launch("comment-q1-1-1")
    judgments.submit("comment-q1-1-1", _RESULT, run_id=None)

    assert _outcome(state) == "failed"


def test_record_confirmed_by_another_launch_is_not_applied() -> None:
    state = _finished_launch("comment-q1-2-1")
    judgments.submit("comment-q1-2-1", _RESULT, run_id="run-a")
    judgments.confirm("comment-q1-2-1", run_id="run-a", launch="L2")

    assert _outcome(state) == "failed"


def test_record_confirmed_by_this_launch_is_applied() -> None:
    state = _finished_launch("comment-q1-3-1")
    judgments.submit("comment-q1-3-1", _RESULT, run_id="run-a")
    judgments.confirm("comment-q1-3-1", run_id="run-a", launch="L1")

    (finished,) = judgment_runs.finished(state, time.time())
    assert (finished.outcome, finished.result) == ("ok", {"response": "起票する。", "actions": []})
