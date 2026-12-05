"""終わった判断の回収が、この起動のrun-skillが検証した完了記録だけを成功にすることを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import time
import typing

import psutil
import pytest

from agent_toolkit._atk.loop import children, judgment_runs, judgments
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._common import skill_modes, windows_job
from agent_toolkit._testing import loop_support

_NO_SUCH_PID = 2**22 + 7
_RESULT = json.dumps({"response": "起票する。", "actions": []})


def _comment(judgment_id: str) -> m.CommentInput:
    return m.CommentInput(
        judgment_id=judgment_id,
        created_at=time.time(),
        kind="comment",
        request=loop_support.request(),
        report=None,
        state=loop_support.summary(),
        allowed_actions=["submit_wi"],
    )


def _pending(source: m.CommentInput) -> m.LoopState:
    pending = m.PendingJudgment(
        judgment_id=source.judgment_id, kind="comment", subject="q1", attempt=1, started_at=time.time(), input=source
    )
    return m.LoopState(judgments={source.judgment_id: pending})


def _finished_launch(judgment_id: str) -> m.LoopState:
    source = _comment(judgment_id)
    judgments.write_input(source)
    judgment_runs.launch_path(judgment_id).write_text(
        json.dumps({"pid": _NO_SUCH_PID, "create_time": 0.0, "at": time.time(), "launch": "L1"}), encoding="utf-8"
    )
    return _pending(source)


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


def _store(tmp_path: pathlib.Path) -> loop_store.Store:
    directory = tmp_path / "store"
    directory.mkdir()
    return loop_store.Store(directory)


def test_a_judgment_that_exits_at_once_is_collected_as_its_result(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """再レビュー#9-3: 起動直後に終わった子も、識別を記録してから回収し、確かめた結果を判断の結果にする。  pyfltr: allow-comment

    起動の関数は子の終了（ゾンビになるまで）を待ってから戻る。回収を記録より先に始める実装では識別を読めず起動が失敗する。
    """
    source = _comment("comment-q1-4-1")
    program = (
        "import os, sys\n"
        "from agent_toolkit._atk.loop import judgments\n"
        f"judgments.submit('comment-q1-4-1', {_RESULT!r}, run_id='run-a')\n"
        "judgments.confirm('comment-q1-4-1', run_id='run-a', launch=os.environ[sys.argv[1]])\n"
    )
    monkeypatch.setattr(children, "argv", lambda _args: [sys.executable, "-c", program, skill_modes.PROCESS_LOOP_LAUNCH_ENV])
    start = windows_job.start_independent_process

    def start_and_wait_for_exit(*args: typing.Any, **kwargs: typing.Any) -> subprocess.Popen[bytes]:
        process = start(*args, **kwargs)
        deadline = time.monotonic() + 30
        while psutil.Process(process.pid).status() != psutil.STATUS_ZOMBIE:
            assert time.monotonic() < deadline, "判断の子が終わらない"
            time.sleep(0.02)
        return process

    monkeypatch.setattr(windows_job, "start_independent_process", start_and_wait_for_exit)
    assert "起動した" in judgment_runs.launch(source, _store(tmp_path))
    deadline = time.monotonic() + 10
    while judgment_runs._alive("comment-q1-4-1"):  # pylint: disable=protected-access
        assert time.monotonic() < deadline
        time.sleep(0.02)

    (finished,) = judgment_runs.finished(_pending(source), time.time())
    assert (finished.outcome, finished.result) == ("ok", {"response": "起票する。", "actions": []})


def test_a_launch_whose_record_cannot_be_written_stops_and_reaps_its_child(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """再レビュー#9-3: 起動の記録を公開できなければ、子と子孫を止めて回収してから起動の失敗にする。  pyfltr: allow-comment"""
    marker = f"judgment-orphan-{os.getpid()}-{time.monotonic_ns()}"
    program = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', '{marker}-grandchild'])\n"
        "time.sleep(60)\n"
    )
    monkeypatch.setattr(children, "argv", lambda _args: [sys.executable, "-c", program, marker])
    started: list[subprocess.Popen[bytes]] = []
    start = windows_job.start_independent_process

    def start_and_wait_for_grandchild(*args: typing.Any, **kwargs: typing.Any) -> subprocess.Popen[bytes]:
        process = start(*args, **kwargs)
        started.append(process)
        deadline = time.monotonic() + 30
        while not psutil.Process(process.pid).children():
            assert time.monotonic() < deadline, "孫が起動しない"
            time.sleep(0.02)
        return process

    def refuse(*_args: typing.Any, **_kwargs: typing.Any) -> None:
        raise OSError("記録を書けない")

    monkeypatch.setattr(windows_job, "start_independent_process", start_and_wait_for_grandchild)
    monkeypatch.setattr(judgment_runs.atomic_file, "atomic_write", refuse)
    with pytest.raises(OSError, match="記録を書けない"):
        judgment_runs.launch(_comment("comment-q1-5-1"), _store(tmp_path))

    (process,) = started
    assert process.returncode is not None, "子を回収していない"
    left = [p for p in psutil.process_iter(["cmdline"]) if any(marker in part for part in p.info["cmdline"] or ())]
    assert left == []
    assert not judgment_runs.launched("comment-q1-5-1")
