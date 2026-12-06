from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import pathlib
import sys
import threading
import time
import types
from typing import Any

import pytest

from agent_toolkit._atk import orchestrator
from agent_toolkit._atk.wi import submit
from agent_toolkit._atk.wi.submit_runtime_test import _pending
from agent_toolkit._atk.wi.submit_test import _REQUEST, _call, _defer
from agent_toolkit._atk.wi.submit_test import _notes as _notes
from agent_toolkit._common import diagnostic_process, session_registry, state_paths
from agent_toolkit._testing.run_skill_support import _engine_env, _Env

__all__ = ["_engine_env"]

_EXECUTOR = """\
import datetime, json, os, pathlib, sys, time
from agent_toolkit._atk.wi import add, submit, submit_progress
from agent_toolkit._common import private_notes
mode, run_id = sys.argv[1:]
path = pathlib.Path(os.environ["XDG_STATE_HOME"]) / "agent-toolkit/wi-submit/runs" / run_id / "run.json"
count_path = path.parent / "attempts"
count = int(count_path.read_text()) + 1 if count_path.exists() else 1
count_path.write_text(str(count))
if mode == "concurrent-then-limit" and count == 1:
    (path.parent / "exit.json").write_text(json.dumps({"code": 1, "concurrent": True}))
    sys.exit(1)
log = path.parent / "fake-run-skill.log"
log.write_text("log", encoding="utf-8")
submit_progress.observe_start(path, "usage_limit_wait", {
    "candidate": "claude:test/high", "limit_type": "five_hour", "resets_at": "不明",
    "wait_seconds": 60, "detail": "解除待ち", "log_path": str(log.resolve()),
})
(path.parent / "noticed").write_text("noticed")
deadline = time.monotonic() + 30
while not (path.parent / "release").exists():
    assert time.monotonic() < deadline
    time.sleep(0.01)
submit_progress.observe_start(path, "launched", {"candidate": "claude:test/high", "log_path": str(log.resolve())})
run = json.loads(path.read_text(encoding="utf-8"))
os.environ["AGENT_TOOLKIT_RUN_SKILL_ID"] = run_id
submit.finish(submit.Result(run_id=run_id, results=[submit.Disposition(
    request_id=item, status="unnecessary", files=[], reason="隔離シナリオで不要と確定した"
) for item in run["request_ids"]]))
notes = private_notes.default_private_notes()
add.add_entries(notes, messages=["---\\nrun_skill_report: true\\n---\\n\\n# 報告: 処置を完了した。"],
    target_repo=run["target_repo"], source="run-skill", now=datetime.datetime.now(datetime.UTC),
    entry_type="uwi", question_type="report", scope=submit.SKILL)
(path.parent / "exit.json").write_text(json.dumps({"code": 0, "concurrent": False}))
"""


def _last_json(output: str) -> dict[str, Any]:
    return json.loads(output.strip().splitlines()[-1])


