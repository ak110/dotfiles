import asyncio
import json

import playwright.async_api
import pytest
import quart

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.serve import assets, retained
from agent_toolkit._atk.serve.browser_read_turns_test import _FILENAME, _app
from agent_toolkit._testing.serve_browser_harness_support import _write_session_records
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import _serve, _wait_async_condition, browser_timing_records
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _entry_path

pytestmark = [pytest.mark.browser]

_expect = playwright.async_api.expect

KEPT = """async paths => {
    const cache = await caches.open("atk-kept:/");
    const kept = new Set((await cache.keys()).map(request => new URL(request.url).pathname));
    return paths.every(path => kept.has(path));
}"""
_CONTENTS = {
    "": ("#entry-list [data-key]", "/api/entries"),
    "plans": ("#files [data-key]", "/api/review-records/files"),
    "process-loop": ("#process-loop-report-state", "/api/process-loop/reports"),
    "agents": ("#agents-hosts .empty-state", "/api/agents/list"),
    "sessions": ("#sessions [data-key]", "/api/sessions/list"),
    "usage": ("#usage-content .empty-state", "/api/usage"),
}
_UNLOADED = "() => window.beforeReload === undefined"


class _Answers:
    def __init__(self, app: quart.Quart) -> None:
        self.arriving = asyncio.Event()
        self.arriving.set()

        @app.before_request
        async def hold() -> None:
            await self.arriving.wait()


async def _reload(page: playwright.async_api.Page) -> None:
    await page.evaluate("window.beforeReload = true; setTimeout(() => location.reload())")
    await page.wait_for_function(_UNLOADED)


