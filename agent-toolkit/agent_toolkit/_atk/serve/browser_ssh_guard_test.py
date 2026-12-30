import asyncio
import json
import pathlib
import shutil
import subprocess
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk.ssh import config_access
from agent_toolkit._atk.wi.web_input import WebInputError
from agent_toolkit._testing import fixed_responses, serve_browser_manual
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _serve,
)

pytestmark = [pytest.mark.browser]


async def _remote_runner(_host: str, op: str, _args: list[str]) -> str:
    if op == "agents-list":
        return json.dumps({"roots": [], "records": {}})
    return json.dumps({"ok": True, "entries": []})


async def _wait_for_calls(log: pathlib.Path, host: str) -> list[str]:
    while True:
        if log.exists() and (calls := [line for line in log.read_text(encoding="utf-8").splitlines() if host in line]):
            return calls
        await asyncio.sleep(0.05)


@pytest.mark.usefixtures("own_process_tree")
@pytest.mark.cpu_limit(0.6, reason="リモートホストを持つ試験用アプリを起動し、常駐接続のSSHの起動を観測する")
@pytest.mark.asyncio(loop_scope="session")
async def test_browser_fixture_blocks_real_ssh(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed_responses.display(monkeypatch)
    guard = shutil.which("ssh")
    assert guard is not None
    log = pathlib.Path(guard).parent / "calls.log"
    with pytest.raises(WebInputError) as failure:
        await asyncio.to_thread(config_access.remote_snapshot, "guarded-host", read_only=True)
    cause = failure.value.__cause__
    assert isinstance(cause, subprocess.CalledProcessError) and cause.returncode == 255
    assert not log.exists()
    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, remote_hosts=("guarded-host",), ssh_runner=_remote_runner)
    async with _serve(app, browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/sessions")
        calls = await _wait_for_calls(log, "guarded-host")
    assert calls


def test_manual_fixture_mode_serves_behind_the_ssh_guard(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    observed: list[str | None] = []

    def run_instead(coroutine: typing.Coroutine[typing.Any, typing.Any, None]) -> None:
        coroutine.close()
        observed.append(shutil.which("ssh"))

    monkeypatch.setattr(serve_browser_manual.asyncio, "run", run_instead)
    assert serve_browser_manual._manual_browser_main(["fixture", str(tmp_path), "--isolated-child"]) == 0  # noqa: SLF001
    assert observed == [str(tmp_path / "ssh-guard" / "ssh")]
