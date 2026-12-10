import asyncio
import json
import pathlib
import shutil
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk import usage_refresh
from agent_toolkit._atk.serve import process_loop_intervene
from agent_toolkit._testing import serve_browser_manual
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_app,
    _browser_fixture,
    _serve,
)

pytestmark = [pytest.mark.browser]


async def _remote_runner(_host: str, op: str, _args: list[str]) -> str:
    if op in {"agents-list", "agents-list-all"}:
        return json.dumps({"roots": [], "records": {}})
    return json.dumps({"ok": True, "entries": []})


async def _wait_for_calls(log: pathlib.Path, host: str) -> list[str]:
    for _ in range(200):
        if log.exists() and (calls := [line for line in log.read_text(encoding="utf-8").splitlines() if host in line]):
            return calls
        await asyncio.sleep(0.05)
    raise AssertionError(f"{host}へのSSHの起動が遮断の記録に届かない")


@pytest.mark.cpu_limit(0.6, reason="リモートホストを持つ試験用アプリを起動し、常駐接続のSSHの起動を観測する")
@pytest.mark.asyncio(loop_scope="session")
async def test_browser_fixture_blocks_real_ssh(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """browser試験の共有fixtureの下では、serveのどの経路のSSHも実ホストへ届かない。  pyfltr: allow-comment"""
    monkeypatch.setattr(usage_refresh, "refresh_for_display", lambda *, force=False: {})
    guard = shutil.which("ssh")
    assert guard is not None
    log = pathlib.Path(guard).parent / "calls.log"
    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, remote_hosts=("guarded-host",), ssh_runner=_remote_runner)
    async with _serve(app, browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/sessions")
        calls = await _wait_for_calls(log, "guarded-host")
    assert calls


def test_manual_fixture_mode_serves_behind_the_ssh_guard(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """手動確認のfixtureモードは、アプリを動かす間ずっとSSHと外部プロセスの起動を代わりへ向ける。  pyfltr: allow-comment"""
    observed: list[str | None] = []

    def run_instead(coroutine: typing.Coroutine[typing.Any, typing.Any, None]) -> None:
        coroutine.close()
        observed.append(shutil.which("ssh"))
        observed.append(process_loop_intervene.windows_job.start_independent_process.__qualname__)

    monkeypatch.setattr(serve_browser_manual.asyncio, "run", run_instead)
    assert serve_browser_manual._manual_browser_main(["fixture", str(tmp_path), "--isolated-child"]) == 0  # noqa: SLF001
    # pyfltr: allow-comment 介入の「起動」も、実プロセスを起動しない起動の層の代わりへ向く。
    assert observed == [str(tmp_path / "ssh-guard" / "ssh"), "guard_process_launch.<locals>.start"]
