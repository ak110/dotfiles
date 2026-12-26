from __future__ import annotations

import pathlib
import subprocess
import sys

import pytest
from _pytest.outcomes import Failed

from agent_toolkit._testing import helpers, late_descendant, subprocess_diagnostics


def test_run_with_timeout_diagnostics_returns_completed_process() -> None:
    completed = subprocess_diagnostics.run_with_timeout_diagnostics(
        [sys.executable, "-c", "print('ok')"],
        capture_output=True,
        encoding="utf-8",
        timeout=600,
        check=False,
    )
    assert completed.returncode == 0
    assert completed.stdout.strip() == "ok"


def test_run_with_timeout_diagnostics_includes_outputs_and_snapshot_on_timeout(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "child.release"
    helpers.start_timeout_when_ready(monkeypatch, release.with_suffix(".ready"))
    script = (
        "import sys; "
        "print('partial-stdout', flush=True); "
        "print('partial-stderr', file=sys.stderr, flush=True); " + late_descendant.held_source(release)
    )
    state_root = tmp_path / "state"
    status_file = state_root / "agent-toolkit" / "statuses" / "parent-1" / "root.json"
    status_file.parent.mkdir(parents=True)
    status_file.write_text('{"session-1": {"status": "completed"}}', encoding="utf-8")

    with pytest.raises(Failed) as error:
        subprocess_diagnostics.run_with_timeout_diagnostics(
            [sys.executable, "-c", script],
            capture_output=True,
            encoding="utf-8",
            timeout=0.3,
            check=False,
            diagnose=lambda: subprocess_diagnostics.agents_state_snapshot(
                state_root, parent="parent-1", session_id="session-1"
            ),
        )
    message = str(error.value)
    assert "partial-stdout" in message
    assert "partial-stderr" in message
    assert "parent-1" in message
    assert "root.json" in message
    assert '"status": "completed"' in message


def test_communicate_with_timeout_diagnostics_includes_outputs_and_stops_process(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "child.release"
    helpers.start_timeout_when_ready(monkeypatch, release.with_suffix(".ready"))
    script = (
        "import sys; print('comm-stdout', flush=True); print('comm-stderr', file=sys.stderr, flush=True); "
        + late_descendant.held_source(release)
    )
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
    )
    with pytest.raises(Failed) as error:
        subprocess_diagnostics.communicate_with_timeout_diagnostics(
            process,
            "",
            timeout=0.3,
            diagnose=lambda: "custom-state-detail",
        )
    message = str(error.value)
    assert "comm-stdout" in message
    assert "comm-stderr" in message
    assert "custom-state-detail" in message
    assert process.poll() is not None
