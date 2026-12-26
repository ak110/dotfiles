import asyncio
import functools
import json
import os
import pathlib
import re
import shutil
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk.loop import host_status, message_box
from agent_toolkit._atk.serve import process_loop_remote, retained, wi_operations
from agent_toolkit._atk.serve.browser_process_loop_test import (
    _app,
    _assert_status_is_compact,
    _status_layout,
    _summary_value,
    _write_orchestrators,
)
from agent_toolkit._atk.serve.process_loop_remote import RunningPlace
from agent_toolkit._common import host_homes
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._testing.message_box_support import FakeBox
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _hold_route,
    _serve,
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


async def _open_log(page: playwright.async_api.Page, port: int) -> None:
    await page.clock.install()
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
        await _open_log(page, port)
        events = page.locator("#process-loop-transcript .event")
        notice = page.locator("#update-status")
        await expect(events.last).to_contain_text(hosts["host-a"][1][-1])
        await page.route(
            "**/api/process-loop/transcript?*before=*",
            lambda route: route.fulfill(status=400, json={"error": "古い発話を読めない"}),
        )
        await page.locator("#process-loop-app").evaluate("element => { element.scrollTop = 0; }")
        await expect(notice).to_contain_text("古い発話を読めない")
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
        state = json.loads((directory / "state.json").read_text(encoding="utf-8"))
        state["kept"] = [{"id": "msg-1-x-1", "text": f"{name}の指示", "at": 1}]
        (directory / "state.json").write_text(json.dumps(state), encoding="utf-8")
    reason = {"lane_reason": {"text": "aki@euryaleの段取り", "at": 1, "lanes": []}}
    (hosts["aki@euryale"][0] / "judgment.json").write_text(json.dumps(reason), encoding="utf-8")
    box = FakeBox()
    box.install(monkeypatch)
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
        await page.set_viewport_size({"width": width, "height": 800})
        release = asyncio.Event()

        async def fail_switch(route: playwright.async_api.Route) -> None:
            await release.wait()
            await route.fulfill(status=503)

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
            await expect(page.locator("#process-loop-kept-list")).to_contain_text(f"{name}の指示")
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
                "directives": "#process-loop-kept-list",
                "log": "#process-loop-transcript",
            }
            for tab, content in tabs.items():
                await page.locator(f"#process-loop-{tab}-button").click()
                await expect(page.locator(content)).to_be_hidden()
            await expect(page.locator("#process-loop-directives-button")).to_have_text("指示")
            await page.locator("#process-loop-intervene-button").click()
            await expect(page.locator("#process-loop-tell-destination")).to_have_text("伝言の送り先: 取得中…")
            tell = page.locator("#process-loop-tell-submit")
            await expect(tell).to_be_disabled()
            keep = page.locator("#process-loop-tell-keep")
            await keep.check()
            await expect(page.locator("#process-loop-tell-destination")).to_have_text(
                "伝言の送り先: 動いている全部の場所と、後から動かし始めた場所"
            )
            await page.locator("#process-loop-intervene-text").fill("切り替えを待つ間の全部の場所の指示")
            await tell.click()
            await expect(page.locator("#process-loop-intervene-result")).to_contain_text("msg-1-browser-1")
            await expect(keep).not_to_be_checked()
            await expect(tell).to_be_disabled()
            await expect(page.locator("#process-loop-tell-destination")).to_have_text("伝言の送り先: 取得中…")
            if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.screenshot(path=pathlib.Path(directory) / f"process-loop-place-switching-{width}.png")
            release.set()
            await expect(places).to_have_value("aki@euryale")
            await expect(page.locator("#update-status")).to_contain_text("sthenoへ切り替えられません。")
            await expect(page.locator("#process-loop-tell-destination")).to_have_text("伝言の送り先: aki@euryale")
            await expect(page.locator("#process-loop-tell-submit")).to_be_enabled()
            await page.route(status_url, functools.partial(_hold_route, started=started, release=held))
            await expect(page.locator("#process-loop-directives-button")).to_have_text("指示 (2)")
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
        destination = page.locator("#process-loop-tell-destination")
        await expect(destination).to_have_text("伝言の送り先: stheno")
        await page.locator("#process-loop-intervene-text").fill("この場所の依頼")
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / f"process-loop-places-tell-{width}.png")
        await page.locator("#process-loop-tell-submit").click()
        await expect(page.locator("#process-loop-intervene-result")).to_contain_text("未配達（宛先: stheno）")
        await page.locator("#process-loop-tell-keep").check()
        await expect(destination).to_have_text("伝言の送り先: 動いている全部の場所と、後から動かし始めた場所")
        await page.locator("#process-loop-intervene-text").fill("全部の場所の指示")
        await page.locator("#process-loop-tell-submit").click()
        await expect(page.locator("#process-loop-intervene-result")).to_contain_text("msg-3-browser-1")
        assert [record.get("to") for record in box.posted] == [None, "ms@STHENO", None]

        running.pop()
        store.request("loop-host")
        await expect(places).to_be_hidden(timeout=30_000)
        await expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(hosts["aki@euryale"][1][-1])


