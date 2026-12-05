"""`atk wi process-loop run --once`の選定と停止の順序を、実物の`_Runner`と記録で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import time
import typing

import pytest

from agent_toolkit._atk.loop import children, runner
from agent_toolkit._atk.loop import model as m
from agent_toolkit._testing import loop_support

_OBSERVED = typing.cast(m.Observed, object())


def _scheduler(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, **fields: typing.Any) -> runner._Runner:  # pylint: disable=protected-access
    before = m.LoopState(scheduler_id="x", last_report_at=time.time(), **fields)
    directory = tmp_path / "store"
    directory.mkdir()
    (directory / "base.json").write_text(json.dumps({"state": before.model_dump(mode="json"), "keys": {}}), encoding="utf-8")
    monkeypatch.setattr(children, "agents_server", lambda: type("Journal", (), {"journal": staticmethod(lambda _s: [])})())
    return runner._Runner(directory, once=True)  # pylint: disable=protected-access


def _keys(scheduler: runner._Runner) -> list[str]:  # pylint: disable=protected-access
    return [key.partition(":")[0] for key in scheduler.store.replay()[1]]


def test_once_selects_after_the_start_comment_is_handled_and_stops_when_nothing_is_left(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = loop_support.request()
    scheduler = _scheduler(tmp_path, monkeypatch, requests={request.request_id: request})
    now = time.time()
    scheduler._once(now, None)  # pylint: disable=protected-access
    scheduler._once(now, _OBSERVED)  # pylint: disable=protected-access
    assert "once-select" not in _keys(scheduler), "コメントの処置より先に選定しない"
    scheduler.store.state = scheduler.store.state.model_copy(update={"requests": {}})
    scheduler._once(now, None)  # pylint: disable=protected-access
    assert _keys(scheduler).count("once-select") == 1
    scheduler._once(now, None)  # pylint: disable=protected-access
    assert _keys(scheduler)[-1] == "once-stop"
    assert scheduler.store.state.mode in ("draining", "stopped")


def test_once_keeps_running_while_a_request_remains(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scheduler = _scheduler(tmp_path, monkeypatch)
    scheduler._once(time.time(), _OBSERVED)  # pylint: disable=protected-access
    request = loop_support.request()
    scheduler.store.state = scheduler.store.state.model_copy(update={"requests": {request.request_id: request}})
    scheduler._once(time.time(), None)  # pylint: disable=protected-access
    assert scheduler.store.state.mode == "running"
    assert "once-stop" not in _keys(scheduler)
