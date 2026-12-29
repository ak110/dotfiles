import asyncio
import json
import os
import pathlib
import re
import typing

import playwright.async_api
import pytest

from agent_toolkit._atk.loop_state import drain
from agent_toolkit._atk.serve import process_loop_remote, retained
from agent_toolkit._atk.serve.browser_process_loop_hosts_test import (  # noqa: F401
    _host_records,
    _no_repository_counts,
    _open_log,
    _places,
)
from agent_toolkit._atk.serve.browser_process_loop_test import (
    _app,
    _assert_status_is_compact,
    _status_layout,
    _summary_value,
    _write_orchestrators,
)
from agent_toolkit._atk.serve.process_loop_remote import RunningPlace
from agent_toolkit._common import host_homes
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _browser_app,
    _browser_fixture,
    _hold_route,
    _serve,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]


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
        reason = {"lane_reason": {"text": f"{name}の段取り", "at": 1, "lanes": []}}
        (directory / "judgment.json").write_text(json.dumps(reason), encoding="utf-8")

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return _places(*hosts)

    failing = False

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if failing and host == "euryale" and op == process_loop_remote.TRANSCRIPT:
            raise OSError("取得失敗")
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
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    async with _serve(app, browser) as (_context, page, port):
        await page.clock.install()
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
        await page.locator("#process-loop-log-button").press("Enter")
        await expect(page.locator("#process-loop-transcript > .event")).to_have_count(len(hosts["euryale"][1]))
        notice = page.locator("#process-loop-log-state")
        failing = True
        store.request("loop-log", "euryale")
        await page.clock.fast_forward(11_000)
        await expect(notice).to_be_visible()

        async def round_trip(*, recover: bool) -> None:
            release = asyncio.Event()

            async def hold(route: playwright.async_api.Route) -> None:
                await release.wait()
                await route.continue_()

            await page.route("**/api/process-loop/**", hold)
            try:
                await places.select_option("stheno")
                await expect(_summary_value(page.locator("#process-loop-status"), "オーケストレーター")).to_have_text("待機中")
                await expect(page.locator("#process-loop-report")).to_have_text("sthenoの新しい報告")
                await page.locator("#process-loop-repositories-button").click()
                await expect(page.locator("#process-loop-repositories-body")).to_contain_text("stheno-repo")
                await page.locator("#process-loop-directives-button").click()
                await expect(page.locator("#process-loop-lane-reason-list")).to_contain_text("sthenoの段取り")
                await page.locator("#process-loop-log-button").click()
                await expect(page.locator("#process-loop-transcript > .event")).to_have_count(len(hosts["stheno"][1]))
                await page.locator("#process-loop-intervene-button").click()
                await expect(page.locator("#process-loop-drain-place")).to_have_text("stheno")
                await places.select_option("euryale")
                await expect(page.locator("#process-loop-drain-place")).to_have_text("euryale")
                await page.locator("#process-loop-log-button").click()
                await expect(page.locator("#process-loop-transcript > .event")).to_have_count(len(hosts["euryale"][1]))
                await expect(notice).to_be_visible(visible=not recover)
                if directory_name := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
                    await page.screenshot(path=pathlib.Path(directory_name) / f"process-loop-recovered-{recover}.png")
            finally:
                release.set()
                await page.unroute_all(behavior="wait")

        await round_trip(recover=False)
        failing = False
        store.request("loop-log", "euryale")
        await page.clock.fast_forward(11_000)
        await expect(notice).to_be_hidden()
        await round_trip(recover=True)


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
            await expect(page.locator("#process-loop-drain-place")).to_have_text("eco@circe")
        finally:
            release.set()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_leaving_a_place_still_being_read_keeps_the_reading_position_of_the_next(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=False)
    hosts = {"euryale": _host_records(tmp_path, "host-a", 7, 2), "stheno": _host_records(tmp_path, "host-b", 1, 40)}
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_a, **_k: tmp_path / "claude")
    being_read, answered = asyncio.Event(), asyncio.Event()

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return _places(*hosts)

    async def read(_context: object, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"]}}
        if op == process_loop_remote.TRANSCRIPT and host == "euryale":
            await being_read.wait()
        return process_loop_remote.payload(op, args, directory=hosts[host][0])

    async def hold(route: playwright.async_api.Route) -> None:
        await answered.wait()
        await route.continue_()

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    prepared, followed = asyncio.Event(), asyncio.Event()

    def finished(request: playwright.async_api.Request) -> None:
        if re.search(r"/transcript\?.*place=stheno", request.url):
            (followed if answered.is_set() else prepared).set()

    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        page.on("requestfinished", finished)
        try:
            await page.goto(f"http://127.0.0.1:{port}/process-loop?tab=log")
            async with asyncio.timeout(20):
                await prepared.wait()
            transcript = page.locator("#process-loop-transcript")
            await expect(transcript).to_have_text("euryaleの発話を読み込んでいます。")
            await page.route(re.compile(r"/api/process-loop/transcript\?.*place=stheno"), hold)
            await page.get_by_role("combobox", name="表示する場所").select_option("stheno")
            await expect(transcript.locator(".event")).to_have_count(40)
            scroller = page.locator("#process-loop-app")
            await scroller.evaluate("element => { element.scrollTop = 0; }")
            answered.set()
            async with asyncio.timeout(20):
                await followed.wait()
            await page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
            assert await scroller.evaluate("element => element.scrollTop") == 0
        finally:
            answered.set()
            being_read.set()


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
    places = [
        {"host": f"host-{index}", "place": f"aki@host-{index}", "name": f"aki@host-{index}", "answered": True}
        for index in range(count)
    ]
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


@pytest.mark.parametrize(
    ("hosts", "stopped"),
    [((), None), (("",), False), (("euryale",), False), (("euryale",), None)],
    ids=["none", "serve", "remote", "unknown"],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_fewer_than_two_places_show_the_stop_without_choosing_a_place(
    browser: playwright.async_api.Browser,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    hosts: tuple[str, ...],
    stopped: bool | None,
) -> None:
    _write_orchestrators(tmp_path, monkeypatch, running=hosts == ("",))
    directory, _texts = _host_records(tmp_path, "host-a", 7, 2)

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return _places(*hosts)

    async def read(_context: object, _host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op == process_loop_remote.STATUS:
            return {"status": {"at": args["at"], "actions": {"スーパーバイザーの停止": stopped}}}
        return process_loop_remote.payload(op, args, directory=directory)

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    monkeypatch.setattr(process_loop_remote, "read", read)
    expect = playwright.async_api.expect
    app = _app(tmp_path)
    store = retained.for_app(typing.cast(typing.Any, app))
    async with _serve(app, browser) as (_context, page, port):
        await store.samples["loop-host", ""].ready.wait()
        await page.goto(f"http://127.0.0.1:{port}/process-loop")
        state = ("未確認" if stopped is None else "稼働中") if hosts else "停止"
        await expect(_summary_value(page.locator("#process-loop-status"), "スーパーバイザー")).to_have_text(state)
        await expect(page.get_by_role("combobox", name="表示する場所")).to_have_count(0)
        await page.locator("#process-loop-intervene-button").click()
        await expect(page.locator("#process-loop-drain-button")).to_be_visible(visible=stopped is False)
        reason = "確かめられないため、停止できません" if hosts else "動いていません"
        unusable = page.locator("#process-loop-drain-unusable")
        await expect(unusable).to_contain_text("" if stopped is False else reason)
        await expect(unusable).to_be_visible(visible=stopped is not False)


@routed_responses
@pytest.mark.cpu_limit(3.0, reason="応答しない場所のログと、2つの幅の停止の確認ダイアログを描く")
@pytest.mark.asyncio(loop_scope="session")
async def test_a_silent_place_is_named_and_does_not_cover_the_confirmation(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts, _running = _two_places(tmp_path, monkeypatch)
    monkeypatch.setattr(drain, "published_here", lambda: ["github.com/example/a", "github.com/example/b"])
    answer = process_loop_remote.read

    async def read(context: typing.Any, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if op != process_loop_remote.STATUS:
            return await answer(context, host, op, args)
        status = {"at": args["at"], "windows": [{}], "actions": {"スーパーバイザーの停止": False}, "drain": None}
        return {"status": {**status, "publishes": drain.published_here()}}

    monkeypatch.setattr(process_loop_remote, "read", read)

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return RunningPlace("euryale", "user@euryale"), RunningPlace("stheno", "user@stheno", answered=False)

    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    expect = playwright.async_api.expect
    advice = "stheno.*電源とSSHの接続を確かめてください。"

    async def fail(route: playwright.async_api.Route) -> None:
        await route.fulfill(status=503, json={"error": "sthenoの発話を取得できません。"})

    async def shot(page: playwright.async_api.Page, name: str) -> None:
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / f"process-loop-silent-{name}.png")

    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        banner = page.locator("#update-status")
        transcript = page.locator("#process-loop-transcript")
        silent_log = re.compile(r"/api/process-loop/transcript\?.*place=stheno")
        await page.route(silent_log, fail)
        await page.goto(f"http://127.0.0.1:{port}/process-loop?tab=log&place=stheno")
        await expect(transcript).to_have_text("発話を取得できません。")
        await expect(banner).to_contain_text(re.compile(advice))
        await expect(banner).not_to_contain_text("atk serve")
        await shot(page, "log-1280")
        await page.set_viewport_size({"width": 320, "height": 640})
        choice = await measure(
            page.get_by_role("combobox", name="表示する場所"),
            """select => { const free = select.cloneNode(true); free.removeAttribute("id");
              free.style.cssText = "position: absolute; inline-size: max-content"; document.body.append(free);
              const needed = free.getBoundingClientRect().width; free.remove();
              return {needed, shown: select.getBoundingClientRect().width}; }""",
        )
        assert choice["shown"] >= choice["needed"] - 1, "応答しないことを示す文字が選択欄で切れた"
        await page.set_viewport_size({"width": 1280, "height": 800})
        await page.unroute(silent_log)
        await banner.get_by_role("button", name="再取得").click()
        await expect(transcript.locator(".event").last).to_contain_text(hosts["stheno"][1][-1])
        await expect(banner).to_be_hidden()

        silent_status = "**/api/process-loop/status?place=euryale"
        await page.route(silent_status, fail)
        await page.get_by_role("combobox", name="表示する場所").select_option("euryale")
        await expect(banner).to_contain_text(re.compile("euryaleの電源とSSHの接続を確かめてください。"))
        await expect(banner).not_to_contain_text("atk serve")
        await page.locator("#process-loop-intervene-button").click()
        dialog = page.locator("#process-loop-drain-dialog")
        for width, height in ((320, 640), (1280, 800)):
            await page.set_viewport_size({"width": width, "height": height})
            await page.locator("#process-loop-drain-button").click()
            await expect(dialog).to_be_visible()
            await expect(banner).to_be_visible()
            await expect(dialog.locator("#update-status")).to_have_count(0)
            warning = page.locator("#process-loop-drain-publisher")
            await expect(warning).to_be_in_viewport()
            await shot(page, f"confirm-{width}")
            await warning.scroll_into_view_if_needed()
            await expect(warning).to_be_in_viewport(ratio=0.99)
            await page.keyboard.press("Escape")
            await expect(dialog).to_be_hidden()
        await page.unroute_all(behavior="wait")


@routed_responses
@pytest.mark.cpu_limit(2.0, reason="状況を一度も取れない場所から、2回場所を切り替える")
@pytest.mark.asyncio(loop_scope="session")
async def test_another_place_can_be_chosen_before_the_first_status_is_read(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts, _running = _two_places(tmp_path, monkeypatch)
    answer = process_loop_remote.read

    async def read(context: typing.Any, host: str, op: str, args: dict[str, typing.Any]) -> dict[str, typing.Any]:
        if host == "stheno":
            raise ConnectionError("応答しない")
        return await answer(context, host, op, args)

    async def running_places(_context: object, _local_running: bool, _previous: object = ()) -> tuple[RunningPlace, ...]:
        return RunningPlace("euryale", "user@euryale"), RunningPlace("stheno", "user@stheno", answered=False)

    monkeypatch.setattr(process_loop_remote, "read", read)
    monkeypatch.setattr(process_loop_remote, "running_places", running_places)
    expect = playwright.async_api.expect
    async with _serve(_app(tmp_path), browser) as (_context, page, port):
        banner = page.locator("#update-status")
        places = page.get_by_role("combobox", name="表示する場所")
        unusable = page.locator("#process-loop-drain-unusable")
        release = asyncio.Event()

        async def hold(route: playwright.async_api.Route) -> None:
            await release.wait()
            await route.continue_()

        await page.route("**/api/process-loop/status?*", hold, times=1)
        try:
            await page.goto(f"http://127.0.0.1:{port}/process-loop?tab=intervene&place=stheno")
            await expect(unusable.get_by_role("progressbar")).to_be_visible()
        finally:
            release.set()
        await expect(banner).to_contain_text("sthenoの電源とSSHの接続を確かめてください。")
        await expect(unusable).to_have_text("process-loopの状況を取得できないため、停止できません。")
        await page.locator("#process-loop-log-button").click()
        await expect(places).to_have_value("stheno")
        await expect(page.locator("#process-loop-transcript")).to_have_text("発話を取得できません。")
        if directory := os.environ.get("ATK_SERVE_SCREENSHOT_DIR"):
            await page.screenshot(path=pathlib.Path(directory) / "process-loop-no-status.png")

        other_status = "**/api/process-loop/status?place=euryale"
        await page.route(other_status, lambda route: route.fulfill(status=503, json={"error": "取得できません"}))
        await places.select_option("euryale")
        await expect(banner).to_contain_text("euryaleへ切り替えられません。")
        await expect(places).to_have_value("stheno")
        await expect(page.locator("#process-loop-status")).not_to_contain_text("取得中")
        await page.unroute(other_status)

        await places.select_option("euryale")
        await expect(page.locator("#process-loop-transcript .event").last).to_contain_text(hosts["euryale"][1][-1])
        await expect(places).to_have_value("euryale")
        await expect(page).to_have_url(re.compile("place=euryale"))
        await expect(banner).to_be_hidden()