@routed_responses
@pytest.mark.cpu_limit(1.0, reason="2か所の発話・報告・指示・件数を描画し、場所を切り替える")
@pytest.mark.asyncio(loop_scope="session")
async def test_switching_places_shows_prepared_content_without_waiting(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {"euryale": _host_records(tmp_path, "host-a", 7, 2), "stheno": _host_records(tmp_path, "host-b", 1, 3)}
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")

    def write(name: str, text: str) -> None:
        report = [{"session": name, "at": 123, "text": f"{name}の{text}"}]
        (hosts[name][0] / "report-history.json").write_text(json.dumps(report), encoding="utf-8")

    for name, (directory, _) in hosts.items():
        write(name, "報告")
        state = json.loads((directory / "state.json").read_text(encoding="utf-8"))
        state["kept"] = [{"id": "msg-1-x-1", "text": f"{name}の指示", "at": 1}]
        (directory / "state.json").write_text(json.dumps(state), encoding="utf-8")

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return _places(*hosts)

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            display = {"euryale": "動作中", "stheno": "待機中"}[host]
            return {"status": {"at": args["at"], "orchestrator_status": display, "actions": {"スーパーバイザーの停止": False}}}
        if op == process_loop_remote.REPOSITORIES:
            counts = {"unstarted": 1, "waiting": 0, "processing": 0}
            row = {"name": host, "repo": f"example.test/{host}-repo", "branch": None, "short_name": None}
            return {"repositories": [{**row, "summary": "", "counts": counts, "lanes": None}]}
        return process_loop_remote.payload(op, args, directory=hosts[host][0])

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    release = asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        await release.wait()
        await route.continue_()

    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    async with _serve(app, browser) as (_context, page, port):
        consumed: set[str] = set()
        page.on("requestfinished", lambda request: consumed.add(request.url.split("/api/process-loop/")[-1]))
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        places = page.get_by_role("combobox", name="表示する場所")
        await expect(places).to_have_value("euryale")
        await expect(page.locator("#process-loop-repositories-body")).to_contain_text("euryale-repo")
        kinds = ("status", "reports", "directives", "repositories")
        prepared = {*(f"{kind}?place=stheno" for kind in kinds), "transcript?limit=200&place=stheno"}
        async with asyncio.timeout(20):
            while not prepared <= consumed:
                await asyncio.sleep(0.05)
        write("stheno", "新しい報告")
        async with page.expect_request_finished(lambda request: request.url.endswith("/reports?place=stheno")):
            store.request("loop-reports", "stheno")
        await page.route("**/api/process-loop/**", hold)
        try:
            await places.select_option("stheno")
            await expect(_summary_value(page.locator("#process-loop-status"), "オーケストレーター")).to_have_text("待機中")
            await expect(page.locator("#process-loop-report")).to_have_text("sthenoの新しい報告")
            await page.locator("#process-loop-repositories-button").click()
            await expect(page.locator("#process-loop-repositories-body")).to_contain_text("stheno-repo")
            await page.locator("#process-loop-directives-button").click()
            await expect(page.locator("#process-loop-kept-list")).to_contain_text("sthenoの指示")
            await page.locator("#process-loop-log-button").click()
            await expect(page.locator("#process-loop-transcript > .event")).to_have_count(len(hosts["stheno"][1]))
            await page.locator("#process-loop-intervene-button").click()
            await expect(page.locator("#process-loop-tell-destination")).to_have_text("伝言の送り先: stheno")
            await places.select_option("euryale")
            await expect(page.locator("#process-loop-tell-destination")).to_have_text("伝言の送り先: euryale")
            await page.locator("#process-loop-log-button").click()
            await expect(page.locator("#process-loop-transcript > .event")).to_have_count(len(hosts["euryale"][1]))
        finally:
            release.set()


def _two_places(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, tuple[pathlib.Path, list[str]]], list[str]]:
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {"euryale": _host_records(tmp_path, "host-a", 7, 2), "stheno": _host_records(tmp_path, "host-b", 1, 3)}
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    running = list(hosts)

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return _places(*running)

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"]}}
        return process_loop_remote.payload(op, args, directory=hosts[host][0])

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    return hosts, running


