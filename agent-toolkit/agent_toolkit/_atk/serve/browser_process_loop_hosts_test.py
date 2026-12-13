import asyncio
import json
import os
import pathlib
import shutil
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import process_loop_remote, process_loop_status, retained, wi_operations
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


async def _open_log(page: playwright.async_api.Page, port: int) -> None:
    await page.clock.install()
    await page.goto(f"http://127.0.0.1:{port}/process-loop")
    await page.locator("#process-loop-log-button").click()


@pytest.mark.asyncio(loop_scope="session")
async def test_remote_supervisor_shows_status_without_host_name(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """serveのホストで止まっていても、別のホストで動くスーパーバイザーの発話と稼働を表示する。

    接続先のホスト名は出さない。  pyfltr: allow-comment
    """
    texts = _write_orchestrators(tmp_path, monkeypatch, running=False)
    remote = tmp_path / "remote-supervisor"
    shutil.copytree(tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor", remote)
    identity = ProcessIdentity.of(os.getpid())
    assert identity is not None
    (remote / "runner.json").write_text(json.dumps({"pid": os.getpid(), "process": identity.payload()}), encoding="utf-8")
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    operations = wi_operations.Operations(tmp_path / "notes")

    async def supervisor_host(_context: object, local_running: bool, _previous: str | None = None) -> str | None:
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
        status = page.locator("#process-loop-status")
        await expect(_summary_value(status, "スーパーバイザー")).to_have_text("稼働中")
        await expect(status).not_to_contain_text("scorpionfish04")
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
        await expect(page.locator("#process-loop-status-summary")).to_contain_text("オーケストレーター")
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

    async def supervisor_host(_context: object, _local_running: bool, _previous: str | None = None) -> str | None:
        return current["host"]

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"]}}
        return process_loop_remote.payload(op, args, directory=hosts[host][0])

    monkeypatch.setattr(process_loop_remote, "supervisor_host", supervisor_host)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    async with _serve(app, browser) as (_context, page, port):
        await _open_log(page, port)
        events = page.locator("#process-loop-transcript > .event")
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])

        for host, expected in (("host-b", hosts["host-b"][1]), ("host-c", hosts["host-c"][1]), (None, local)):
            current["host"] = host
            store.request("loop-host")
            await page.clock.fast_forward(11_000)
            await expect(events.last).to_contain_text(expected[-1])
            if host is not None:
                await expect(events).to_have_count(len(expected))
            await expect(page.locator("#process-loop-transcript")).not_to_contain_text("host-a")

        current["host"] = "host-a"
        store.request("loop-host")
        await page.clock.fast_forward(11_000)
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])
        current["host"] = "host-b"
        store.request("loop-host")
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
            json.dumps(
                [
                    {
                        "session": name,
                        "at": 123,
                        "text": f"## 次のリリース\n{name}の報告",
                        "next_release": {"test": [{"filename": "20261212-192036-001.md", "title": "遠隔の変更"}]}
                        if name == "host-a"
                        else None,
                    }
                ]
            ),
            encoding="utf-8",
        )
    operations = wi_operations.Operations(tmp_path / "notes")
    current = {"host": "host-a"}
    accepted = asyncio.Event()
    release = asyncio.Event()

    async def supervisor_host(_context: object, _local_running: bool, _previous: str | None = None) -> str | None:
        return current["host"]

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        directory = hosts[host][0]
        if op == process_loop_remote.STATUS:
            row = process_loop_status.collect(operations, directory, args["at"], args["previous"])
            row["orchestrator_status"] = {"host-a": "動作中", "host-b": "停止", "host-c": None}[host]
            return {"status": row}
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "supervisor_host", supervisor_host)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    async with _serve(app, browser) as (_context, page, port):
        await _open_log(page, port)
        transcript = page.locator("#process-loop-transcript")

        orchestrator = _summary_value(page.locator("#process-loop-status"), "オーケストレーター")
        report = page.locator("#process-loop-report")
        await expect(report).to_contain_text("host-aの報告")
        await expect(report).to_contain_text("遠隔の変更")
        await expect(transcript.locator(".event").last).to_contain_text(hosts["host-a"][1][-1])
        await expect(orchestrator).to_have_text("動作中")

        async def hold_older(route: playwright.async_api.Route) -> None:
            response = await route.fetch()
            accepted.set()
            await release.wait()
            await route.fulfill(response=response)

        await page.route("**/api/process-loop/transcript?*before=*", hold_older)
        await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
        await asyncio.wait_for(accepted.wait(), timeout=5)
        current["host"] = "host-b"
        store.request("loop-host")
        await page.clock.fast_forward(11_000)
        await expect(orchestrator).to_have_text("停止")
        await expect(report).to_contain_text("host-bの報告")
        await expect(report).to_contain_text("一覧を取得できなかった")
        await expect(transcript).not_to_contain_text("host-a")
        await expect(transcript.locator(".event")).to_have_count(len(hosts["host-b"][1]))
        await expect(transcript.locator(".event").last).to_contain_text(hosts["host-b"][1][-1])
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-host-switch-pending-older-transcript.png")

        release.set()
        await page.clock.fast_forward(11_000)
        await expect(orchestrator).to_have_text("停止")
        await expect(report).to_contain_text("host-bの報告")
        await expect(report).to_contain_text("一覧を取得できなかった")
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
    current = {"status": "host-a"}
    hold_b = asyncio.Event()
    b_accepted = asyncio.Event()
    release_b = asyncio.Event()

    async def supervisor_host(_context: object, _local_running: bool, _previous: str | None = None) -> str | None:
        return current["status"]

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        directory = hosts[host][0]
        if op == process_loop_remote.STATUS:
            row = process_loop_status.collect(operations, directory, args["at"], args["previous"])
            row["orchestrator_status"] = {"host-a": "動作中", "host-b": "停止", "host-c": None}[host]
            return {"status": row}
        if host == "host-b" and op == process_loop_remote.TRANSCRIPT and hold_b.is_set():
            b_accepted.set()
            await release_b.wait()
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "supervisor_host", supervisor_host)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    async with _serve(app, browser) as (_context, page, port):
        await _open_log(page, port)
        transcript = page.locator("#process-loop-transcript")
        events = transcript.locator(".event")

        orchestrator = _summary_value(page.locator("#process-loop-status"), "オーケストレーター")
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])
        await expect(orchestrator).to_have_text("動作中")

        # pyfltr: allow-comment A→B（Bの最新のページの応答を保留）→C。Bの応答はCの表示の後に届く。
        hold_b.set()
        current["status"] = "host-b"
        store.request("loop-host")
        await page.clock.fast_forward(11_000)
        await asyncio.wait_for(b_accepted.wait(), timeout=5)
        await expect(orchestrator).to_have_text("停止")
        await expect(transcript).not_to_contain_text("host-a")
        current["status"] = "host-c"
        store.request("loop-host")
        await page.clock.fast_forward(11_000)
        await expect(orchestrator).to_have_text("未確認")
        await expect(events).to_have_count(len(hosts["host-c"][1]))
        await expect(events.last).to_contain_text(hosts["host-c"][1][-1])
        release_b.set()
        hold_b.clear()
        await page.clock.fast_forward(11_000)
        await expect(orchestrator).to_have_text("未確認")
        await expect(transcript).not_to_contain_text("host-b")
        await expect(events).to_have_count(len(hosts["host-c"][1]))

        async def delayed(route: playwright.async_api.Route) -> None:
            await route.fulfill(json={"host": "host-b", "running": True, "events": [], "before": None})

        await page.route("**/api/process-loop/transcript?*", delayed)
        current["status"] = "host-a"
        store.request("loop-host")
        await page.clock.fast_forward(11_000)
        await expect(orchestrator).to_have_text("動作中")
        await expect(transcript).to_contain_text("host-aへ替わったため、発話を読み直しています。")
        await expect(events).to_have_count(0)
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-host-lagging-transcript.png")
        await page.unroute("**/api/process-loop/transcript?*", delayed)
        await page.clock.fast_forward(11_000)
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])
        await expect(orchestrator).to_have_text("動作中")
        await expect(transcript).not_to_contain_text("host-b")
