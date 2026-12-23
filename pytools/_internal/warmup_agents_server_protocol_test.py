import asyncio
import contextlib
import pathlib
import subprocess
import sys

import anyio
import pytest
from agent_toolkit._common import (
    process_tree,
)
from agent_toolkit._testing import late_descendant

from pytools._internal import warmup_agents_server as _warmup
from pytools._internal.warmup_agents_server import _check_startup as _CHECK_STARTUP
from pytools._internal.warmup_agents_server import _check_targets as _CHECK_TARGETS
from pytools._internal.warmup_agents_server import _StartupOutcome as _STARTUP_OUTCOME


@pytest.mark.parametrize("behavior", ["ready", "empty", "timeout", "exit"])
def test_public_stdio_startup_checks_protocol_and_closes_owned_process(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, behavior: str, caplog: pytest.LogCaptureFixture
) -> None:
    server = _probe_server(tmp_path, behavior)
    monkeypatch.setattr(_warmup, "_STARTUP_TIMEOUT", 0.5)
    tasks: list[asyncio.Task[None]] = []
    fail_after = anyio.fail_after

    async def arm(scope: anyio.CancelScope) -> None:
        ready = tmp_path / ("startup.ready" if behavior == "timeout" else "process.ready")
        while not ready.exists():
            await asyncio.sleep(0.01)
        scope.deadline = anyio.current_time() + (0.05 if behavior == "timeout" else 0.5)

    @contextlib.contextmanager
    def after_ready(delay, **kwargs):
        # pyfltr: allow-comment プロセスの起動時間を除き、応答待ちだけを短い期限で観測する。
        controlled = delay == 0.5
        with fail_after(30 if controlled else delay, **kwargs) as scope:
            if controlled:
                tasks.append(asyncio.create_task(arm(scope)))
            yield scope

    monkeypatch.setattr(anyio, "fail_after", after_ready)

    async def check():
        try:
            return await _CHECK_STARTUP([sys.executable, str(server)])
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    outcome = asyncio.run(check())
    assert outcome.ok is (behavior == "ready")
    if behavior != "ready":
        assert "MCP起動確認に失敗" in outcome.message
        assert str(server) in outcome.message
    if behavior == "exit":
        assert "startup failed" in outcome.message and "Traceback" not in outcome.message
        assert "startup failed" in caplog.text and "Traceback" in caplog.text


def _probe_server(tmp_path: pathlib.Path, behavior: str) -> pathlib.Path:
    server = tmp_path / "server.py"
    server.write_text(
        "import json, pathlib, sys, time\n"
        f"pathlib.Path({str(tmp_path / 'process.ready')!r}).touch()\n"
        f"behavior = {behavior!r}\n"
        "for line in sys.stdin:\n"
        "    message = json.loads(line)\n"
        "    if 'id' not in message: continue\n"
        "    if behavior == 'exit':\n"
        "        print('startup failed', file=sys.stderr); sys.exit(7)\n"
        "    if behavior == 'timeout':\n"
        f"        exec({late_descendant.held_source(tmp_path / 'startup.release')!r})\n"
        "    if message['method'] == 'initialize':\n"
        "        result = {'protocolVersion': '2025-11-25', 'capabilities': {'tools': {}},\n"
        "                  'serverInfo': {'name': 'startup-probe', 'version': '1'}}\n"
        "    else:\n"
        "        result = {'tools': [] if behavior == 'empty' else [{'name': 'ping', 'inputSchema': {'type': 'object'}}]}\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': result}), flush=True)\n",
        encoding="utf-8",
    )
    return server


def test_unreclaimed_startup_process_is_reported_apart_from_startup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = [["python", "first"], ["python", "second"]]

    async def dependency(command):
        return _warmup.plugin_warmup.CommandOutcome(command, subprocess.CompletedProcess(command, 0, "", ""), 0)

    async def startup(command):
        if command[-1] == "first":
            raise process_tree.ReclaimError(["1: 残存"], [], context="起動確認")
        return _STARTUP_OUTCOME(True, command[-1])

    monkeypatch.setattr(_warmup.plugin_warmup, "check_command", dependency)
    monkeypatch.setattr(_warmup, "_check_startup", startup)
    first, second = asyncio.run(_CHECK_TARGETS(commands))
    assert isinstance(first, process_tree.ReclaimError)
    assert not isinstance(second, BaseException) and second[1] is not None and second[1].ok


@pytest.mark.parametrize("failed", [None, "dependency", "startup", "exception"])
def test_parallel_checks_keep_order_and_collect_other_roots(monkeypatch, failed):
    """依存と起動を並べて確かめ、1つが失敗しても残りの対象の結果を返す。  pyfltr: allow-comment"""
    commands = [["python", name] for name in ("first", "second", "third")]
    observed = []

    async def exercise():
        all_started = asyncio.Event()

        async def dependency(command):
            name = command[-2]
            observed.append((name, "dependency"))
            if len(observed) == 3:
                all_started.set()
            await asyncio.wait_for(all_started.wait(), 5)
            if name == "second" and failed == "exception":
                raise RuntimeError("確認の例外")
            code = 7 if name == "second" and failed == "dependency" else 0
            return _warmup.plugin_warmup.CommandOutcome(command, subprocess.CompletedProcess(command, code, "", ""), 0)

        async def startup(command):
            observed.append((command[-1], "startup"))
            return _STARTUP_OUTCOME(not (command[-1] == "second" and failed == "startup"), command[-1])

        monkeypatch.setattr(_warmup.plugin_warmup, "check_command", dependency)
        monkeypatch.setattr(_warmup, "_check_startup", startup)
        return await _CHECK_TARGETS(commands)

    outcomes = asyncio.run(exercise())
    assert len(outcomes) == 3
    first, second, third = outcomes
    assert not isinstance(first, BaseException)
    assert not isinstance(third, BaseException)
    assert first[1] is not None and first[1].ok
    assert third[1] is not None and third[1].ok
    assert ("first", "startup") in observed and ("third", "startup") in observed
    if failed == "exception":
        assert isinstance(second, RuntimeError)
    else:
        assert not isinstance(second, BaseException)
        if failed == "dependency":
            assert second[1] is None
        else:
            assert second[1] is not None
            assert second[1].ok is (failed is None)