@pytest.mark.cpu_limit(2.0, reason="2か所の表示を、再読み込み・別のタブ・戻る操作で続けて確かめる")
@pytest.mark.asyncio(loop_scope="session")
async def test_the_chosen_place_survives_reload_new_tab_and_back(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts, running = _two_places(tmp_path, monkeypatch)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))

    async def shows(page: playwright.async_api.Page, name: str) -> None:
        await expect(page.get_by_role("combobox", name="表示する場所")).to_have_value(name)
        await expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(hosts[name][1][-1])

    async def reread_places(page: playwright.async_api.Page) -> None:
        await store.reread("loop-host", "")
        await page.evaluate(
            "document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'loop-status', host: ''}}))"
        )

    async with _serve(app, browser) as (context, page, port):
        base = f"http://127.0.0.1:{port}"
        initial = f"{base}/process-loop?tab=log"
        await page.goto(initial)
        await shows(page, "euryale")
        await expect(page).to_have_url(initial)
        navigation = page.locator(".app-nav:visible")
        await navigation.get_by_role("link", name="ワークアイテム", exact=True).click()
        await navigation.get_by_role("link", name="process-loop", exact=True).click()
        await page.get_by_role("combobox", name="表示する場所").select_option("stheno")
        await shows(page, "stheno")
        chosen = f"{initial}&place=stheno"
        await expect(page).to_have_url(chosen)

        await page.reload()
        await shows(page, "stheno")
        other = await context.new_page()
        await other.goto(chosen)
        await shows(other, "stheno")
        await other.close()

        await navigation.get_by_role("link", name="設定", exact=True).click()
        await page.go_back()
        await expect(page).to_have_url(chosen)
        await shows(page, "stheno")
        await page.go_back()
        await page.go_back()
        await expect(page).to_have_url(re.compile(r"/process-loop\?tab=log"))
        await shows(page, "euryale")
        await page.go_forward()
        await page.go_forward()
        await shows(page, "stheno")

        running.remove("stheno")
        await reread_places(page)
        await expect(page.get_by_role("combobox", name="表示する場所")).to_be_hidden(timeout=30_000)
        await expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(hosts["euryale"][1][-1])
        await expect(page).to_have_url(chosen)

        running.append("stheno")
        await reread_places(page)
        await expect(page.get_by_role("combobox", name="表示する場所")).to_have_value("stheno", timeout=30_000)
        await shows(page, "stheno")


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="別の画面の再読み込みの直後に戻り、先に始めた取得の応答を後から届ける")
@pytest.mark.asyncio(loop_scope="session")
async def test_an_earlier_answer_does_not_replace_the_place_restored_by_going_back(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts, _running = _two_places(tmp_path, monkeypatch)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        chosen = f"http://127.0.0.1:{port}/process-loop?place=stheno"
        await page.goto(chosen)
        place = page.get_by_role("combobox", name="表示する場所")
        await expect(place).to_have_value("stheno")
        await page.locator(".app-nav:visible").get_by_role("link", name="設定", exact=True).click()
        started, release = asyncio.Event(), asyncio.Event()

        async def hold(route: playwright.async_api.Route) -> None:
            started.set()
            await release.wait()
            await route.continue_()

        await page.route("**/api/process-loop/status", hold)
        try:
            await page.reload()
            await started.wait()
            await page.go_back()
            await expect(page).to_have_url(chosen)
            async with page.expect_response("**/api/process-loop/status"):
                release.set()
        finally:
            release.set()
        await expect(place).to_have_value("stheno")
        await expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(hosts["stheno"][1][-1])
        await expect(page).to_have_url(chosen)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_the_failure_notice_disappears_after_recovery_without_new_utterances(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = _write_orchestrators(tmp_path, monkeypatch, running=True)
    expect = playwright.async_api.expect
    failing = True

    async def fail(route: playwright.async_api.Route) -> None:
        if failing and "after=" in route.request.url:
            await route.fulfill(status=503, json={"error": "発話を読めません"})
        else:
            await route.continue_()

    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.route("**/api/process-loop/transcript?**", fail)
        await _open_log(page, port)
        await expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(expected[-1])
        notice = page.locator("#update-status")
        async with page.expect_response(lambda response: response.status == 503):
            await page.clock.fast_forward(11_000)
        await expect(notice).to_contain_text("発話を読めません")
        failing = False
        async with page.expect_response(lambda response: "after=" in response.url and response.ok):
            await page.clock.fast_forward(11_000)
        await expect(notice).not_to_contain_text("発話を読めません")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_the_reading_notice_names_the_place_as_its_option_does(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    directory, texts = _host_records(tmp_path, "host-a", 7, 2)
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return RunningPlace("ms@stheno", "ms@STHENO"), RunningPlace("", "eco@circe")

    async def read(_context: object, _host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"]}}
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    release = asyncio.Event()

    async def hold(route: playwright.async_api.Route) -> None:
        await release.wait()
        await route.continue_()

    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.route(re.compile(r"/api/process-loop/transcript\?.*place=$"), hold)
        try:
            await page.goto(f"http://127.0.0.1:{port}/process-loop")
            await page.locator("#process-loop-log-button").click()
            transcript = page.locator("#process-loop-transcript")
            places = page.get_by_role("combobox", name="表示する場所")
            await expect(transcript.locator(".event").last).to_contain_text(texts[-1])
            await places.select_option("eco@circe")
            await expect(transcript).to_have_text("eco@circeの発話を読み込んでいます。")
            await page.locator("#process-loop-intervene-button").click()
            await expect(page.locator("#process-loop-tell-destination")).to_have_text("伝言の送り先: eco@circe")
        finally:
            release.set()


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.asyncio(loop_scope="session")
async def test_the_place_choice_shares_the_row_of_the_status(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    directory, texts = _host_records(tmp_path, "host-a", 7, 2)
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    places = (RunningPlace("aki@euryale", "aki@euryale"), RunningPlace("stheno", "ms@STHENO", answered=False))[:count]

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return places

    async def read(_context: object, _host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            actions = {"スーパーバイザーの停止": False}
            return {"status": {"at": args["at"], "orchestrator_status": "停止", "actions": actions}}
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        await playwright.async_api.expect(page.locator("#process-loop-transcript > .event").last).to_contain_text(texts[-1])
        layouts = {}
        for width in (320, 390, 1280):
            await page.set_viewport_size({"width": width, "height": 800})
            layouts[width] = await _status_layout(page)
            if directory_name := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                await page.screenshot(path=pathlib.Path(directory_name) / f"process-loop-{count}-places-{width}.png")
        for layout in layouts.values():
            assert (layout["place"] is not None) == (count > 1), layout
            assert [item["text"].split() for item in layout["items"]] == [["オーケストレーター", "停止"]], layout
            _assert_status_is_compact(layout)
        wide = layouts[1280]
        row = [box for box in (wide["place"], wide["tabs"], *wide["items"]) if box]
        assert max(box["top"] for box in row) < min(box["bottom"] for box in row), wide


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="6つの幅で、正常・停止・終了待ち・古い集計の状況欄を描き直して位置を比べる")
@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.asyncio(loop_scope="session")
async def test_status_changes_keep_the_tabs_in_place_and_show_the_whole_text(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=True)
    changes: dict[str, typing.Any] = {}
    places = [{"host": f"host-{index}", "place": f"aki@host-{index}", "name": f"aki@host-{index}"} for index in range(count)]
    drain = {"workers": 3, "waiting": [f"レーンlane-0{index}の仕上げとレビューの受領" for index in range(5)]}

    async def status(route: playwright.async_api.Route) -> None:
        response = await route.fetch()
        base = {"actions": {"スーパーバイザーの停止": False}, "orchestrator_status": "動作中", "drain": None}
        await route.fulfill(json={**await response.json(), **base, "places": places, "host": "host-0", **changes})

    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        await page.route("**/api/process-loop/status*", status)
        summary = page.locator("#process-loop-status-summary")

        async def show(text: str, **values: typing.Any) -> dict[str, typing.Any]:
            changes.clear()
            changes.update(values)
            await page.evaluate("document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'loop-status'}}))")
            await playwright.async_api.expect(summary).to_contain_text(text)
            if "drain" not in values:
                await playwright.async_api.expect(summary).not_to_contain_text("残りの担当")
            return await _status_layout(page)

        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        for width in (1280, 768, 600, 480, 390, 320):
            await page.set_viewport_size({"width": width, "height": 800})
            normal = await show("オーケストレーター動作中")
            assert normal["items"] == [] and (normal["place"] is not None) == (count > 1), normal
            if count == 1:
                assert abs(normal["tabs"]["left"] - normal["content"]["left"]) <= 1, (width, normal)
                assert abs(normal["tabs"]["top"] - normal["content"]["top"]) <= 1, (width, normal)
            stopped = await show("オーケストレーター停止", actions={"スーパーバイザーの停止": True}, orchestrator_status="停止")
            assert [item["text"].split() for item in stopped["items"]] == [["スーパーバイザー", "停止"]], stopped
            _assert_status_is_compact(stopped)
            assert (stopped["tabs"]["left"], stopped["tabs"]["top"]) == (normal["tabs"]["left"], normal["tabs"]["top"]), width
            if count > 1:
                assert stopped["appTop"] == normal["appTop"], (width, stopped, normal)
            waiting = await show("残りの担当 3件・理由 5件", drain=drain)
            assert len(waiting["items"]) == 1, waiting
            _assert_status_is_compact(waiting)
        await page.unroute_all(behavior="wait")


@pytest.mark.parametrize("hosts", [(), ("",), ("euryale",)], ids=["none", "serve", "remote"])
@pytest.mark.asyncio(loop_scope="session")
async def test_fewer_than_two_places_keep_the_message_form_without_places(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, hosts: tuple[str, ...]
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=hosts == ("",))
    directory, _texts = _host_records(tmp_path, "host-a", 7, 2)
    box = FakeBox()
    box.install(monkeypatch)

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return _places(*hosts)

    async def read(_context: object, _host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"], "actions": {"スーパーバイザーの停止": False}}}
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    async with _serve(app, browser) as (_context, page, port):
        await store.samples["loop-host", ""].ready.wait()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        state = "稼働中" if hosts else "停止"
        await expect(_summary_value(page.locator("#process-loop-status"), "スーパーバイザー")).to_have_text(state)
        await expect(page.get_by_role("combobox", name="表示する場所")).to_have_count(0)
        await page.locator("#process-loop-intervene-button").click()
        destination = page.locator("#process-loop-tell-destination")
        result = page.locator("#process-loop-intervene-result")
        for number, keep in enumerate((False, True), start=1):
            await page.locator("#process-loop-tell-keep").set_checked(keep)
            await expect(destination).to_be_hidden()
            await expect(destination).to_have_text("")
            await page.locator("#process-loop-intervene-text").fill("依頼")
            await page.locator("#process-loop-tell-submit").click()
            release = f"解除: atk wi process-loop tell --release msg-{number}-browser-1" if keep else ""
            await expect(result).to_have_text(f"伝言msg-{number}-browser-1を送りました。状態: 未配達。{release} 配達を確認")
        assert all("to" not in record for record in box.posted)
        box.mark = message_box.Mark(message_box.DELIVERED, "supervisor-1", host="euryale", user="aki", at=1_796_562_000)
        await result.get_by_role("button", name="配達を確認").click()
        await expect(result).to_contain_text("配達の印あり（euryaleのスーパーバイザー、")
