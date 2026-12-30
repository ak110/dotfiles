import asyncio
import datetime
import functools
import json
import os
import pathlib
import re
import shutil
import typing

import playwright.async_api
import pytest
import quart

from agent_toolkit._atk.loop import host_status
from agent_toolkit._atk.serve import process_loop_remote, process_loop_status, retained, wi_operations
from agent_toolkit._atk.serve.browser_kept_content_test import KEPT
from agent_toolkit._atk.serve.browser_process_loop_test import (
    _app,
    _summary_value,
    _write_orchestrators,
)
from agent_toolkit._atk.serve.process_loop_remote import RunningPlace
from agent_toolkit._common import host_homes
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _hold_route,
    _serve,
    _UnansweredReads,
    _wait_async_condition,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]


@pytest.fixture(autouse=True)
def _no_repository_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    collect = process_loop_remote._collect

    def without_counts(at: float | None, previous: typing.Any) -> dict[str, typing.Any]:
        return {"repositories": []} if at is None else collect(at, previous)

    monkeypatch.setattr(process_loop_remote, "_collect", without_counts)


def _places(*hosts: str | None) -> tuple[RunningPlace, ...]:
    return tuple(RunningPlace(host, f"user@{host or 'serve'}") for host in hosts if host is not None)


async def _open_log(page: playwright.async_api.Page, port: int, *, start: datetime.datetime | None = None) -> None:
    await page.clock.install(time=start)
    await page.goto(f"http://127.0.0.1:{port}/process-loop")
    await page.locator("#process-loop-log-button").click()


