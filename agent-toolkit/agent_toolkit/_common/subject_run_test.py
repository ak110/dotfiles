from __future__ import annotations

import json
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit._common import subject_run

pytestmark = pytest.mark.usefixtures("own_process_tree")

_REPLY = {"type": "result", "result": "終えた"}
_SUBJECT = """import sys, time
for line in sys.argv[2:]:
    print(line, flush=True)
time.sleep(float(sys.argv[1]))
"""


def _run(record: pathlib.Path, seconds: float, *events: dict, timeout: float) -> int:
    command = [sys.executable, "-c", _SUBJECT, str(seconds), *(json.dumps(event) for event in events)]
    with record.open("a", encoding="utf-8") as out:
        return subject_run.run(command, record, linger=0.3, stdout=out, timeout=timeout)


def test_subject_waiting_on_background_work_after_its_reply_is_ended(tmp_path: pathlib.Path) -> None:
    record = tmp_path / "subject.jsonl"

    assert _run(record, 60, {"type": "assistant"}, _REPLY, {"type": "system"}, timeout=9) == 0

    assert _REPLY in [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("events", [({"type": "assistant"},), (_REPLY, {"type": "assistant"})])
def test_subject_still_working_is_not_ended(tmp_path: pathlib.Path, events: tuple[dict, ...]) -> None:
    record = tmp_path / "subject.jsonl"
    record.write_text(json.dumps(_REPLY) + "\n", encoding="utf-8")

    with pytest.raises(subprocess.TimeoutExpired):
        _run(record, 60, *events, timeout=1.5)


def test_exit_code_of_a_finished_subject_is_returned(tmp_path: pathlib.Path) -> None:
    record = tmp_path / "subject.jsonl"
    record.touch()

    assert subject_run.run([sys.executable, "-c", "raise SystemExit(7)"], record, timeout=9) == 7
