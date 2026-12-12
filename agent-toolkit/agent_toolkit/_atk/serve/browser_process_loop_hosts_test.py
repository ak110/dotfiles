import asyncio
import json
import os
import pathlib
import shutil
import sys
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import process_loop_remote, process_loop_status, wi_operations
from agent_toolkit._atk.serve.browser_process_loop_test import _app, _summary_value, _write_orchestrators
from agent_toolkit._common import host_homes
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401  # pylint: disable=unused-import
    _browser_app,
    _browser_fixture,
    _hold_route,
    _serve,
)

pytestmark = [pytest.mark.browser]


@pytest.mark.asyncio(loop_scope="session")
async def test_supervisor_on_another_host_is_shown_with_its_host(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """serveのホストで止まっていても、別のホストで動くスーパーバイザーの発話と稼働を表示する。

    内訳にそのホストを示す。  pyfltr: allow-comment
    """
    texts = _write_orchestrators(tmp_path, monkeypatch, running=False)
    remote = tmp_path / "remote-supervisor"
    shutil.copytree(tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor", remote)
    identity = ProcessIdentity.of(os.getpid())
    assert identity is not None
    (remote / "runner.json").write_text(json.dumps({"pid": os.getpid(), "process": identity.payload()}), encoding="utf-8")
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    operations = wi_operations.Operations(tmp_path / "notes")

    async def supervisor_host(_context: object, local_running: bool) -> str | None:
        assert local_running is False
        return "scorpionfish04"

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        assert host == "scorpionfish04"
        if op == process_loop_remote.STATUS:
            return {"status": process_loop_status.collect(operations, remote, args["at"], args["previous"])}
        return process_loop_remote.payload(op, args, directory=remote)

    monkeypatch.setattr(process_loop_remote, "supervisor_host", supervisor_host)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.set_viewport_size({"width": 360, "height": 640})
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-log-button").click()
        await expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(texts[-1])
        await expect(_summary_value(page.locator("#process-loop-status"), "要打ち手")).not_to_contain_text(
            "スーパーバイザーの停止、"
        )
        details = page.locator("#process-loop-status-details")
        await details.locator(":scope > summary").click()
        host = page.locator("#process-loop-status-summary dt").get_by_text("スーパーバイザーのホスト", exact=True)
        await expect(host.locator("xpath=following-sibling::dd[1]")).to_have_text("scorpionfish04")
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-remote-host-360x640.png")


def _host_records(tmp_path: pathlib.Path, name: str, generation: int, count: int) -> tuple[pathlib.Path, list[str]]:
    directory = tmp_path / "hosts" / name
    directory.mkdir(parents=True)
    session = f"44444444-0000-4000-8000-{generation:012d}"
    orchestrators = [{"generation": generation, "session_id": session, "started_at": 0, "reason": "起動"}]
    (directory / "state.json").write_text(json.dumps({"orchestrators": orchestrators}), encoding="utf-8")
    texts = [f"{name}の応答{index}" for index in range(count)]
    lines = [
        {"type": "assistant", "timestamp": "2026-12-08T00:00:00Z", "message": {"content": [{"type": "text", "text": text}]}}
        for text in texts
    ]
    record = tmp_path / "claude" / "projects" / "-hosts" / f"{session}.jsonl"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
    return directory, texts


@pytest.mark.cpu_limit(1.0, reason="1ページを超える発話を描画する")
@pytest.mark.asyncio(loop_scope="session")
async def test_switching_to_the_screen_shows_prepared_content_without_waiting(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """別の画面を表示している間に準備し、切り替えた直後に応答を待たずに最新の発話と状況を見せる。

    開くたびに読み直していた時は、回線の弱い環境で切替のたびに「取得中」を出した。  pyfltr: allow-comment
    """
    texts = _write_orchestrators(tmp_path, monkeypatch, running=False)
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    expect = playwright.async_api.expect
    release = asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        await release.wait()
        await route.continue_()

    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/")
        events = page.locator("#process-loop-transcript > .event")
        await expect(events.last).to_contain_text(texts[-1])
        await expect(page.locator("#process-loop-status-at")).to_contain_text("集計")
        await page.route("**/api/process-loop/**", hold)
        try:
            for _ in range(2):
                await page.locator(".app-nav:visible").get_by_role("link", name="process-loop", exact=True).click()
                await page.locator("#process-loop-log-button").click()
                await expect(events.last).to_be_in_viewport()
                await expect(page.locator("#process-loop-status-summary")).not_to_contain_text("取得中")
                await expect(page.locator("#process-loop-transcript")).not_to_have_attribute("aria-busy", "true")
                await page.locator(".app-nav:visible").get_by_role("link", name="ワークアイテム", exact=True).click()
        finally:
            release.set()


@pytest.mark.cpu_limit(1.0, reason="1ページを超える発話を描画し、ホストを替えながら読み直す")
@pytest.mark.asyncio(loop_scope="session")
async def test_switching_the_supervisor_host_replaces_the_utterances(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """表示するホストが替わると、新しいホストの発話だけに置き換わる。

    世代の大小と古い側の読み込み中の切り替えによらない。  pyfltr: allow-comment
    """
    local = _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {
        "host-a": _host_records(tmp_path, "host-a", 7, 210),
        "host-b": _host_records(tmp_path, "host-b", 1, 3),
        "host-c": _host_records(tmp_path, "host-c", 9, 2),
    }
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    current: dict[str, str | None] = {"host": "host-a"}

    async def supervisor_host(_context: object, _local_running: bool) -> str | None:
        return current["host"]

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        assert op == process_loop_remote.TRANSCRIPT
        return process_loop_remote.payload(op, args, directory=hosts[host][0])

    monkeypatch.setattr(process_loop_remote, "supervisor_host", supervisor_host)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-log-button").click()
        events = page.locator("#process-loop-transcript > .event")
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])

        for host, expected in (("host-b", hosts["host-b"][1]), ("host-c", hosts["host-c"][1]), (None, local)):
            current["host"] = host
            await page.clock.fast_forward(11_000)
            await expect(events.last).to_contain_text(expected[-1])
            if host is not None:
                await expect(events).to_have_count(len(expected))
            await expect(page.locator("#process-loop-transcript")).not_to_contain_text("host-a")

        current["host"] = "host-a"
        await page.clock.fast_forward(11_000)
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])
        current["host"] = "host-b"
        await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
        await expect(events).to_have_count(len(hosts["host-b"][1]))
        await expect(page.locator("#process-loop-transcript")).not_to_contain_text("host-a")


