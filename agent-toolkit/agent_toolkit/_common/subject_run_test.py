from __future__ import annotations

import json
import pathlib
import sys
from collections.abc import Mapping

import pytest

from agent_toolkit._common import subject_run

pytestmark = pytest.mark.usefixtures("own_process_tree")

_REPLY = {"type": "result", "result": "終えた"}
_TURN_END = {"type": "assistant", "message": {"stop_reason": "end_turn"}}
_STOP_SEQUENCE = {"type": "assistant", "message": {"stop_reason": "stop_sequence"}}
_API_ERROR = {**_STOP_SEQUENCE, "isApiErrorMessage": True}
_NOTIFIED = {"type": "system", "subtype": "task_notification"}
_TIMEOUT = 60


def _lines(*events: dict) -> str:
    return "".join(json.dumps(event) + "\n" for event in events)


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ((_REPLY,), 0),
        ((_REPLY, {"type": "system", "subtype": "background_tasks_changed"}), 0),
        (({"type": "result", "is_error": True},), 1),
        ((_REPLY, _NOTIFIED), None),
        ((_REPLY, _NOTIFIED, {"type": "system", "subtype": "init"}), None),
        ((_REPLY, {"type": "assistant"}), None),
        ((_REPLY, _NOTIFIED, {"type": "assistant"}, _REPLY), 0),
        (({"type": "assistant"},), None),
        ((), None),
    ],
)
def test_reply_is_found_in_the_output(tmp_path: pathlib.Path, events: tuple[dict, ...], expected: int | None) -> None:
    record = tmp_path / "subject.jsonl"
    record.write_text(_lines(_REPLY, *events), encoding="utf-8")

    assert subject_run.find_reply(record, {record: len(_lines(_REPLY))}) == expected


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ((_TURN_END, {"type": "system", "subtype": "stop_hook_summary"}, {"type": "cost-state"}), 0),
        ((_STOP_SEQUENCE,), 0),
        ((_API_ERROR,), 1),
        (({**_TURN_END, "isApiErrorMessage": True},), 1),
        ((_API_ERROR, _TURN_END), 0),
        (({"type": "user"}, {"type": "attachment", "attachment": {"type": "max_turns_reached"}}), 1),
        ((_TURN_END, {"type": "queue-operation", "operation": "enqueue"}), None),
        (({"type": "assistant", "message": {"stop_reason": "tool_use"}},), None),
    ],
)
def test_reply_is_found_in_a_new_session_record(tmp_path: pathlib.Path, events: tuple[dict, ...], expected: int | None) -> None:
    earlier = tmp_path / "project" / "earlier.jsonl"
    earlier.parent.mkdir()
    earlier.write_text(_lines(_TURN_END), encoding="utf-8")
    earlier.with_name("new.jsonl").write_text(_lines(*events), encoding="utf-8")

    assert subject_run.find_reply(tmp_path, {earlier: earlier.stat().st_size}) == expected


_LINGERING = """import signal, sys, time
signal.signal(signal.SIGTERM, lambda *_: (print(sys.argv[2], flush=True), sys.exit(143)))
print(sys.argv[1], flush=True)
time.sleep(600)
"""


@pytest.mark.parametrize(("reply", "expected"), [(_REPLY, 0), (_API_ERROR, 1)])
def test_subject_left_with_background_work_is_ended_and_marked(tmp_path: pathlib.Path, reply: dict, expected: int) -> None:
    record = tmp_path / "subject.jsonl"
    late = {"type": "late"}
    command = [sys.executable, "-c", _LINGERING, json.dumps(reply), json.dumps(late)]
    with record.open("a", encoding="utf-8") as out:
        outcome = subject_run.run(command, record, linger=0.1, stdout=out, timeout=_TIMEOUT)

    assert outcome == subject_run.Outcome(expected, background_stopped=True)
    assert record.read_text(encoding="utf-8") == _lines(reply, late, {"type": subject_run.BACKGROUND_STOPPED})


_WORKING = """import pathlib, sys, time
print(sys.argv[1], end="", flush=True)
while not pathlib.Path(sys.argv[2]).exists():
    time.sleep(0.01)
raise SystemExit(5)
"""


def test_subject_resuming_after_a_notification_is_not_ended(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record, judged = tmp_path / "subject.jsonl", tmp_path / "judged"
    written = _lines(_REPLY, _NOTIFIED)
    find_reply = subject_run.find_reply

    def judge(path: pathlib.Path, start: Mapping[pathlib.Path, int]) -> int | None:
        complete = path.read_text(encoding="utf-8") == written
        code = find_reply(path, start)
        if complete and code is None:
            judged.touch()
        return code if complete else None

    monkeypatch.setattr(subject_run, "find_reply", judge)
    with record.open("a", encoding="utf-8") as out:
        command = [sys.executable, "-c", _WORKING, written, str(judged)]
        outcome = subject_run.run(command, record, linger=0.05, stdout=out, timeout=_TIMEOUT)

    assert outcome == subject_run.Outcome(5)
    assert record.read_text(encoding="utf-8") == written
