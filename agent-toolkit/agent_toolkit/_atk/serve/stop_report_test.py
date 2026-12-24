import asyncio
import subprocess
import sys
import threading

import pytest

from agent_toolkit._atk.serve import stop_report

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.mark.windows
def test_a_long_stop_names_what_it_waits_for(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """2026-12-24の停止の時間切れでは、待っていた処理がどこにも残らなかった。  pyfltr: allow-comment"""
    monkeypatch.setattr(stop_report, "REPORT_SECONDS", 0.1)
    reported = threading.Event()
    write = stop_report._report

    def report(loop: asyncio.AbstractEventLoop) -> None:
        write(loop)
        reported.set()

    monkeypatch.setattr(stop_report, "_report", report)

    def slow_settings_read() -> None:
        assert reported.wait(30)

    async def waiting_for_connections() -> None:
        await asyncio.Event().wait()

    async def serve() -> None:
        connections = asyncio.create_task(waiting_for_connections())
        await asyncio.sleep(0)
        stop_report.arm(asyncio.get_running_loop())
        await asyncio.to_thread(slow_settings_read)
        connections.cancel()

    child = subprocess.Popen(
        [sys.executable, "-c", "input()", '{"env": {"ANTHROPIC_API_KEY": "fixture-value"}}'], stdin=subprocess.PIPE
    )
    try:
        asyncio.run(serve())
    finally:
        child.communicate(b"\n", timeout=30)
    [record] = [record for record in caplog.records if record.name == stop_report.__name__]
    text = record.getMessage()
    assert "slow_settings_read" in text and "waiting_for_connections" in text
    assert f"子プロセス {child.pid}: " in text and "ANTHROPIC_API_KEY" in text
    assert "fixture-value" not in text
