"""終わった判断の回収が、この起動のrun-skillが検証した完了記録だけを成功にすることを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import importlib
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
_RESULT = json.dumps({"action": "retry", "reason": "一時的な失敗"})


def _escalate(judgment_id: str) -> m.EscalateInput:
    return m.EscalateInput(
        judgment_id=judgment_id,
        created_at=time.time(),
        kind="escalate",
        problem=m.EscalateProblem(kind="stalled", lane_id=None, detail="停滞", attempts=1),
        state=loop_support.summary(),
    )


def _pending(source: m.EscalateInput) -> m.LoopState:
    pending = m.PendingJudgment(
        judgment_id=source.judgment_id, kind="escalate", subject="loop", attempt=1, started_at=time.time(), input=source
    )
    return m.LoopState(judgments={source.judgment_id: pending})


def _finished_launch(judgment_id: str) -> m.LoopState:
    source = _escalate(judgment_id)
    judgments.write_input(source)
    judgment_runs.launch_path(judgment_id).write_text(
        json.dumps({"pid": _NO_SUCH_PID, "create_time": 0.0, "at": time.time(), "launch": "L1"}), encoding="utf-8"
    )
    return _pending(source)


def _outcome(state: m.LoopState) -> str:
    (finished,) = judgment_runs.finished(state, time.time())
    return finished.outcome


def test_result_without_a_confirmed_record_is_not_applied() -> None:
    state = _finished_launch("escalate-loop-1-1")
    judgments.submit("escalate-loop-1-1", _RESULT, run_id=None)

    assert _outcome(state) == "failed"


def test_record_confirmed_by_another_launch_is_not_applied() -> None:
    state = _finished_launch("escalate-loop-2-1")
    judgments.submit("escalate-loop-2-1", _RESULT, run_id="run-a")
    judgments.confirm("escalate-loop-2-1", run_id="run-a", launch="L2")

    assert _outcome(state) == "failed"


def test_record_confirmed_by_this_launch_is_applied() -> None:
    state = _finished_launch("escalate-loop-3-1")
    judgments.submit("escalate-loop-3-1", _RESULT, run_id="run-a")
    judgments.confirm("escalate-loop-3-1", run_id="run-a", launch="L1")

    (finished,) = judgment_runs.finished(state, time.time())
    assert (finished.outcome, finished.result) == ("ok", {"action": "retry", "question": None, "reason": "一時的な失敗"})


def _store(tmp_path: pathlib.Path) -> loop_store.Store:
    directory = tmp_path / "store"
    directory.mkdir()
    return loop_store.Store(directory)


def _collect_a_judgment_that_exits_at_once(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    judgment_id: str,
    wait_for_exit: typing.Callable[[subprocess.Popen[bytes]], None],
    *,
    creation_readable: bool = True,
) -> None:
    """起動の関数が子の終了を観測してから戻る順序で、記録の公開と確定結果の取り込みを確かめる。  pyfltr: allow-comment

    回収を記録より先に始める実装では識別を読めず起動が失敗する。
    """
    source = _escalate(judgment_id)
    program = (
        "import os, sys\n"
        "from agent_toolkit._atk.loop import judgments\n"
        f"judgments.submit({judgment_id!r}, {_RESULT!r}, run_id='run-a')\n"
        f"judgments.confirm({judgment_id!r}, run_id='run-a', launch=os.environ[sys.argv[1]])\n"
    )
    monkeypatch.setattr(children, "argv", lambda _args: [sys.executable, "-c", program, skill_modes.PROCESS_LOOP_LAUNCH_ENV])
    start = windows_job.start_independent_process
    started: list[subprocess.Popen[bytes]] = []

    def start_and_wait_for_exit(*args: typing.Any, **kwargs: typing.Any) -> subprocess.Popen[bytes]:
        process = start(*args, **kwargs)
        started.append(process)
        wait_for_exit(process)
        return process

    monkeypatch.setattr(windows_job, "start_independent_process", start_and_wait_for_exit)
    assert "起動した" in judgment_runs.launch(source, _store(tmp_path))
    (process,) = started
    record = json.loads(judgment_runs.launch_path(judgment_id).read_text(encoding="utf-8"))
    assert record["pid"] == process.pid
    assert isinstance(record["create_time"], float) if creation_readable else record["create_time"] is None
    deadline = time.monotonic() + 10
    while judgment_runs._alive(judgment_id):  # pylint: disable=protected-access
        assert time.monotonic() < deadline
        time.sleep(0.02)

    (finished,) = judgment_runs.finished(_pending(source), time.time())
    assert (finished.outcome, finished.result) == ("ok", {"action": "retry", "question": None, "reason": "一時的な失敗"})


@pytest.mark.skipif(sys.platform == "win32", reason="POSIXのzombieで終了を観測する（Windowsは別の試験）")
def test_a_judgment_that_exits_at_once_is_collected_as_its_result(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """再レビュー#9-3: 起動直後に終わった子も識別を記録して回収し、確かめた結果を判断の結果にする。  pyfltr: allow-comment"""

    def wait_until_zombie(process: subprocess.Popen[bytes]) -> None:
        deadline = time.monotonic() + 30
        while psutil.Process(process.pid).status() != psutil.STATUS_ZOMBIE:
            assert time.monotonic() < deadline, "判断の子が終わらない"
            time.sleep(0.02)

    _collect_a_judgment_that_exits_at_once(tmp_path, monkeypatch, "escalate-loop-4-1", wait_until_zombie)


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windowsの保持中のプロセスhandleで終了を観測する")
def test_a_judgment_that_exits_at_once_is_collected_as_its_result_on_windows(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """再レビュー#10-2: Windowsでも終了済みの子の識別を記録して回収し、確かめた結果を判断の結果にする。  pyfltr: allow-comment

    Windowsにzombieは無いので、Popenが保持するhandleで終了を観測してから起動の関数へ返す（Popenの待機は使わない）。
    """

    def wait_on_handle(process: subprocess.Popen[bytes]) -> None:
        winapi: typing.Any = importlib.import_module("_winapi")
        owned: typing.Any = process
        signalled = winapi.WaitForSingleObject(int(owned._handle), 30_000)  # pylint: disable=protected-access
        assert signalled == winapi.WAIT_OBJECT_0, "判断の子が終わらない"
        assert process.returncode is None

    _collect_a_judgment_that_exits_at_once(tmp_path, monkeypatch, "escalate-loop-6-1", wait_on_handle)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIXのPIDから作成時刻を読む経路")
def test_a_judgment_whose_creation_time_cannot_be_read_is_recorded_and_collected(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """起動直後に終わってPIDから作成時刻を読めない子も、起動を失敗にせず記録し、結果を回収する。  pyfltr: allow-comment"""

    def reap(process: subprocess.Popen[bytes]) -> None:
        process.wait(timeout=30)

    _collect_a_judgment_that_exits_at_once(tmp_path, monkeypatch, "escalate-loop-7-1", reap, creation_readable=False)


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
        judgment_runs.launch(_escalate("escalate-loop-5-1"), _store(tmp_path))

    (process,) = started
    assert process.returncode is not None, "子を回収していない"
    left = [p for p in psutil.process_iter(["cmdline"]) if any(marker in part for part in p.info["cmdline"] or ())]
    assert left == []
    assert not judgment_runs.launched("escalate-loop-5-1")


def test_a_judgment_works_in_its_own_directory_and_reads_private_notes_only_as_an_input(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """判断の子が作業ディレクトリへ残すファイルで、private-notesやレーンの統合を止めない。  pyfltr: allow-comment"""
    notes = tmp_path / "private-notes"
    notes.mkdir()
    monkeypatch.setattr(judgment_runs, "private_notes_root", lambda: notes)
    launched: list[list[str]] = []

    def argv(args: list[str]) -> list[str]:
        launched.append(args)
        return [sys.executable, "-c", "pass"]

    monkeypatch.setattr(children, "argv", argv)
    source = _escalate("escalate-loop-6-1")
    judgment_runs.launch(source, _store(tmp_path))
    (args,) = launched
    work = pathlib.Path(args[args.index("--work-dir") + 1])
    assert work.is_dir() and work.is_relative_to(judgments.directory(source.judgment_id))
    assert not work.is_relative_to(notes)
    # Codexが起動できるよう、作業ディレクトリ自身がリポジトリの最上位であること。  # pyfltr: allow-comment
    toplevel = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=work, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert pathlib.Path(toplevel).resolve() == work.resolve()
    assert args[args.index("--target-repo") + 1] == str(notes)
    written = m.JUDGMENT_INPUT.validate_json(judgments.input_path(source.judgment_id).read_bytes())
    assert written.sources == [str(notes)]