@pytest.mark.asyncio(loop_scope="session")
async def test_remote_supervisor_shows_status_without_host_name(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=False)
    remote = tmp_path / "remote-supervisor"
    shutil.copytree(tmp_path / "state" / "agent-toolkit" / "process-loop" / "supervisor", remote)
    identity = ProcessIdentity.of(os.getpid())
    assert identity is not None
    (remote / "runner.json").write_text(json.dumps({"pid": os.getpid(), "process": identity.payload()}), encoding="utf-8")
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    operations = wi_operations.Operations(tmp_path / "notes")

    async def running_places(_context: object, local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        assert local_running is False
        return _places("scorpionfish04")

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        assert host == "scorpionfish04"
        if op == process_loop_remote.STATUS:
            return {"status": host_status.collect(operations.private_notes, remote, args["at"])}
        return process_loop_remote.payload(op, args, directory=remote)

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.set_viewport_size({"width": 360, "height": 640})
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await page.locator("#process-loop-log-button").click()
        await expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(texts[-1])
        status = page.locator("#process-loop-status")
        await expect(_summary_value(status, "スーパーバイザー")).to_have_text("稼働中")
        await expect(page.locator("#process-loop-status-summary")).not_to_contain_text("scorpionfish04")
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


@routed_responses
@pytest.mark.cpu_limit(1.0, reason="1ページを超える発話を描画する")
@pytest.mark.asyncio(loop_scope="session")
async def test_switching_to_the_screen_shows_prepared_content_without_waiting(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = _write_orchestrators(tmp_path, monkeypatch, running=False)
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    expect = playwright.async_api.expect
    release = asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        await release.wait()
        await route.continue_()

    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        reads = _UnansweredReads(page)
        await page.goto(f"http://127.0.0.1:{port}/")
        await reads.wait_followed()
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
    local = _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {
        "host-a": _host_records(tmp_path, "host-a", 7, 210),
        "host-b": _host_records(tmp_path, "host-b", 1, 3),
        "host-c": _host_records(tmp_path, "host-c", 9, 2),
    }
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    current: dict[str, str | None] = {"host": "host-a"}

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return _places(current["host"])

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"]}}
        return process_loop_remote.payload(op, args, directory=hosts[host][0])

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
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


@pytest.mark.asyncio(loop_scope="session")
async def test_utterances_of_the_new_host_show_before_its_status_replaces_the_kept_one(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {"host-a": _host_records(tmp_path, "host-a", 7, 2), "host-b": _host_records(tmp_path, "host-b", 1, 3)}
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    current = "host-a"

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return _places(current)

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"]}}
        return process_loop_remote.payload(op, args, directory=hosts[host][0])

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    app = typing.cast(quart.Quart, _app(tmp_path))
    store = retained.for_app(app)
    statuses = asyncio.Event()
    statuses.set()

    @app.before_request
    async def hold() -> None:
        if quart.request.path == "/api/process-loop/status":
            await statuses.wait()

    async with _serve(app, browser) as (_context, page, port):
        try:
            await page.goto(f"http://127.0.0.1:{port}/process-loop?tab=log")
            events = page.locator("#process-loop-transcript > .event")
            await expect(events.last).to_contain_text(hosts["host-a"][1][-1])
            await _wait_async_condition(page, KEPT, ["/api/shell", "/api/process-loop/status", "/api/process-loop/transcript"])
            current = "host-b"
            store.request("loop-host")
            statuses.clear()
            await page.reload()
            await expect(events).to_have_count(len(hosts["host-b"][1]))
            await expect(events.last).to_contain_text(hosts["host-b"][1][-1])
        finally:
            statuses.set()
        await expect(page.locator("#process-loop-status[aria-busy], #process-loop-transcript[aria-busy]")).to_have_count(0)
        await expect(events).to_have_count(len(hosts["host-b"][1]))


@pytest.mark.asyncio(loop_scope="session")
async def test_kept_place_is_shown_but_not_used_as_a_destination(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {"host-a": _host_records(tmp_path, "host-a", 7, 2), "host-b": _host_records(tmp_path, "host-b", 1, 3)}
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return _places("host-a", "host-b")

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"], "actions": {"スーパーバイザーの停止": False}}}
        return process_loop_remote.payload(op, args, directory=hosts[host][0])

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    app = typing.cast(quart.Quart, _app(tmp_path))
    statuses = asyncio.Event()
    statuses.set()

    @app.before_request
    async def hold() -> None:
        if quart.request.path == "/api/process-loop/status":
            await statuses.wait()

    async with _serve(app, browser) as (_context, page, port):
        destination = page.locator("#process-loop-drain-place")
        try:
            await page.goto(f"http://127.0.0.1:{port}/process-loop?tab=intervene")
            await expect(destination).to_contain_text("host-a")
            await _wait_async_condition(page, KEPT, ["/api/shell", "/api/process-loop/status"])
            statuses.clear()
            await page.reload()
            await expect(page.locator("#process-loop-place")).to_have_value("host-a")
            await expect(page.locator("#process-loop-drain-button")).to_be_hidden()
        finally:
            statuses.set()
        await expect(destination).to_contain_text("host-a")


@routed_responses
@pytest.mark.cpu_limit(1.0, reason="1ページを超える発話を描画し、古いページの応答を保留したままホストを替える")
@pytest.mark.asyncio(loop_scope="session")
async def test_host_switch_while_an_older_page_is_pending_hides_the_old_hosts_utterances(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return _places(current["host"])

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        directory = hosts[host][0]
        if op == process_loop_remote.STATUS:
            row = host_status.collect(operations.private_notes, directory, args["at"])
            row["orchestrator_status"] = {"host-a": "動作中", "host-b": "停止", "host-c": None}[host]
            return {"status": row}
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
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
        await accepted.wait()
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


@routed_responses
@pytest.mark.cpu_limit(1.0, reason="1ページを超える発話を描画し、読み足しの失敗の後にホストを替える")
@pytest.mark.asyncio(loop_scope="session")
async def test_failed_older_page_is_not_retried_for_the_next_host(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {"host-a": _host_records(tmp_path, "host-a", 7, 210), "host-b": _host_records(tmp_path, "host-b", 1, 3)}
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    operations = wi_operations.Operations(tmp_path / "notes")
    current = {"host": "host-a"}

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return _places(current["host"])

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        directory = hosts[host][0]
        if op == process_loop_remote.STATUS:
            return {"status": host_status.collect(operations.private_notes, directory, args["at"])}
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    async with _serve(app, browser) as (_context, page, port):
        opened: list[str] = []
        page.on("request", lambda request: opened.append(request.url) if "/transcript?" in request.url else None)
        await _open_log(page, port)
        events = page.locator("#process-loop-transcript .event")
        notice = page.locator("#update-status")
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])
        await page.route(
            "**/api/process-loop/transcript?*before=*",
            lambda route: route.fulfill(status=400, json={"error": "古い発話を読めない"}),
        )
        async with page.expect_response("**/api/process-loop/transcript?*before=*"):
            await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
        await expect(notice).to_contain_text("古い発話を読めない")
        assert len([url for url in opened if "before=" not in url]) == 1, opened
        current["host"] = "host-b"
        store.request("loop-host")
        await page.clock.fast_forward(1_000)
        await page.evaluate("document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'loop-status'}}))")
        await expect(events.last).to_contain_text(hosts["host-b"][1][-1])
        await expect(notice).to_be_hidden()
        await page.clock.fast_forward(31_000)
        await expect(events).to_have_count(len(hosts["host-b"][1]))


@routed_responses
@pytest.mark.cpu_limit(1.0, reason="1ページを超える発話を描画し、応答を保留・遅延させながらホストを3回替える")
@pytest.mark.asyncio(loop_scope="session")
async def test_utterances_follow_the_latest_status_host_across_consecutive_switches(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return _places(current["status"])

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        directory = hosts[host][0]
        if op == process_loop_remote.STATUS:
            row = host_status.collect(operations.private_notes, directory, args["at"])
            row["orchestrator_status"] = {"host-a": "動作中", "host-b": "停止", "host-c": None}[host]
            return {"status": row}
        if host == "host-b" and op == process_loop_remote.TRANSCRIPT and hold_b.is_set():
            b_accepted.set()
            await release_b.wait()
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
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

        hold_b.set()
        current["status"] = "host-b"
        store.request("loop-host")
        await page.clock.fast_forward(11_000)
        await b_accepted.wait()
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
            await route.fulfill(json={"host": "host-a", "running": True, "events": [], "before": None})

        await page.route("**/api/process-loop/transcript?*", delayed)
        current["status"] = "host-b"
        store.request("loop-host")
        await page.clock.fast_forward(11_000)
        await expect(orchestrator).to_have_text("停止")
        await expect(transcript).to_contain_text("host-bへ替わったため、発話を読み直しています。")
        await expect(events).to_have_count(0)
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-host-lagging-transcript.png")
        await page.unroute("**/api/process-loop/transcript?*", delayed)
        await page.clock.fast_forward(11_000)
        await expect(events.last).to_contain_text(hosts["host-b"][1][-1])
        await expect(orchestrator).to_have_text("停止")
        await expect(transcript).not_to_contain_text("host-a")


@routed_responses
@pytest.mark.cpu_limit(1.0, reason="2か所の発話・報告・指示を描画し、場所を切り替えながら読み直す")
@pytest.mark.parametrize("width", [390, 1280])
@pytest.mark.asyncio(loop_scope="session")
async def test_places_are_listed_and_the_chosen_one_is_shown_and_addressed(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {"aki@euryale": _host_records(tmp_path, "host-a", 7, 2), "stheno": _host_records(tmp_path, "host-b", 1, 3)}
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    for name, (directory, _) in hosts.items():
        report = {"session": name, "at": 123, "text": f"{name}の報告"}
        (directory / "report-history.json").write_text(json.dumps([report]), encoding="utf-8")
    reason = {"lane_reason": {"text": "aki@euryaleの段取り", "at": 1, "lanes": []}}
    (hosts["aki@euryale"][0] / "judgment.json").write_text(json.dumps(reason), encoding="utf-8")
    running = [RunningPlace("aki@euryale", "aki@euryale"), RunningPlace("stheno", "ms@STHENO")]

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return tuple(running)

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            display = {"aki@euryale": "動作中", "stheno": "待機中"}[host]
            return {"status": {"at": args["at"], "orchestrator_status": display, "actions": {"スーパーバイザーの停止": False}}}
        return process_loop_remote.payload(op, args, directory=hosts[host][0])

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    async with _serve(app, browser) as (_context, page, port):
        await page.clock.install()
        await page.set_viewport_size({"width": width, "height": 800})
        release = asyncio.Event()

        async def fail_switch(route: playwright.async_api.Route) -> None:
            await release.wait()
            await route.fulfill(status=503, json={"error": "応答しない"})

        status_url = "**/api/process-loop/status?place=stheno"
        await page.route(status_url, fail_switch)
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        places = page.get_by_role("combobox", name="表示する場所")
        await expect(places.locator("option")).to_have_text(["aki@euryale", "stheno"])

        async def shows(name: str, orchestrator: str) -> None:
            await expect(places).to_have_value(name)
            await expect(_summary_value(page.locator("#process-loop-status"), "オーケストレーター")).to_have_text(orchestrator)
            await page.locator("#process-loop-overview-button").click()
            await expect(page.locator("#process-loop-report")).to_have_text(f"{name}の報告")
            await page.locator("#process-loop-directives-button").click()
            if name == "aki@euryale":
                await expect(page.locator("#process-loop-lane-reason-list")).to_contain_text(f"{name}の段取り")
            else:
                await expect(page.locator("#process-loop-lane-reason-empty")).to_have_text("記録されている段取りはありません。")
            await page.locator("#process-loop-log-button").click()
            await expect(page.locator("#process-loop-transcript > .event")).to_have_count(len(hosts[name][1]))
            await expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(hosts[name][1][-1])

        await shows("aki@euryale", "動作中")
        status = page.locator("#process-loop-status")
        await page.locator("#process-loop-directives-button").click()
        started, held = asyncio.Event(), asyncio.Event()
        try:
            await places.press("ArrowDown")
            await expect(places).to_be_focused()
            await expect(places).to_have_value("stheno")
            await expect(_summary_value(status, "スーパーバイザー")).to_have_text("取得中…")
            await expect(_summary_value(status, "オーケストレーター")).to_have_text("取得中…")
            await expect(page.locator("#process-loop-switching")).to_have_text("sthenoの内容を読み込んでいます。")
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.screenshot(path=pathlib.Path(directory) / f"process-loop-place-reading-{width}.png")
            tabs = {
                "overview": "#process-loop-report",
                "directives": "#process-loop-directives-body",
                "log": "#process-loop-transcript",
            }
            for tab, content in tabs.items():
                await page.locator(f"#process-loop-{tab}-button").click()
                await expect(page.locator(content)).to_be_hidden()
            await expect(page.locator("#process-loop-directives-button")).to_have_text("指示")
            await page.locator("#process-loop-intervene-button").click()
            await expect(page.locator("#process-loop-drain")).to_have_attribute("inert", "")
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.screenshot(path=pathlib.Path(directory) / f"process-loop-place-switching-{width}.png")
            release.set()
            await expect(places).to_have_value("aki@euryale")
            await expect(page.locator("#update-status")).to_contain_text("sthenoへ切り替えられません。")
            await expect(page.locator("#update-status")).to_contain_text("sthenoの電源とSSHの接続を確かめてください。")
            await expect(page.locator("#process-loop-drain-place")).to_have_text("aki@euryale")
            await expect(page.locator("#process-loop-drain")).not_to_have_attribute("inert", "")
            await page.route(status_url, functools.partial(_hold_route, started=started, release=held))
            await expect(page.locator("#process-loop-directives-button")).to_have_text("指示 (1)")
            await shows("aki@euryale", "動作中")
        finally:
            release.set()
            await page.unroute(status_url, fail_switch)
        try:
            await places.select_option("stheno")
            await started.wait()
            await places.select_option("aki@euryale")
            await shows("aki@euryale", "動作中")
            async with page.expect_response(status_url):
                held.set()
        finally:
            held.set()
            await page.unroute(status_url)
        await shows("aki@euryale", "動作中")
        await places.select_option("stheno")
        await shows("stheno", "待機中")
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / f"process-loop-places-{width}.png")

        await page.locator("#process-loop-intervene-button").click()
        await expect(page.locator("#process-loop-drain-place")).to_have_text("stheno")
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / f"process-loop-places-stop-{width}.png")

        running.pop()
        store.request("loop-host")
        async with asyncio.timeout(15):
            while len(store.get("loop-host").value or ()) != 1:
                await asyncio.sleep(0.02)
        await page.clock.fast_forward(11_000)
        await expect(places).to_be_hidden()
        await expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(hosts["aki@euryale"][1][-1])


def _is_read(kind: str) -> typing.Callable[[playwright.async_api.Response], bool]:
    return lambda response: f"/api/process-loop/{kind}" in response.url


@pytest.mark.asyncio(loop_scope="session")
async def test_log_says_it_is_being_read_until_the_first_utterances_arrive(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    directory, texts = _host_records(tmp_path, "remote", 7, 3)
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    release = asyncio.Event()

    async def places(*_args: object) -> tuple[RunningPlace, ...]:
        return _places("remote")

    async def read(_context: object, _host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"]}}
        await release.wait()
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "running_places", places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    async with _serve(app, browser) as (_context, page, port):
        answers = {kind: page.wait_for_event("response", _is_read(kind)) for kind in ("reports", "directives")}
        await asyncio.gather(page.goto(f"http://127.0.0.1:{port}/process-loop"), *answers.values())
        reports, directives = page.locator("#process-loop-report-state"), page.locator("#process-loop-directives-state")
        await expect(reports.get_by_role("progressbar", name="点検報告を取得中")).to_be_visible()
        await page.locator("#process-loop-directives-button").click()
        await expect(directives.get_by_role("progressbar", name="指示を取得中")).to_be_visible()
        await expect(page.locator("#process-loop-directives-body")).to_be_hidden()
        await page.locator("#process-loop-log-button").click()
        transcript = page.locator("#process-loop-transcript")
        try:
            await expect(transcript).to_have_text(re.compile("の発話を読み込んでいます。$"))
            await expect(transcript).to_have_attribute("aria-busy", "true")
        finally:
            release.set()
        await expect(transcript.locator(".event").last).to_contain_text(texts[-1])
        await expect(reports).to_have_text("まだ報告はありません。")
        await expect(directives).to_be_hidden()
        await expect(transcript).not_to_contain_text("読み込んでいます")
        await expect(transcript).not_to_have_attribute("aria-busy", "true")
        await _wait_async_condition(page, KEPT, ["/api/shell", "/api/process-loop/status", "/api/process-loop/transcript"])

        release.clear()
        store.request("loop-log", "remote", invalidate=True)
        replaced = "読み直した応答"
        record = next((tmp_path / "claude" / "projects" / "-hosts").glob("*.jsonl"))
        record.write_text(record.read_text(encoding="utf-8").replace(texts[-1], replaced), encoding="utf-8")
        try:
            async with page.expect_response(lambda response: "/transcript" in response.url) as answered:
                await page.reload()
            assert (await (await answered.value).json())["state"] == "reading"
            await expect(transcript.locator(".event").last).to_contain_text(texts[-1])
            await expect(transcript).to_have_attribute("aria-busy", "true")
        finally:
            release.set()
        await expect(transcript.locator(".event").last).to_contain_text(replaced)
        await expect(transcript).not_to_have_attribute("aria-busy", "true")


@pytest.mark.asyncio(loop_scope="session")
async def test_history_warns_when_only_history_reads_fail(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    directory, texts = _host_records(tmp_path, "remote", 7, 3)
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    report = {"session": "remote", "at": 123, "text": "点検を完了しました"}
    (directory / "report-history.json").write_text(json.dumps([report]), encoding="utf-8")
    reason = {"lane_reason": {"text": "公開を先に進める", "at": 1, "lanes": []}}
    (directory / "judgment.json").write_text(json.dumps(reason), encoding="utf-8")
    failing = False

    async def places(*_args: object) -> tuple[RunningPlace, ...]:
        return _places("remote")

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"], "orchestrator_status": "動作中", "actions": {"スーパーバイザーの停止": False}}}
        if failing and op in {process_loop_remote.REPORTS, process_loop_remote.DIRECTIVES, process_loop_remote.TRANSCRIPT}:
            raise OSError("取得失敗")
        return process_loop_remote.payload(op, args, directory=directory)

    start = datetime.datetime(2026, 12, 30, 5, tzinfo=datetime.UTC)
    monkeypatch.setattr(process_loop_status, "clock", start.timestamp)
    monkeypatch.setattr(process_loop_remote, "running_places", places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    expect = playwright.async_api.expect
    async with _serve(app, browser) as (_context, page, port):
        await _open_log(page, port, start=start)
        await expect(page.locator("#process-loop-report")).to_contain_text("点検を完了しました")
        await expect(page.locator("#process-loop-lane-reason-list")).to_contain_text("公開を先に進める")
        await expect(page.locator("#process-loop-transcript")).to_contain_text(texts[-1])
        for failing in (True, False):
            for kind in ("loop-reports", "loop-directives", "loop-log"):
                store.request(kind, "remote")
            await page.clock.fast_forward(11_000)
            for tab, label in (("log", "ログ"), ("directives", "指示"), ("overview", "報告")):
                await page.locator(f"#process-loop-{tab}-button").press("Enter")
                notice = page.get_by_text(f"最新の{label}を取得できません。前回取得した内容です。")
                if failing:
                    await expect(notice).to_be_visible()
                else:
                    await expect(notice).to_be_hidden()
            await expect(page.locator("#process-loop-status-at")).to_be_hidden()
