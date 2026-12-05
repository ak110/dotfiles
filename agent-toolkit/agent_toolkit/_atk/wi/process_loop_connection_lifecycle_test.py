import contextlib
import os
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from pathlib import Path

import pytest
from filelock import FileLock

from agent_toolkit._atk import claude_connection, config, orchestrator, usage_refresh
from agent_toolkit._atk.wi import (
    process_loop_checks,
    process_loop_cli_monitor,
    process_loop_linux_supervisor,
    process_loop_log,
    process_loop_schedule,
)
from agent_toolkit._common import process_tree, usage_observation
from agent_toolkit._testing.process_loop_session_support import _ORIGINAL_CODEX_SESSION
from agent_toolkit._testing.process_loop_session_support import _isolate_process_loop_commands as _isolate_process_loop_commands


@pytest.mark.parametrize(("kind", "failure"), [("payg", "lock"), ("subscription", "lock"), ("subscription", "reclaim")])
def test_only_unreclaimed_probe_stops_operating_coordinator(tmp_path, monkeypatch, kind, failure):
    lock_path = tmp_path / "schedule.lock"
    marker = tmp_path / "operation-finished"
    release = tmp_path / "release-operation"
    diagnostics = []
    retained = []
    checks = []
    reclaim = process_tree.ReclaimError(["fixture child"], [], context="fixture probe")
    now = time.time()
    window = usage_observation.QuotaWindow("claude", "fixture", "five_hour", 100, now + 3600, now, contract="pro")
    config.save_mutable_settings(
        {"claude_payg_env": "ANTHROPIC_API_KEY=fixture-only-token\n", "claude_payg_weekly_budget_usd": "unlimited"}
    )
    monkeypatch.setattr(process_loop_schedule, "segment_started_at", lambda: 1.0)
    monkeypatch.setattr(process_loop_schedule, "refresh", lambda *_a, **_kw: [])
    monkeypatch.setattr(process_loop_checks, "launch_alert_checks", lambda: 0)
    monkeypatch.setattr(process_loop_schedule, "EVALUATE_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(process_loop_linux_supervisor.LinuxSupervisor, "launch", lambda *_a, **_kw: contextlib.nullcontext())
    monkeypatch.setattr(process_loop_log, "append", lambda event, **fields: diagnostics.append((event, fields)))
    monkeypatch.setattr(usage_refresh, "refresh_claude", lambda *_args: [window])
    background_call = process_loop_cli_monitor._BackgroundCall

    def track_check(*args):
        check = background_call(*args)
        checks.append(check)
        return check

    monkeypatch.setattr(process_loop_cli_monitor, "_BackgroundCall", track_check)

    @contextlib.contextmanager
    def locked() -> Generator[dict[str, object]]:
        with FileLock(lock_path, timeout=0.05):
            yield {"segment": {"started_at": 1.0}}

    def probe(*_args, **_kwargs):
        assert failure == "reclaim"
        raise reclaim

    monkeypatch.setattr(process_loop_schedule, "_locked", locked)
    monkeypatch.setattr(orchestrator, "claude_cli_payg_available", probe)
    argv = [
        sys.executable,
        "-c",
        "import sys,time; from pathlib import Path\n"
        "deadline = time.monotonic() + 60\n"
        "while not Path(sys.argv[2]).exists() and time.monotonic() < deadline: time.sleep(0.05)\n"
        "Path(sys.argv[1]).touch()",
        str(marker),
        str(release),
    ]

    def run() -> subprocess.CompletedProcess[bytes]:
        try:
            return _ORIGINAL_CODEX_SESSION(
                argv,
                dict(os.environ),
                Path(tmp_path),
                orchestrator="claude",
                claude_connection=claude_connection.Connection(kind),
                on_residual=retained.append,
            )
        finally:
            pending = [check for check in checks if not check.wait(5)]
            assert not pending

    if failure == "lock":

        def release_after_refresh_failure() -> None:
            # 更新の失敗の記録まで子を終わらせず、子の実行中に更新を走らせる。  pyfltr: allow-comment
            while not any(event == "claude_connection_refresh_failed" for event, _fields in list(diagnostics)):
                time.sleep(0.02)
            release.touch()

        releaser = threading.Thread(target=release_after_refresh_failure, daemon=True)
        releaser.start()
        with FileLock(lock_path):
            assert run().returncode == 0
        releaser.join(5)
        assert marker.exists()
        assert not retained
        failures = [fields for event, fields in diagnostics if event == "claude_connection_refresh_failed"]
        assert failures and all(fields == {"error": "Timeout"} for fields in failures)
    else:
        with pytest.raises(process_tree.ReclaimError) as raised:
            run()
        assert raised.value is reclaim
        assert retained == [reclaim]
        assert not marker.exists()
