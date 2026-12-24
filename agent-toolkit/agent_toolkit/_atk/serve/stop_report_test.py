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
        try:
            write(loop)
        finally:
            reported.set()

    monkeypatch.setattr(stop_report, "_report", report)

    def slow_settings_read(loop: asyncio.AbstractEventLoop) -> None:
        stop_report.arm(loop)
        assert reported.wait(30)

    async def waiting_for_connections() -> None:
        await asyncio.Event().wait()

    async def serve() -> None:
        connections = asyncio.create_task(waiting_for_connections())
        await asyncio.sleep(0)
        await asyncio.to_thread(slow_settings_read, asyncio.get_running_loop())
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


def test_a_task_ending_while_read_does_not_lose_the_report(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def ended(_task: asyncio.Task[object]) -> str:
        raise AttributeError("'NoneType' object has no attribute 'f_code'")

    async def serve() -> None:
        stop_report._report(asyncio.get_running_loop())

    monkeypatch.setattr(asyncio, "format_call_graph", ended)
    asyncio.run(serve())
    [record] = [record for record in caplog.records if record.name == stop_report.__name__]
    assert "読めません" in record.getMessage()
