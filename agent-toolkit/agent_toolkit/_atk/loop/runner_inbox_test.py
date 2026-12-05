"""CLIの受付箱へ置いた要求が、観測の周期を待たずに取り込まれることを実物の`_Runner`で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import time
import typing

import pytest

from agent_toolkit._atk.loop import children, runner
from agent_toolkit._atk.loop import model as m
from agent_toolkit._testing import loop_support


def _scheduler(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, **fields: typing.Any) -> runner._Runner:  # pylint: disable=protected-access
    before = m.LoopState(scheduler_id="x", last_report_at=time.time(), **fields)
    directory = tmp_path / "store"
    directory.mkdir()
    (directory / "base.json").write_text(json.dumps({"state": before.model_dump(mode="json"), "keys": {}}), encoding="utf-8")
    monkeypatch.setattr(children, "agents_server", lambda: type("Journal", (), {"journal": staticmethod(lambda _s: [])})())
    return runner._Runner(directory)  # pylint: disable=protected-access


def test_a_comment_put_by_the_cli_wakes_the_wait_without_the_cycle(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scheduler = _scheduler(tmp_path, monkeypatch)
    scheduler.observed_at = time.time()
    monkeypatch.setattr(scheduler, "_active", lambda: False)
    cli = scheduler.store.inbox / "cli"
    cli.mkdir(parents=True, exist_ok=True)
    (cli / "cli-1.json").write_text(loop_support.request().model_dump_json(), encoding="utf-8")
    started = time.monotonic()
    scheduler._wait()  # pylint: disable=protected-access
    assert time.monotonic() - started < runner.POLL_SECONDS
    scheduler.jobs.close(5)