@pytest.mark.cpu_limit(1.0, reason="1ページを超える発話を描画し、古いページの応答を保留したままホストを替える")
@pytest.mark.asyncio(loop_scope="session")
async def test_host_switch_while_an_older_page_is_pending_hides_the_old_hosts_utterances(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧ホストが古いページの要求を受理して応答を保留している間にホストが替わっても、状況欄と発話欄のホストは揃う。

    旧ホストの発話は状況欄が新しいホストを示した時点で外れ、保留が解けた後の応答でも戻らない。  pyfltr: allow-comment
    """
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {"host-a": _host_records(tmp_path, "host-a", 7, 210), "host-b": _host_records(tmp_path, "host-b", 1, 3)}
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    for name, (directory, _) in hosts.items():
        (directory / "report-history.json").write_text(
            json.dumps([{"session": name, "at": 123, "text": f"{name}の報告"}]), encoding="utf-8"
        )
    operations = wi_operations.Operations(tmp_path / "notes")
    current = {"host": "host-a"}
    accepted = asyncio.Event()
    release = asyncio.Event()

    async def supervisor_host(_context: object, _local_running: bool) -> str | None:
        return current["host"]

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        directory = hosts[host][0]
        if op == process_loop_remote.STATUS:
            return {"status": process_loop_status.collect(operations, directory, args["at"], args["previous"])}
        if host == "host-a" and args.get("before") is not None:
            accepted.set()
            await release.wait()
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "supervisor_host", supervisor_host)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-log-button").click()
        transcript = page.locator("#process-loop-transcript")
        details = page.locator("#process-loop-status-details")
        await details.locator(":scope > summary").click()
        host_term = page.locator("#process-loop-status-summary dt").get_by_text("スーパーバイザーのホスト", exact=True)
        status_host = host_term.locator("xpath=following-sibling::dd[1]")
        report = page.locator("#process-loop-report")
        await expect(report).to_have_text("host-aの報告")
        await expect(transcript.locator(".event").last).to_contain_text(hosts["host-a"][1][-1])
        await expect(status_host).to_have_text("host-a")

        await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
        await asyncio.wait_for(accepted.wait(), timeout=5)
        current["host"] = "host-b"
        await page.clock.fast_forward(11_000)
        await expect(status_host).to_have_text("host-b")
        await expect(report).to_have_text("host-bの報告")
        await expect(transcript).not_to_contain_text("host-a")
        await expect(transcript.locator(".event")).to_have_count(len(hosts["host-b"][1]))
        await expect(transcript.locator(".event").last).to_contain_text(hosts["host-b"][1][-1])
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-host-switch-pending-older-status.png")
            await details.locator(":scope > summary").click()
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-host-switch-pending-older-transcript.png")
            await details.locator(":scope > summary").click()

        release.set()
        await page.clock.fast_forward(11_000)
        await expect(status_host).to_have_text("host-b")
        await expect(report).to_have_text("host-bの報告")
        await expect(transcript).not_to_contain_text("host-a")
        await expect(transcript.locator(".event")).to_have_count(len(hosts["host-b"][1]))


@pytest.mark.cpu_limit(1.0, reason="1ページを超える発話を描画し、応答を保留・遅延させながらホストを3回替える")
@pytest.mark.asyncio(loop_scope="session")
async def test_utterances_follow_the_latest_status_host_across_consecutive_switches(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """発話欄は状況欄が最後に示したホストの発話だけを採る。

    A→B→Cと続けて替わりBの応答が後から届く場合と、状況欄より遅れて旧ホストの応答が返る場合を含む。  pyfltr: allow-comment
    """
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {
        "host-a": _host_records(tmp_path, "host-a", 7, 210),
        "host-b": _host_records(tmp_path, "host-b", 1, 3),
        "host-c": _host_records(tmp_path, "host-c", 9, 2),
    }
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    operations = wi_operations.Operations(tmp_path / "notes")
    # pyfltr: allow-comment 状況欄と発話はそれぞれ要求ごとにホストを決めるため、両者を別々に替えて遅れを作る。
    current = {"status": "host-a", "transcript": "host-a"}
    hold_b = asyncio.Event()
    b_accepted = asyncio.Event()
    release_b = asyncio.Event()

    async def supervisor_host(_context: object, _local_running: bool) -> str | None:
        caller = sys._getframe(1).f_code.co_name  # pylint: disable=protected-access
        return current["transcript" if caller == "process_loop_transcript" else "status"]

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        directory = hosts[host][0]
        if op == process_loop_remote.STATUS:
            return {"status": process_loop_status.collect(operations, directory, args["at"], args["previous"])}
        if host == "host-b" and op == process_loop_remote.TRANSCRIPT and hold_b.is_set():
            b_accepted.set()
            await release_b.wait()
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "supervisor_host", supervisor_host)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-log-button").click()
        transcript = page.locator("#process-loop-transcript")
        events = transcript.locator(".event")
        details = page.locator("#process-loop-status-details")
        await details.locator(":scope > summary").click()
        host_term = page.locator("#process-loop-status-summary dt").get_by_text("スーパーバイザーのホスト", exact=True)
        status_host = host_term.locator("xpath=following-sibling::dd[1]")
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])
        await expect(status_host).to_have_text("host-a")

        # pyfltr: allow-comment A→B（Bの最新のページの応答を保留）→C。Bの応答はCの表示の後に届く。
        hold_b.set()
        current.update(status="host-b", transcript="host-b")
        await page.clock.fast_forward(11_000)
        await asyncio.wait_for(b_accepted.wait(), timeout=5)
        await expect(status_host).to_have_text("host-b")
        await expect(transcript).not_to_contain_text("host-a")
        current.update(status="host-c", transcript="host-c")
        await page.clock.fast_forward(11_000)
        await expect(status_host).to_have_text("host-c")
        await expect(events).to_have_count(len(hosts["host-c"][1]))
        await expect(events.last).to_contain_text(hosts["host-c"][1][-1])
        release_b.set()
        hold_b.clear()
        await page.clock.fast_forward(11_000)
        await expect(status_host).to_have_text("host-c")
        await expect(transcript).not_to_contain_text("host-b")
        await expect(events).to_have_count(len(hosts["host-c"][1]))

        # pyfltr: allow-comment 状況欄はAへ替わったが、発話の応答はまだBを返す。Bの発話を採らずに読み直し中と示す。
        current.update(status="host-a", transcript="host-b")
        await page.clock.fast_forward(11_000)
        await expect(status_host).to_have_text("host-a")
        await expect(transcript).to_contain_text("host-aへ替わったため、発話を読み直しています。")
        await expect(events).to_have_count(0)
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-host-lagging-status.png")
            await details.locator(":scope > summary").click()
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-host-lagging-transcript.png")
            await details.locator(":scope > summary").click()
        current["transcript"] = "host-a"
        await page.clock.fast_forward(11_000)
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])
        await expect(status_host).to_have_text("host-a")
        await expect(transcript).not_to_contain_text("host-b")