@pytest.mark.cpu_limit(3.0, reason="設定以外の6つの画面を、応答を止めて読み直し、前回の内容と記録を確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_every_screen_shows_its_last_content_before_any_answer(browser, tmp_path, monkeypatch):
    _write_session_records(tmp_path)
    app = _app(tmp_path, monkeypatch)
    (tmp_path / "plans" / "plan.md").write_text("# 計画\n", encoding="utf-8")
    answers = _Answers(app)
    async with _serve(app, browser) as (_, page, port):
        # 画面が書いている最中にタブを閉じると、Chromiumの保存領域がブラウザー全体で応答しなくなる。
        # pyfltr: allow-comment(外部制約)
        await page.add_init_script("Cache.prototype.put = () => { throw new Error('画面から控えを書いた'); };")
        try:
            for screen, (content, path) in _CONTENTS.items():
                await page.goto(f"http://127.0.0.1:{port}/{screen}")
                await _expect(page.locator(content).first).to_be_visible()
                await _wait_async_condition(page, KEPT, ["/api/shell", path])
                answers.arriving.clear()
                await _reload(page)
                await _expect(page.locator(content).first).to_be_visible()
                if not screen:
                    entry = _entry_path(tmp_path, _FILENAME)
                    entry.write_text(
                        entry.read_text(encoding="utf-8").replace("表示する項目", "間に変わった項目"), encoding="utf-8"
                    )
                    await _expect(page.get_by_text("表示する項目")).to_be_visible()
                answers.arriving.set()
                if not screen:
                    await _expect(page.get_by_text("間に変わった項目")).to_be_visible()
        finally:
            answers.arriving.set()
        await page.goto("about:blank")
        log = tmp_path / "state" / "serve" / "timings.jsonl"
        while not (opened := [item for item in browser_timing_records(log) if item["operation"] == "open-kept"]):
            await asyncio.sleep(0.05)
        assert opened[0]["narrow"] is False and opened[0]["total_ms"] > 0


@pytest.mark.asyncio(loop_scope="session")
async def test_page_opens_while_the_kept_storage_does_not_answer(browser, tmp_path, monkeypatch):
    async with _serve(_app(tmp_path, monkeypatch), browser) as (context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/")
        await _wait_async_condition(page, KEPT, ["/api/shell", "/api/entries"])
        (worker,) = context.service_workers
        stop = """const wait = setTimeout;
            globalThis.setTimeout = (run, ms, ...values) => wait(run, ms === 2000 ? 0 : ms, ...values);
            for (const name of ["match", "delete"]) CacheStorage.prototype[name] = () => new Promise(() => {});"""
        await worker.evaluate(f"() => {{ {stop} }}")
        await page.add_init_script(stop)
        await _reload(page)
        await _expect(page.get_by_text("表示する項目")).to_be_visible()
        await page.evaluate("""async () => {
            await (await import("/static/kept_reads.js")).forgetKept();
        }""")


@pytest.mark.asyncio(loop_scope="session")
async def test_new_assets_arrive_behind_the_last_content(browser, tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    answers = _Answers(app)
    async with _serve(app, browser) as (_, page, port):
        try:
            await page.goto(f"http://127.0.0.1:{port}/")
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
            await _wait_async_condition(page, KEPT, ["/api/shell", "/api/entries"])
            monkeypatch.setattr(assets, "ASSET_VERSION", "newer")
            monkeypatch.setitem(assets.SCRIPTS, "shell.js", assets.SCRIPTS["shell.js"] + "\nwindow.newerAssets = true;\n")
            answers.arriving.clear()
            await _reload(page)
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
            assert await page.evaluate("window.newerAssets === undefined")
            await page.get_by_role("button", name="新規追加").click()
            dialog = page.get_by_role("dialog", name="新規追加")
            await dialog.locator("#create-content").fill("書きかけの本文")
            answers.arriving.set()
            await _wait_async_condition(
                page,
                """async () => (await (await (await caches.open("atk-kept:/")).match("/api/shell")).json())
                    .bootstrap.assets === "newer" """,
            )
            await page.evaluate("fetch('/api/branches').then(response => response.text())")
            assert await page.evaluate("window.newerAssets === undefined")
            answers.arriving.clear()
            # 書きかけが消えた画面は、先に届いた更新の知らせでもすぐに読み直す。分けて操作すると、次の操作の前に画面が替わりうる。
            # pyfltr: allow-comment(判断の理由)
            await dialog.locator("#create-content").evaluate("""field => {
                field.value = "";
                field.dispatchEvent(new Event("input", {bubbles: true}));
                setTimeout(() => document.dispatchEvent(new Event("visibilitychange")));
            }""")
            await page.wait_for_function("() => window.newerAssets === true")
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
        finally:
            answers.arriving.set()
        await _expect(page.locator("#connection-status")).to_have_attribute("data-connected", "true")
        await page.evaluate("window.settled = true")
        await page.evaluate("fetch('/api/branches').then(response => response.text())")
        assert await page.evaluate("window.settled === true")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_retrying_the_host_list_does_not_repeat_the_kept_hosts(browser, tmp_path, monkeypatch):
    answered = True

    async def hosts(route: playwright.async_api.Route) -> None:
        if answered:
            await route.fulfill(json={"local": "serve", "remote": ["other"]})
        else:
            await route.fulfill(status=500, json={"error": "失敗"})

    async with _serve(_app(tmp_path, monkeypatch), browser) as (_, page, port):
        await page.route("**/api/agents/hosts", hosts)
        await page.route("**/api/agents/list?host=*", lambda route: route.fulfill(json={"roots": []}))
        other = page.locator("#agents-hosts").get_by_role("heading", name="other")
        await page.goto(f"http://127.0.0.1:{port}/agents")
        await _expect(other).to_have_count(1)
        await _wait_async_condition(page, KEPT, ["/api/shell", "/api/agents/hosts"])
        answered = False
        await _reload(page)
        await _expect(page.locator("#agents-hosts > .loading-state")).to_have_count(0)
        await _expect(page.get_by_text("表示は最新でないことがあります")).to_be_visible()
        await _expect(other).to_have_count(1)
        answered = True
        async with page.expect_response("**/api/agents/hosts") as retried:
            await page.get_by_role("button", name="再取得").click()
        assert (await retried.value).ok
        await _expect(page.get_by_role("button", name="再取得")).to_have_count(0)
        await _expect(other).to_have_count(1)


@pytest.mark.asyncio(loop_scope="session")
async def test_content_kept_before_another_tabs_logout_notice_arrives_is_removed(browser, tmp_path, monkeypatch):
    async with _serve(_app(tmp_path, monkeypatch), browser) as (_, page, port):
        await page.goto(f"http://127.0.0.1:{port}/")
        await _wait_async_condition(page, KEPT, ["/api/shell", "/api/entries"])
        await page.evaluate("new BroadcastChannel('atk-kept-forget').postMessage('atk-kept:/')")
        await _wait_async_condition(page, "async () => (await caches.keys()).length === 0", None)
        await page.evaluate(
            """async () => {
                const {active} = await navigator.serviceWorker.ready;
                const keep = (path, at) => active.postMessage(
                    {type: "atk-keep", entries: [{key: new URL(path, location.href).href, body: "{}", at}]});
                keep("/api/entries", Date.now() - 60_000);
                keep("/api/usage", Date.now() + 60_000);
            }"""
        )
        await _wait_async_condition(page, KEPT, ["/api/usage"])
        assert not await page.evaluate(KEPT, ["/api/entries"])


@pytest.mark.cpu_limit(2.0, reason="セッションとレビューの記録の詳細を、応答を止めて読み直す。")
@pytest.mark.asyncio(loop_scope="session")
async def test_opened_detail_shows_its_last_content_before_any_answer(browser, tmp_path, monkeypatch):
    _write_session_records(tmp_path)
    app = _app(tmp_path, monkeypatch)
    (tmp_path / "plans" / "plan.md").write_text("# 計画の本文\n", encoding="utf-8")
    answers = _Answers(app)
    async with _serve(app, browser) as (_, page, port):
        await page.set_viewport_size({"width": 390, "height": 844})
        try:
            for screen, item, content, path in (
                ("plans", "#files [data-key]", "#preview h1", "/api/review-records/file"),
                ("sessions", "#sessions [data-key]", "#detail .event", "/api/sessions/detail"),
            ):
                await page.goto(f"http://127.0.0.1:{port}/{screen}")
                await page.locator(item).first.click()
                await _expect(page.locator(content).first).to_be_visible()
                await _wait_async_condition(page, KEPT, ["/api/shell", path])
                answers.arriving.clear()
                await _reload(page)
                await _expect(page.locator(content).first).to_be_visible()
                answers.arriving.set()
                await _expect(page.locator("#detail + .loading-state, #preview[aria-busy=true]")).to_have_count(0)
                await _expect(page.locator(content).first).to_be_visible()
        finally:
            answers.arriving.set()


@pytest.mark.parametrize(("screen", "path"), [("agents", "/api/agents/list"), ("process-loop", "/api/process-loop/status")])
@pytest.mark.asyncio(loop_scope="session")
async def test_returning_reads_the_screen_again_without_waiting_for_the_interval(browser, tmp_path, monkeypatch, screen, path):
    app = _app(tmp_path, monkeypatch)
    read: list[str] = []

    @app.before_request
    async def count() -> None:
        read.append(quart.request.path)

    async with _serve(app, browser) as (_, page, port):
        await page.clock.install()
        await page.goto(f"http://127.0.0.1:{port}/{screen}")
        await _expect(page.locator(_CONTENTS[screen][0]).first).to_be_visible()
        # 定期の取得が動かないように、時計を止める。 pyfltr: allow-comment(判断の理由)
        await page.clock.pause_at(await page.evaluate("Date.now() + 20_000"))
        await page.wait_for_load_state("networkidle")
        read.clear()
        for state in ("hidden", "visible"):
            await page.evaluate(
                """state => {
                    Object.defineProperty(document, "visibilityState", {configurable: true, get: () => state});
                    Object.defineProperty(document, "hidden", {configurable: true, get: () => state === "hidden"});
                    document.dispatchEvent(new Event("visibilitychange", {bubbles: true}));
                }""",
                state,
            )
        while path not in read:
            await asyncio.sleep(0.05)


@routed_responses
@pytest.mark.cpu_limit(1.5, reason="再取得の失敗と回復を続けて、読み位置が残ることを実サーバーとブラウザーで確かめる。")
@pytest.mark.asyncio(loop_scope="session")
async def test_failed_retries_keep_the_reading_position_in_the_last_content(browser, tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    (tmp_path / "plans" / "plan.md").write_text("段落\n\n" * 200, encoding="utf-8")
    answered = True

    async def preview(route: playwright.async_api.Route) -> None:
        if answered:
            await route.continue_()
        else:
            await route.fulfill(status=503, json={"error": "失敗"})

    async with _serve(app, browser) as (_, page, port):
        await page.route("**/api/review-records/file?*", preview)
        await page.goto(f"http://127.0.0.1:{port}/plans")
        await page.locator("#files [data-key]").first.click()
        await _wait_async_condition(page, KEPT, ["/api/shell", "/api/review-records/file"])
        answered = False
        await _reload(page)
        await _expect(page.locator("#preview p")).to_have_count(200)
        reading = page.locator("#plans-app main")
        await _expect(reading.get_by_text("段落", exact=True).last).to_be_visible()
        await reading.evaluate("element => { element.scrollTop = 1500; }")
        assert await measure(reading, "element => element.scrollTop") == 1500
        failure = page.locator("#update-status")
        await _expect(failure).to_contain_text("表示は最新でないことがあります")
        async with page.expect_response("**/api/review-records/file?*") as retried:
            await page.get_by_role("button", name="再取得").click()
        assert (await retried.value).status == 503
        await _expect(page.get_by_role("button", name="再取得")).not_to_have_attribute("aria-busy", "true", timeout=15_000)
        await _expect(failure).to_contain_text("表示は最新でないことがあります")
        answered = True
        await page.get_by_role("button", name="再取得").click()
        await _expect(page.get_by_role("button", name="再取得")).to_have_count(0)
        assert await measure(reading, "element => element.scrollTop") == 1500


@pytest.mark.asyncio(loop_scope="session")
async def test_failure_of_update_notices_tells_that_the_last_content_may_be_old(browser, tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    answers = _Answers(app)
    async with _serve(app, browser) as (_, page, port):
        try:
            await page.goto(f"http://127.0.0.1:{port}/")
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
            await _wait_async_condition(page, KEPT, ["/api/shell", "/api/entries"])
            answers.arriving.clear()
            await _reload(page)
            await _expect(page.get_by_text("表示する項目")).to_be_visible()
            await page.evaluate(
                """async () => (await import("/static/read_status.js"))
                    .setUpdateError("wi", "sse", "更新情報を取得できません。", () => {})"""
            )
            await _expect(page.locator("#update-status")).to_contain_text("表示は最新でないことがあります")
        finally:
            answers.arriving.set()


@pytest.mark.asyncio(loop_scope="session")
async def test_changed_hosts_do_not_reload_the_whole_page(browser, tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    async with _serve(app, browser) as (_, page, port):
        await page.goto(f"http://127.0.0.1:{port}/settings")
        row = page.locator('[data-setting="codex_payg_weekly_budget_usd"]')
        await row.locator("summary").wait_for()
        await _wait_async_condition(page, KEPT, ["/api/shell"])
        await page.add_init_script(
            """navigator.serviceWorker.addEventListener("message", ({data}) => {
                if (data?.type === "atk-shell") window.latestHosts = data.bootstrap?.remote_hosts;
            });"""
        )
        config_settings.save_config({**config_settings.load_config(), "remote_hosts": json.dumps(["peer"])})
        await retained.for_app(app).reread("local-settings", "")
        await _reload(page)
        await page.evaluate("window.opened = true")
        await row.locator("summary").click()
        await _expect(row).to_have_attribute("open", "")
        await page.evaluate("async () => (await navigator.serviceWorker.ready).active.postMessage({type: 'atk-shell-refresh'})")
        await page.wait_for_function("window.latestHosts?.includes('peer')")
        await page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        assert await page.evaluate("window.opened")
        await _expect(row).to_have_attribute("open", "")


@pytest.mark.parametrize(("tool", "search"), [(False, False), (True, False), (True, True)])
@pytest.mark.asyncio(loop_scope="session")
async def test_new_link_in_kept_session(browser, tmp_path, monkeypatch, tool, search):
    _write_session_records(tmp_path)
    app = _app(tmp_path, monkeypatch)
    answers = _Answers(app)
    latest = False

    @app.after_request
    async def append_events(response):
        if quart.request.path == "/api/sessions/detail":
            data = await response.get_json()
            events: list[dict[str, object]] = [
                {"kind": "user", "text": f"質問 {i}", "line": i, "ordinal": 0} for i in range(1, 62 if latest else 3)
            ]
            if latest and tool:
                events.insert(31, {"kind": "tool_call", "name": "Read", "detail": {"input": "対象"}, "line": 31, "ordinal": 1})
            data["events"] = events
            data["conversation"] = [dict(index=i, text=e["text"]) for i, e in enumerate(events) if "text" in e]
            response.set_data(json.dumps(data))
        return response

    async with _serve(app, browser) as (_, page, port):
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.goto(f"http://127.0.0.1:{port}/sessions")
        await page.locator("#sessions a.session-item").first.press("Enter")
        await _expect(page.locator("#detail .event")).to_have_count(2)
        await _wait_async_condition(page, KEPT, ["/api/shell", "/api/sessions/detail"])
        latest = True
        answers.arriving.clear()
        try:
            await page.evaluate(
                "query => history.replaceState(null, '', location.href + query)", "&line=31&ordinal=1" if tool else "&line=31"
            )
            await _reload(page)
            await _expect(page.locator("#detail .event")).to_have_count(2)
            if search:
                await page.get_by_label("記録内検索").fill("質問 1")
                await _expect(page.locator("#detail .event-search-match")).to_be_in_viewport()
        finally:
            answers.arriving.set()
        await _expect(page.locator("#detail .event").nth(50)).to_be_attached()
        if search:
            await _expect(page.locator("#session-conversation")).to_be_checked()
            await _expect(page.get_by_label("記録内検索")).to_be_focused()
            await _expect(page.locator("#detail .event-search-match")).to_be_in_viewport()
            return
        await _expect(page.locator("#session-conversation")).to_be_checked(checked=not tool)
        target = page.locator("#detail .kind-tool_call[open]" if tool else "#detail [data-event-index='30']")
        await _expect(target).to_be_in_viewport()
        await _expect(target.locator(":scope > summary")).to_be_focused()
        assert await measure(
            target,
            "e => e.getBoundingClientRect().top >= document.querySelector('#session-reading').getBoundingClientRect().bottom",
        )
