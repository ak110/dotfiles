from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import pathlib
import time
import types
from typing import Any

import pytest

from agent_toolkit._atk import orchestrator
from agent_toolkit._atk.wi import submit
from agent_toolkit._atk.wi.submit_runtime_test import _executor as _executor
from agent_toolkit._atk.wi.submit_runtime_test import _pending
from agent_toolkit._atk.wi.submit_test import _REQUEST, _call, _defer
from agent_toolkit._atk.wi.submit_test import _notes as _notes
from agent_toolkit._common import session_registry, state_paths
from agent_toolkit._testing.run_skill_support import _engine_env, _Env

__all__ = ["_engine_env"]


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
    observed: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def sleep(_delay: float) -> None:
        code, output, error = _call(["--watch", "request-1"], capsys)
        assert code == 0, error
        watched = _last_json(output)
        code, output, error = _call(["--show", "request-1"], capsys)
        assert code == 0, error
        observed.append((watched, _last_json(output)))

    monkeypatch.setattr(orchestrator, "time", types.SimpleNamespace(sleep=sleep, time=time.time))
    monkeypatch.setattr(submit, "_register_runtime_use", lambda: None)
    submit._execute(run_id)  # pylint: disable=protected-access

    assert len(observed) == 1
    watched, shown = observed[0]
    assert watched["start_settled"] is True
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


@pytest.mark.usefixtures("notes")
@pytest.mark.cpu_limit(1.5, reason="実executorの排他待ちを1回挟み、同じ実Git保存群で完了させる。")
def test_concurrent_wait_is_distinguished_from_usage_limit_wait(monkeypatch, executor):
    executor("concurrent-once")
    _pending("request-1")
    waits: list[dict[str, Any]] = []
    real_sleep = time.sleep

    def sleep(delay: float) -> None:
        for path in (state_paths.state_dir() / "wi-submit/runs").glob("*/run.json"):
            run = json.loads(path.read_text(encoding="utf-8"))
            if run["status"] == "waiting":
                waits.append(run["wait"])
        real_sleep(min(delay, 0.01))

    monkeypatch.setattr(submit, "time", types.SimpleNamespace(sleep=sleep, time=time.time, monotonic=time.monotonic))
    target = hashlib.sha256(_REQUEST["target_repo"].encode()).hexdigest()
    assert submit.worker(target) == 0
    assert [wait["reason"] for wait in waits] == ["concurrent"]
    run = submit.show("request-1")["run"]
    assert run["status"] == "completed"
    assert "wait" not in run


@pytest.mark.usefixtures("notes")
def test_watch_returns_unsettled_after_timeout_before_start():
    _pending("request-1")
    value = submit.submit_progress.watch("request-1", timeout=0)
    assert value["start_settled"] is False
    assert value["run"] is None
