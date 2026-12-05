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


def test_a_request_put_by_the_cli_wakes_the_wait_without_the_cycle(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scheduler = _scheduler(tmp_path, monkeypatch)
    scheduler.observed_at = time.time()
    monkeypatch.setattr(scheduler, "_active", lambda: False)
    (scheduler.store.inbox / "q1.json").write_text(loop_support.request().model_dump_json(), encoding="utf-8")
    started = time.monotonic()
    scheduler._wait()  # pylint: disable=protected-access
    assert time.monotonic() - started < runner.POLL_SECONDS
    scheduler.jobs.close(5)


@pytest.mark.parametrize(
    ("kind", "redo"),
    [
        ("abort", "atk wi process-loop abortでやり直す"),
        ("abort_cancel", "abort-cancelでやり直す"),
        ("comment", "/interveneの会話"),
    ],
)
def test_requests_left_in_the_old_inbox_stop_the_start_before_selection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str, redo: str
) -> None:
    """旧版が`inbox/cli/`へ書いた未処置の要求があれば、選定の前に止まり、対象と処置を示す。  pyfltr: allow-comment"""
    directory = tmp_path / "state"
    (directory / "inbox" / "cli").mkdir(parents=True)
    (directory / "inbox" / "cli" / "cli-1.json").write_text(
        json.dumps({"request_id": "cli-1", "at": 1.0, "kind": kind, "channel": "cli"}), encoding="utf-8"
    )
    monkeypatch.setattr(runner.loop_store, "root", lambda: directory)
    monkeypatch.setattr(runner.legacy, "running", lambda: ([], []))
    monkeypatch.setattr(runner, "_Runner", lambda *_args, **_kwargs: pytest.fail("選定を始めた"))

    assert runner.run(once=True) == 1

    output = capsys.readouterr()
    assert "cli-1.json" in output.out + output.err and redo in output.out + output.err
    assert (directory / "inbox" / "cli" / "cli-1.json").exists()
    assert not (directory / "events.jsonl").exists()


def test_a_record_the_current_version_cannot_read_stops_with_how_to_set_it_aside(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """読めない記録は消させず、旧版の仕事を止めてから状態ディレクトリを退避するよう案内する。  pyfltr: allow-comment"""
    directory = tmp_path / "state"
    directory.mkdir()
    (directory / "events.jsonl").write_text('{"seq": 1, "at": 1.0, "key": "k", "body": {"kind": "gone"}}\n', encoding="utf-8")
    monkeypatch.setattr(runner.loop_store, "root", lambda: directory)
    monkeypatch.setattr(runner.legacy, "running", lambda: ([], []))

    assert runner.run(once=True) == 1

    output = capsys.readouterr()
    text = output.out + output.err
    assert "旧形式の記録" in text and "処置して止めてから" in text and "退避" in text and "消して" not in text
    assert (directory / "events.jsonl").exists()
