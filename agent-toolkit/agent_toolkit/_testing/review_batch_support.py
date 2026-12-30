import datetime
import json
import os
import pathlib
import sys
import time
import types

import pytest

from agent_toolkit._atk import (
    run_skill,
    weekly_account,
    weekly_schedule,
)
from agent_toolkit._common import (
    diagnostic_process,
    module_launch,
    session_activity,
    session_review,
    state_paths,
    windows_job,
)
from agent_toolkit._common.process_identity import ProcessIdentity


@pytest.fixture(autouse=True)
def observed_week(monkeypatch):
    monkeypatch.setattr(
        weekly_schedule, "latest_scheduled_slot", lambda now: weekly_schedule.slot_start(weekly_schedule.latest_slot(now))
    )
    monkeypatch.setattr(weekly_account, "confirm_current_account", lambda: True)
    swept = state_paths.state_dir() / "sweeps" / "session-end.json"
    swept.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    swept.write_text(json.dumps({"started": now, "finished": True, "unfinished_since": now, "error": ""}), encoding="utf-8")


@pytest.fixture
def hosted_review(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = ProcessIdentity.of(os.getpid())
    assert identity is not None

    def host_process() -> session_activity.HostProcess:
        host = "codex" if os.environ.get("CODEX_THREAD_ID") else "claude"
        return session_activity.HostProcess(host, identity)

    monkeypatch.setattr(session_activity, "host_process", host_process)


def capture_batch_launches(monkeypatch, *, mode="batch"):
    requests = []
    script = pathlib.Path(run_skill.__file__).resolve().parents[1] / "atk.py"
    arguments = ("run-skill", "--args", mode, "agent-toolkit:review-session")
    expected = [sys.executable, str(script), *arguments]

    wrapped = diagnostic_process.command(module_launch.command(script.parents[1], script, *arguments))

    def spawn(argv, **kwargs):
        assert list(argv) == wrapped
        requests.append((expected, kwargs["env"]))
        return types.SimpleNamespace(pid=None)

    monkeypatch.setattr(windows_job, "start_independent_process", spawn)
    if mode == "batch":
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_WEEKLY_META_AUTO_START", "false")
    return requests


def automatic_launch(monkeypatch, launch_id):
    monkeypatch.setenv(session_review.LAUNCH_ENV, launch_id)
    session_review.write(session_review.directory() / "launches" / f"{launch_id}.json", {"status": "starting"})


def write_pending(name, *, batch=False):
    path = session_review.directory() / "pending" / f"claude-{name}.json"

    transcript = session_review.directory() / "test-records" / f"{name}.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("{}\n", encoding="utf-8")
    session_review.write(
        path,
        {
            "key": path.stem,
            "host": "claude",
            "session_id": name,
            "review_batch": batch,
            "generation": f"{name}-generation",
            "transcript_path": str(transcript),
        },
    )


def write_previous(*, legacy, now, elapsed):
    path = session_review.directory() / "runs" / "previous.json"
    value = {"run_id": "previous", "status": "completed", "targets": [], "prepared": []}
    if not legacy:
        value["started_at"] = datetime.datetime.fromtimestamp(now - elapsed, datetime.UTC).isoformat()
    session_review.write(path, value)
    os.utime(path, (now - elapsed if legacy else now, now - elapsed if legacy else now))