@pytest.mark.cpu_limit(3.0, reason="実run-skillの可用性判定（偽CLI 2回）と受付の照会を同じ実行で通す。")
def test_usage_limit_wait_is_shown_to_watch_and_show(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    del engine_env
    monkeypatch.setenv("FAKE_PROBE_REJECT_COUNT", "1")
    _defer(monkeypatch)
    with pytest.raises(OSError):
        submit.accept(submit.Request.model_validate(_REQUEST))
    run_id = submit.show("request-1")["run"]["run_id"]
    path = submit._run_path(run_id)  # pylint: disable=protected-access
    run = json.loads(path.read_text(encoding="utf-8"))
    owner = session_registry.ProcessIdentity.of(os.getpid())
    assert owner is not None
    run.update(status="running", failure=None, owner=dataclasses.asdict(owner))
    path.write_text(json.dumps(run), encoding="utf-8")
    observed: list[tuple[dict[str, Any], dict[str, Any], str]] = []

    def sleep(_delay: float) -> None:
        code, output, error = _call(["--watch", "request-1"], capsys)
        assert code == 0, error
        watched = _last_json(output)
        code, output, error = _call(["--show", "request-1"], capsys)
        assert code == 0, error
        again = submit.submit_progress.watch("request-1", seen=watched["run"]["wait"]["id"], timeout=0)
        observed.append((watched, _last_json(output), again["watch_result"]))

    monkeypatch.setattr(orchestrator, "time", types.SimpleNamespace(sleep=sleep, time=time.time))
    monkeypatch.setattr(submit, "_register_runtime_use", lambda: None)
    submit._execute(run_id)  # pylint: disable=protected-access

    assert len(observed) == 1
    watched, shown, again = observed[0]
    assert watched["watch_result"] == "usage_limit"
    assert again == "timeout"
    for value in (watched, shown):
        wait = value["run"]["wait"]
        assert value["run"]["status"] == "waiting"
        assert wait["reason"] == "usage_limit"
        assert wait["limit_type"] == "five_hour"
        assert wait["candidate"].startswith("claude:sonnet/high")
        assert wait["resume_at"] and wait["since"] and wait["wait_seconds"] > 0
        log = pathlib.Path(wait["log_path"])
        assert log.is_absolute() and log.is_file()
        assert value["run"]["run_skill_logs"] == [str(log)]
    finished = submit.show("request-1")["run"]
    assert "wait" not in finished
    assert finished["launched_candidate"].startswith("claude:sonnet/high")
    assert finished["status"] == "running"


@pytest.fixture(name="gated_executor")
def _gated_executor(tmp_path, monkeypatch):
    driver = tmp_path / "executor.py"
    driver.write_text(_EXECUTOR, encoding="utf-8")
    original = submit.process_tree.process_scope
    monkeypatch.setattr(submit.plugin_environment, "prepared_python", lambda *_args, **_kwargs: pathlib.Path(sys.executable))

    def install(mode):
        @contextlib.contextmanager
        def launch(argv, **kwargs):
            if len(argv) > 3 and argv[1] == "-c" and "relay_diagnostics" in argv[2]:
                argv = argv[3:]
            if argv[1:3] != ["-m", "agent_toolkit._atk.wi.submit"] or argv[-2] != "execute":
                with original(argv, **kwargs) as process:
                    yield process
                return
            folder = state_paths.state_dir() / "wi-submit/runs" / argv[-1]
            with original(diagnostic_process.command([sys.executable, str(driver), mode, argv[-1]]), **kwargs) as process:
                # pyfltr: allow-comment 子の待機の通知を、監督が実行者を保存するより先に固定する。
                deadline = time.monotonic() + 15
                while not (folder / "noticed").exists() and process.poll() is None:
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
                yield process

        monkeypatch.setattr(submit.process_tree, "process_scope", launch)

    return install


@pytest.mark.usefixtures("notes")
@pytest.mark.parametrize("mode", ["limit", "concurrent-then-limit"])
@pytest.mark.cpu_limit(2.0, reason="実executorで子の通知を先行させ、排他待ちを経る場合も同じ実Git保存群で完了させる。")
@pytest.mark.timeout(60)
def test_child_wait_notice_before_supervisor_survives_and_reaches_watch(monkeypatch, gated_executor, mode):
    gated_executor(mode)
    _pending("request-1")
    waits: list[str] = []
    real_sleep = time.sleep

    def sleep(delay: float) -> None:
        for path in (state_paths.state_dir() / "wi-submit/runs").glob("*/run.json"):
            run = json.loads(path.read_text(encoding="utf-8"))
            if run["status"] == "waiting":
                waits.append(run["wait"]["reason"])
        real_sleep(min(delay, 0.01))

    monkeypatch.setattr(submit, "time", types.SimpleNamespace(sleep=sleep, time=time.time, monotonic=time.monotonic))
    target = hashlib.sha256(_REQUEST["target_repo"].encode()).hexdigest()
    worker = threading.Thread(target=submit.worker, args=(target,))
    worker.start()
    try:
        deadline = time.monotonic() + 20
        while submit.show("request-1")["run"] is None:
            assert time.monotonic() < deadline
            real_sleep(0.01)
        watched = submit.submit_progress.watch("request-1", timeout=20)
        assert watched["watch_result"] == "usage_limit"
        while submit.show("request-1")["run"].get("executor") is None:
            assert time.monotonic() < deadline
            real_sleep(0.01)
        shown = submit.show("request-1")["run"]
        assert shown["status"] == "waiting"
        assert shown["wait"]["reason"] == "usage_limit"
        assert shown["wait"]["resume_at"]
    finally:
        (submit._run_path(submit.show("request-1")["run"]["run_id"]).parent / "release").touch()  # pylint: disable=protected-access
        worker.join(timeout=30)
    assert waits == (["concurrent"] if mode == "concurrent-then-limit" else [])
    run = submit.show("request-1")["run"]
    assert run["status"] == "completed", run
    assert "wait" not in run


@pytest.mark.usefixtures("notes")
def test_watch_returns_timeout_before_start():
    _pending("request-1")
    value = submit.submit_progress.watch("request-1", timeout=0)
    assert value["watch_result"] == "timeout"
    assert value["run"] is None


@pytest.mark.parametrize("owner_lost", [True, False], ids=["lost", "live"])
@pytest.mark.cpu_limit(1.5, reason="消えた監督の待機を再観測して実Git保存群へ失敗を確定する。")
def test_watch_reobserves_lost_supervisor_instead_of_reporting_wait(notes, monkeypatch, owner_lost):
    del notes
    _defer(monkeypatch)
    with pytest.raises(OSError):
        submit.accept(submit.Request.model_validate(_REQUEST))
    path = submit._run_path(submit.show("request-1")["run"]["run_id"])  # pylint: disable=protected-access
    run = submit._read(path)  # pylint: disable=protected-access
    live = session_registry.ProcessIdentity.of(os.getpid())
    assert live is not None
    owner = {"pid": 99999999, "create_time": 1.0} if owner_lost else dataclasses.asdict(live)
    run.update(status="running", owner=owner, launched_at=1)
    submit._write(path, run)  # pylint: disable=protected-access
    submit.submit_progress.observe_start(
        path,
        "usage_limit_wait",
        {
            "candidate": "claude:test/high",
            "limit_type": "five_hour",
            "log_path": str(path.parent / "skill.log"),
            "wait_seconds": 60,
        },
    )
    recoveries: list[str] = []

    def recover(target, **_kwargs):
        recoveries.append(target)
        submit.worker(target)

    monkeypatch.setattr(submit, "_launch_worker", recover)
    first = submit.submit_progress.watch("request-1", timeout=0)
    if owner_lost:
        assert first["watch_result"] == "finished"
        assert first["run"]["status"] == "failed"
        assert "監督消失" in first["run"]["failure"]
        assert recoveries
    else:
        assert first["watch_result"] == "usage_limit"
        assert first["run"]["wait"]["resume_at"]
        assert not recoveries
        again = submit.submit_progress.watch("request-1", seen=first["run"]["wait"]["id"], timeout=0)
        assert again["watch_result"] == "timeout"
        assert again["run"]["status"] == "waiting"
