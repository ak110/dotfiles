from __future__ import annotations

import concurrent.futures
import contextlib
import json
import logging
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

import psutil
import pytest

from agent_toolkit._agents_server import expiry_sweep, progress_status
from agent_toolkit._common import delegated_session, module_launch, process_tree, state_paths

_NOW = 1_800_000_000.0
_HOUR = 60 * 60


@pytest.fixture(name="spawned")
def _spawned(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(expiry_sweep.steward, "spawn", lambda *arguments, **_options: calls.append(arguments))
    monkeypatch.setattr(expiry_sweep.time, "time", lambda: _NOW)
    return calls


def _record(*, started: float, finished: bool, since: float | None = None, error: str = "") -> None:
    path = state_paths.state_dir() / "sweeps" / "session-end.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    value = {"started": started, "finished": finished, "unfinished_since": since or started, "error": error}
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.mark.parametrize(
    ("hours", "finished", "due"),
    [(None, True, True), (23, True, False), (25, True, True), (0.5, False, False), (2, False, True), (-1, True, True)],
    ids=["初回", "1日以内", "1日後", "中断の直後", "中断から1時間後", "時計が戻った"],
)
def test_sweep_runs_daily_and_an_unfinished_one_is_retried(
    spawned: list[tuple[str, ...]], hours: float | None, finished: bool, due: bool
) -> None:
    if hours is not None:
        _record(started=_NOW - hours * _HOUR, finished=finished)
    assert expiry_sweep.launch("ending") is due
    assert expiry_sweep.launch("another") is False, "同時に終わった会話が2つ目の回収を始めた"
    assert spawned == ([("expiry_sweep", "ending")] if due else [])


def test_interruption_is_reported_when_retries_do_not_finish_for_a_day(spawned: list[tuple[str, ...]]) -> None:
    del spawned
    _record(started=_NOW - 2 * _HOUR, finished=False, since=_NOW - 23 * _HOUR)
    assert expiry_sweep.overdue(_NOW) is None, "やり直しを続けている間に知らせた"
    assert expiry_sweep.launch(None)
    report = progress_status.Report()
    progress_status._unfinished_sweep(report, _NOW + 2 * _HOUR)
    assert [item["kind"] for item in report.attention] == ["expiry_sweep_unfinished"]
    assert "途中で止まった" in progress_status._LABELS["expiry_sweep_unfinished"] + report.attention[0]["description"]
    assert expiry_sweep.sweep(None)
    assert expiry_sweep.overdue(_NOW + 2 * _HOUR) is None


def test_one_failure_keeps_the_other_steps_and_its_reason(
    spawned: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    del spawned
    cache = state_paths.nested_launch_cache_directory() / "old.json"
    cache.parent.mkdir(parents=True)
    cache.write_text("{}", encoding="utf-8")
    os.utime(cache, (_NOW - 30 * 24 * _HOUR, _NOW - 30 * 24 * _HOUR))

    def fail(**_options: object) -> None:
        raise ValueError("壊れた記録")

    monkeypatch.setattr(expiry_sweep.shared_sweep, "sweep_stale_shared_state", fail)
    _record(started=_NOW - 2 * _HOUR, finished=False, since=_NOW - 25 * _HOUR)
    assert expiry_sweep.launch(None)
    assert not expiry_sweep.sweep(None)
    assert not cache.exists()
    assert [record.levelno for record in caplog.records if record.exc_info] == [logging.ERROR]
    record = expiry_sweep.overdue(_NOW)
    assert record is not None and "壊れた記録" in record.error


def test_conversations_ending_at_the_same_time_start_one_sweep(
    spawned: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    both_reading = threading.Barrier(2)
    read = expiry_sweep.read

    def read_together() -> expiry_sweep.Record | None:
        record = read()
        with contextlib.suppress(threading.BrokenBarrierError):
            both_reading.wait(0.3)
        return record

    monkeypatch.setattr(expiry_sweep, "read", read_together)
    with concurrent.futures.ThreadPoolExecutor() as pool:
        results = list(pool.map(expiry_sweep.launch, ["first", "second"]))
    assert sorted(results) == [False, True]
    assert len(spawned) == 1


def test_a_late_sweep_does_not_overwrite_the_record_of_its_successor(
    spawned: list[tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    del spawned
    _record(started=_NOW - 2 * _HOUR, finished=False)

    def outlive_the_retry(**_options: object) -> None:
        assert expiry_sweep.launch(None)
        raise ValueError("遅れて失敗した")

    monkeypatch.setattr(expiry_sweep.shared_sweep, "sweep_stale_shared_state", outlive_the_retry)
    assert not expiry_sweep.sweep(None)
    record = expiry_sweep.read()
    assert record is not None and (record.started, record.error) == (_NOW, "")


@pytest.mark.windows
def test_sweep_finishes_after_the_conversation_and_its_descendants_are_stopped(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "own-config"))
    marker = tmp_path / "own-config" / "agent-toolkit-function-hooks" / "marker-old.txt"
    marker.parent.mkdir(parents=True)
    marker.write_text("ready", encoding="utf-8")
    base = state_paths.state_dir() / "agents-server"
    expired = [base / f"00000000-0000-4000-9000-{index:012d}" for index in range(3)]
    old = time.time() - 60 * 24 * _HOUR
    os.utime(marker, (old, old))
    for directory in expired:
        directory.mkdir(parents=True)
        (directory / "root.json").write_text("{}", encoding="utf-8")
        os.utime(directory / "root.json", (old, old))
    payload = json.dumps({"hook_event_name": "SessionEnd", "session_id": "00000000-0000-4000-8000-000000000001"})
    conversation = (
        "import sys, time\n"
        "from agent_toolkit._hooks import session_end_cleanup\n"
        f"session_end_cleanup.main({payload!r})\n"
        "print('ended', flush=True)\n"
        "time.sleep(60)\n"
    )
    with subprocess.Popen([sys.executable, "-c", conversation], stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == b"ended"
        process_tree.stop_tree(psutil.Process(process.pid))
    deadline = time.monotonic() + 30
    while (record := expiry_sweep.read()) is None or not record.finished:
        assert time.monotonic() < deadline, "会話を閉じた後に回収が終わらない"
        time.sleep(0.05)
    assert not any(directory.exists() for directory in expired)
    assert not marker.exists()


@pytest.mark.parametrize("bound", [True, False])
def test_sweep_outlives_the_plugin_input(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, bound: bool) -> None:
    steward = expiry_sweep.steward
    root = tmp_path / "claude-plugin-input-test" / "agent-toolkit"
    root.mkdir(parents=True)
    runtime = steward._OWN_ROOT
    if bound:
        monkeypatch.setenv(delegated_session.PLUGIN_ROOT_ENV, str(runtime))
    else:
        monkeypatch.delenv(delegated_session.PLUGIN_ROOT_ENV, raising=False)
    monkeypatch.setattr(steward, "_OWN_ROOT", root)
    expired = state_paths.nested_launch_cache_directory() / "expired.json"
    expired.parent.mkdir(parents=True, exist_ok=True)
    expired.write_text("{}", encoding="utf-8")
    os.utime(expired, (1, 1))

    def start(command: list[str], **options: Any) -> None:
        child_root = module_launch.launched_root(command, expiry_sweep.__name__)
        assert child_root is not None
        assert child_root == runtime
        shutil.rmtree(root.parent)
        assert (child_root / "agent_toolkit/_agents_server/expiry_sweep.py").is_file()
        subprocess.run(command[command.index("-c") - 2 :], cwd=options["cwd"], env=options["env"], check=True, timeout=30)

    monkeypatch.setattr(steward.windows_job, "start_independent_process", start)
    if not bound:
        with pytest.raises(FileNotFoundError, match="保持した配布物"):
            expiry_sweep.launch(None)
        unfinished = expiry_sweep.read()
        assert unfinished is not None and not unfinished.finished
        assert expired.exists()
        monkeypatch.setenv(delegated_session.PLUGIN_ROOT_ENV, str(runtime))
        monkeypatch.setattr(expiry_sweep, "RETRY_SECONDS", 0)
    assert expiry_sweep.launch(None)
    record = expiry_sweep.read()
    assert record is not None and record.finished
    assert not expired.exists()
