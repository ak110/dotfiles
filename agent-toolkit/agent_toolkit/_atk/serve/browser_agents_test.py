import asyncio
import datetime
import json
import os
import pathlib
import re
import threading

import playwright.async_api
import pytest

from agent_toolkit import atk
from agent_toolkit._atk.serve import retained, sessions_local, sessions_remote
from agent_toolkit._atk.ssh import remote
from agent_toolkit._common import session_activity, session_layout, session_registry, state_paths
from agent_toolkit._testing import fixed_responses
from agent_toolkit._testing.agents_server_commands_support import (
    _agent_row_status,
    _write_completed_child_result,
    _write_root_sessions,
)
from agent_toolkit._testing.serve_browser_harness_support import _ScreenHarness, _write_session_records
from agent_toolkit._testing.serve_browser_layout_support import measure, measure_all
from agent_toolkit._testing.serve_browser_support import (
    _browser_app,
    _CountedRoute,
    _serve,
    _wait_read_retry,
    retry_pressed,
    watch_retry_presses,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses

pytestmark = [pytest.mark.browser]


@pytest.fixture(autouse=True)
def isolate_background_backends(monkeypatch: pytest.MonkeyPatch) -> None:
    async def skip_resident_connection(_client: sessions_remote.RemoteSessionClient) -> None:
        pass

    monkeypatch.setattr(sessions_remote.RemoteSessionClient, "run", skip_resident_connection)
    fixed_responses.display(monkeypatch)


@pytest.mark.cpu_limit(
    0.8,
    reason="ホストの失敗時の再取得と、独立して更新される記録への遷移まで実ブラウザーで確認する",
)
@pytest.mark.parametrize(
    "failure",
    [ConnectionError("接続が中断しました"), remote.RemoteHelperError(255, b"")],
    ids=["connection-error", "ssh-255-without-stderr"],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_agent_record_link_and_independent_remote_failure(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    session_id = "11111111-2222-3333-4444-555555555555"
    exited = threading.Event()
    recovered = threading.Event()

    def agent_listing() -> list[dict[str, object]]:
        return [
            {
                "id": session_id,
                "status": "終了" if exited.is_set() else "稼働中",
                "engine": "claude",
                "children": [{"id": "not-recorded", "tree_label": "└─ not-recorded", "engine": "agy", "status": "completed"}],
            }
        ]

    async def offline(*_args: object) -> str:
        await asyncio.sleep(0.02)
        if not recovered.is_set():
            raise failure
        return json.dumps(
            {
                "roots": [{"id": "remote-recovered", "engine": "codex", "status": "running", "children": []}],
                "records": {},
            }
        )

    monkeypatch.setattr(sessions_local, "MAX_LIST_ENTRIES", 0)
    monkeypatch.setattr(retained, "BACKOFF_INITIAL_SEC", 0.05)
    monkeypatch.setattr(retained, "BACKOFF_MAX_SEC", 0.2)
    _write_session_records(tmp_path)
    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, remote_hosts=("old-host",), ssh_runner=offline, agent_listing=agent_listing)
    async with _serve(app, browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/agents")
        panel = page.locator("#agents-hosts")
        expect = playwright.async_api.expect
        remote = panel.locator("section").filter(has=page.get_by_role("heading", name="old-host", exact=True))
        await expect(
            remote.get_by_text(re.compile(r"一覧を取得できません。 .+。 old-hostの電源とSSHの接続を確かめてください。"))
        ).to_be_visible()
        await expect(panel.get_by_role("button", name="再取得")).to_have_count(1)
        await expect(page.locator("#update-status")).to_be_hidden()
        await expect(page.get_by_role("region", name="ホストの注意")).to_have_count(0)
        unsupported = panel.locator('[data-agent-id="not-recorded"]')
        await playwright.async_api.expect(unsupported).to_be_visible()
        await playwright.async_api.expect(unsupported.locator(".agent-action-detail")).to_have_count(0)
        await playwright.async_api.expect(unsupported.get_by_text("記録を開けない", exact=True)).to_have_count(0)
        await playwright.async_api.expect(panel).not_to_contain_text(re.compile(r"[\u2500-\u257f]"))
        await playwright.async_api.expect(panel).not_to_contain_text(session_id)
        recovered.set()
        await playwright.async_api.expect(panel.locator('[data-agent-id="remote-recovered"]')).to_be_visible(timeout=45_000)
        await playwright.async_api.expect(remote.locator(".agent-host-failure")).to_be_hidden()
        recovered.clear()
        retained.for_app(app).request("agents-list")
        await expect(remote.get_by_text("一覧を更新できません。")).to_be_visible(timeout=15_000)
        await expect(remote.locator('[data-agent-id="remote-recovered"]')).to_be_visible()
        recovered.set()
        await expect(remote.locator(".agent-host-failure")).to_be_hidden(timeout=45_000)
        record = panel.get_by_role("link", name="claude", exact=True)
        await playwright.async_api.expect(panel.locator(".agent-title", has_text="Claudeの発話")).to_be_visible()
        await record.focus()
        exited.set()
        await playwright.async_api.expect(panel.get_by_text("terminated", exact=True)).to_be_visible()
        await playwright.async_api.expect(record).to_be_focused()
        await record.press("Enter")
        await playwright.async_api.expect(page.locator("#screen-sessions")).to_be_visible()
        await playwright.async_api.expect(
            page.locator("#screen-sessions").get_by_text("Claudeの発話", exact=True).first
        ).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_retry_reads_the_host_again_and_stays_pressable(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retained, "BACKOFF_INITIAL_SEC", 600.0)
    monkeypatch.setattr(retained, "BACKOFF_MAX_SEC", 600.0)
    names = ["before"]
    failed = 0

    async def peer(_host: str, op: str, _args: list[str]) -> str:
        nonlocal failed
        if op == "agents-list" and not names:
            failed += 1
            raise ConnectionError("接続が中断しました")
        return json.dumps({"roots": [{"id": name, "status": "running", "children": []} for name in names], "records": {}})

    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, remote_hosts=("old-host",), ssh_runner=peer, agent_listing=list)
    async with _serve(app, browser) as (_context, page, port):
        expect = playwright.async_api.expect
        await page.goto(f"http://127.0.0.1:{port}/agents")
        await expect(page.locator('[data-agent-id="before"]')).to_be_visible()
        names.clear()
        store = retained.for_app(app)
        await store.reread("agents-list", "old-host")
        await store.reread("agents-list", "old-host")
        retry = page.locator("#agents-hosts").get_by_role("button", name="再取得")
        await expect(retry).to_be_enabled()
        shown = failed
        await retry.click()
        await expect(retry).to_be_enabled()
        assert failed == shown + 1
        await expect(page.locator('[data-agent-id="before"]')).to_be_visible()
        names.append("after")
        await retry.click()
        await expect(page.locator('[data-agent-id="after"]')).to_be_visible()
        await expect(retry).to_be_hidden()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_unreachable_server_shows_one_notice_for_all_hosts(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path
) -> None:
    async def peer(_host: str, _op: str, _args: list[str]) -> str:
        return json.dumps({"roots": [{"id": "peer-row", "status": "running", "children": []}], "records": {}})

    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, remote_hosts=("old-host",), ssh_runner=peer, agent_listing=list)
    async with _serve(app, browser) as (_context, page, port):
        expect = playwright.async_api.expect
        await page.goto(f"http://127.0.0.1:{port}/agents")
        row = page.locator('[data-agent-id="peer-row"]')
        await expect(row).to_be_visible()
        unreachable = _CountedRoute(lambda route: route.abort())
        await page.route("**/api/agents/list?host=*", unreachable)
        await page.route("**/api/agents/list", lambda route: route.abort())
        await expect(page.locator("#update-status")).to_contain_text("「atk serve」が動いているか確かめてください。")
        await _wait_read_retry(lambda: unreachable.count)
        await expect(page.get_by_role("button", name="再取得")).to_have_count(1)
        await expect(row).to_be_visible()


@pytest.mark.cpu_limit(0.75, reason="保存状態を実ブラウザーへ通し、4幅のリンク操作と記録本文への遷移を確認する")
@pytest.mark.asyncio(loop_scope="session")
async def test_agent_launch_reason_is_not_listed(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    state_root = tmp_path / "state" / "agent-toolkit"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    root_id = "launch-fixture"
    identity = session_registry.ProcessIdentity.of(os.getpid())
    assert identity is not None
    session_activity.record_activity(
        {"session_id": root_id, "hook_event_name": "SessionStart"},
        process=session_activity.HostProcess("codex", identity),
        state_root=state_root,
    )
    started = datetime.datetime.now(datetime.UTC).isoformat()
    reasons = ("preferred", "usage_limit", "unavailable", "unknown")
    snapshot = {
        "version": 1,
        "host_session_id": None,
        "updated_at": started,
        "sessions": [
            {
                "session_id": f"child-{reason}",
                "status": "running",
                "engine": "codex" if reason == "preferred" else "claude",
                "model": None,
                "effort": None,
                "model_type": "execute",
                "launch_kind": "protocol",
                "label": f"child-{reason}",
                "progress": "",
                "started_at": started,
                **(
                    {"launch_preference": {"reason": reason, "detail": "起動診断は詳細表示だけ"}} if reason != "unknown" else {}
                ),
                **(
                    {
                        "api_error": {
                            "type": "usage_limit",
                            "limit_type": "weekly",
                            "first_at": started,
                            "count": 1,
                            "http_status": None,
                        }
                    }
                    if reason == "usage_limit"
                    else {}
                ),
            }
            for reason in reasons
        ],
    }
    directory = session_layout.status_directory(root_id, state_root)
    directory.mkdir(parents=True)
    (directory / "root.json").write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
    record = tmp_path / "claude" / "projects" / "fixture" / "child-unavailable.jsonl"
    record.parent.mkdir(parents=True)
    record.write_text(
        json.dumps({"type": "user", "message": {"content": "委譲先の記録"}, "timestamp": started}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, agent_listing=atk.serve_agent_listing)
    async with _serve(app, browser) as (_context, page, port):
        await page.set_viewport_size({"width": 320, "height": 650})
        async with page.expect_response("**/api/agents/list") as response:
            await page.goto(f"http://127.0.0.1:{port}/agents")
        listing = await (await response.value).json()
        children = listing["roots"][0]["children"]
        assert [child["id"] for child in children] == [f"child-{reason}" for reason in reasons]
        assert all("launch_reason" not in child for child in children)
        assert "起動診断は詳細表示だけ" not in json.dumps(listing, ensure_ascii=False)
        expect = playwright.async_api.expect
        panel = page.locator("#agents-hosts")
        for reason in reasons:
            row = panel.locator(f'[data-agent-id="child-{reason}"]')
            await row.evaluate("element => element.scrollIntoView({block: 'center'})")
            if reason != "usage_limit":
                await expect(row.locator(".agent-status")).to_have_count(0)
            for text in ("優先候補", "利用枠で代替", "利用不可で代替", "起動理由不明", f"[{reason}]"):
                await expect(row.get_by_text(text, exact=False)).to_have_count(0)
        waiting = panel.locator('[data-agent-id="child-usage_limit"]')
        await expect(waiting.locator(".agent-status")).to_have_count(0)
        await expect(waiting.locator(".agent-reset .agent-value")).to_have_count(0)
        await expect(waiting.locator("details > :not(summary)")).to_be_hidden()
        await waiting.locator("summary").press("Space")
        await expect(waiting.locator("details[open] > :not(summary)")).to_contain_text("利用上限の解除待ち")
        await expect(page.get_by_text("利用上限の解除待ち 1件", exact=True)).to_have_count(0)
        scroll, client = await page.evaluate("[document.documentElement.scrollWidth, document.documentElement.clientWidth]")
        assert scroll <= client
        record_link = panel.get_by_role("link", name="child-unavailable (claude:unknown)", exact=True)
        for width in (360, 768, 1200):
            await page.set_viewport_size({"width": width, "height": 650})
            await record_link.click(trial=True)
        await page.set_viewport_size({"width": 320, "height": 650})
        await record_link.click()
        await expect(page.locator("#screen-sessions")).to_be_visible()
        await expect(page.get_by_text("委譲先の記録", exact=True).first).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_agent_remote_record_lookup_failure_preserves_agent_rows(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path
) -> None:
    async def remote(_host: str, op: str, _args: list[str]) -> str:
        if op != "agents-list":
            return "{}"
        return json.dumps(
            {
                "roots": [{"id": "remote-agent", "status": "稼働中", "engine": "codex", "children": []}],
                "records": None,
            }
        )

    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, remote_hosts=("remote-host",), ssh_runner=remote)
    async with _serve(app, browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/agents")
        row = page.locator('[data-agent-id="remote-agent"]')
        await playwright.async_api.expect(row).to_be_visible()
        await playwright.async_api.expect(row).not_to_contain_text("記録")
        await playwright.async_api.expect(row.locator(".agent-row[data-attention]")).to_have_count(0)
        await playwright.async_api.expect(row.get_by_role("link")).to_have_count(0)


@pytest.mark.cpu_limit(1.5, reason="活動記録を読み、実ブラウザーで端末相当の一覧を確認する。")
@pytest.mark.asyncio(loop_scope="session")
async def test_agent_activity_records_drive_root_states(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    identity = session_registry.ProcessIdentity.of(os.getpid())
    assert identity is not None
    dead = session_registry.ProcessIdentity(2147483647, 1)
    started = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(minutes=10)).isoformat()
    for identifier, process in (("live", identity), ("alone", identity), ("finished", dead), ("broken", identity)):
        session_activity.record_activity(
            {"session_id": identifier, "hook_event_name": "SessionStart"},
            process=session_activity.HostProcess("codex", process),
            state_root=tmp_path,
        )
    (session_activity.activity_directory(tmp_path) / "broken.json").write_text("{", encoding="utf-8")
    for identifier in ("live", "finished", "missing", "broken"):
        _write_root_sessions(
            tmp_path,
            identifier,
            [
                {
                    "session_id": f"{identifier}-child",
                    "status": "completed" if identifier == "finished" else "running",
                    "result_available": identifier == "finished",
                    "label": "子の表示名",
                    "engine": "codex",
                    "model": "sol",
                    "effort": "low",
                    "last_action": "作業を検査",
                    "started_at": started,
                    "context_tokens": 2000,
                    "context_window": 8000,
                }
            ],
        )
    _write_root_sessions(
        tmp_path,
        "live",
        [
            {
                "session_id": "live-grandchild",
                "status": "running",
                "label": "再試行中の委譲先",
                "engine": "claude",
                "started_at": started,
                "updated_at": started,
                "context_tokens": 92500,
                "context_window": 840000,
                "api_error": {"type": "overloaded", "first_at": started, "http_status": 529, "count": 3},
            }
        ],
        host_session_id="live-child",
    )
    _write_completed_child_result(tmp_path, "finished", "finished-child")
    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, agent_listing=atk.serve_agent_listing)
    async with _serve(app, browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/agents")
        panel = page.locator("#agents-hosts")
        await playwright.async_api.expect(panel).to_contain_text("子の表示名")
        await playwright.async_api.expect(panel).not_to_contain_text(re.compile(r"[\u2500-\u257f]"))
        await playwright.async_api.expect(panel).not_to_contain_text("経過時間は不明")
        await playwright.async_api.expect(panel).not_to_contain_text("行動・コンテキスト使用量は不明")
        for identifier, expected in (
            ("live", None),
            ("alone", None),
            ("finished", "terminated"),
        ):
            root = page.locator(f'li[data-agent-id="{identifier}"]')
            status = root.locator(":scope > .agent-row .agent-status .agent-value")
            if expected is None:
                await playwright.async_api.expect(status).to_have_count(0)
            else:
                await playwright.async_api.expect(status).to_have_text(expected)
        for identifier in ("missing", "broken"):
            await playwright.async_api.expect(page.locator(f'li[data-agent-id="{identifier}"]')).to_have_count(1)
            await playwright.async_api.expect(page.locator(f'li[data-agent-id="{identifier}-child"]')).to_be_visible()
        await playwright.async_api.expect(
            page.locator('li[data-agent-id="live"] > .agent-row .agent-elapsed .agent-value')
        ).to_have_text(re.compile(r"^\d+[smhd]"))
        child = page.locator('[data-agent-id="live"] [data-agent-id="live-child"]')
        await playwright.async_api.expect(child).to_contain_text("codex:sol/low")
        await playwright.async_api.expect(child).to_contain_text("作業を検査")
        await playwright.async_api.expect(child).to_contain_text("子の表示名")
        grandchild = child.locator(':scope > ul > li[data-agent-id="live-grandchild"]')
        await playwright.async_api.expect(grandchild.locator(".agent-action")).to_have_text("API再試行 overloaded")
        await playwright.async_api.expect(grandchild.locator(".agent-http .agent-value")).to_have_text("HTTP 529")
        await playwright.async_api.expect(grandchild.locator(".agent-elapsed .agent-value")).to_have_text(
            re.compile(r"^\d+[smhd]")
        )
        await playwright.async_api.expect(grandchild.locator(".agent-count .agent-value")).to_have_text("3回")
        await playwright.async_api.expect(page.get_by_text("API再試行 1件", exact=True)).to_have_count(0)
        await playwright.async_api.expect(page.get_by_text("unknown 2件", exact=True)).to_have_count(0)
        await playwright.async_api.expect(panel.get_by_text("completed", exact=True)).to_be_visible()
        action = grandchild.locator("summary")
        await action.press("Space")
        await playwright.async_api.expect(grandchild.locator("details[open] > :not(summary)")).to_have_text(
            "API再試行 overloaded"
        )
        await playwright.async_api.expect(child.locator(":scope > .agent-row .agent-usage .agent-value")).to_have_text(
            "2.0k/25%"
        )
        await playwright.async_api.expect(child.locator(":scope > .agent-row .agent-usage .visually-hidden")).to_have_text(
            "コンテキスト使用量:"
        )
        await playwright.async_api.expect(grandchild.locator(".agent-usage .agent-value")).to_have_text("92.5k/11%")
        await page.set_viewport_size({"width": 1280, "height": 900})
        parent_boxes, child_boxes, finished_boxes = await measure(
            panel,
            """(panel) =>
            ["live", "live-child", "finished-child"].map(id => ["elapsed", "usage"].map(column => {
              const cell = panel.querySelector(`[data-agent-id="${id}"] > .agent-row .agent-${column}`);
              const {x, width} = cell.getBoundingClientRect();
              return [x, width];
            }))""",
        )
        for parent_box, child_box, finished_box in zip(parent_boxes, child_boxes, finished_boxes, strict=True):
            assert parent_box[1] > 0 and child_box[1] > 0 and finished_box[1] > 0
            assert parent_box == pytest.approx(child_box)
            assert parent_box == pytest.approx(finished_box)
        for width in (1280, 360):
            await page.set_viewport_size({"width": width, "height": 900})
            await playwright.async_api.expect(grandchild.locator(".agent-elapsed")).to_have_css(
                "font-variant-numeric", "tabular-nums"
            )
            await grandchild.locator(".agent-http").scroll_into_view_if_needed()
            await playwright.async_api.expect(grandchild.locator(".agent-http")).to_be_in_viewport()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_agent_state_labels_do_not_highlight_rows_without_other_attention(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page

    async def agents(route: playwright.async_api.Route) -> None:
        await route.fulfill(
            json={
                "roots": [
                    {
                        "id": "process-loop-root",
                        "name": "process-loop",
                        "status": "稼働中",
                        "children": [
                            {"id": "failed-result", "name": "失敗結果を保持", "status": "failed", "result_available": True},
                            {
                                "id": "failed-record",
                                "name": "記録を確認",
                                "status": "failed",
                                "result_available": True,
                                "record_error": "同じIDの記録が複数あり、特定できません。",
                            },
                            {"id": "active", "name": "稼働中の委譲", "status": "running"},
                        ],
                    }
                ]
            }
        )

    await page.route("**/api/agents/list*", agents)
    await page.goto(screen_harness.base_url + "/agents")
    expect = playwright.async_api.expect
    for width in (1280, 360):
        await page.set_viewport_size({"width": width, "height": 900})
        for identifier, state in (("failed-result", "failed"), ("failed-record", "failed")):
            row = page.locator(f'[data-agent-id="{identifier}"] > .agent-row')
            badge = row.get_by_text(state, exact=True)
            await expect(badge).to_be_visible()
            await expect(badge).to_be_in_viewport()
            await expect(row.locator(":scope[data-attention]")).to_have_count(int(identifier == "failed-record"))
        await expect(page.locator('[data-agent-id="process-loop-root"]')).to_have_count(1)
        names = page.locator('[data-agent-id^="failed-"] > .agent-row .agent-name')
        assert len(set(await measure_all(names, "nodes => nodes.map(node => node.getBoundingClientRect().left)"))) == 1
        await expect(page.get_by_text("同じIDの記録が複数あり、特定できません。").first).to_be_visible()
        await expect(page.locator('[data-agent-id="active"] > .agent-row .agent-status')).to_have_count(0)


@pytest.mark.asyncio(loop_scope="session")
async def test_agent_screen_has_no_display_options(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    async with page.expect_request("**/api/agents/list"):
        await page.goto(screen_harness.base_url + "/agents")
    screen = page.locator("#screen-agents")
    expect = playwright.async_api.expect
    await expect(screen.get_by_role("checkbox")).to_have_count(0)
    await expect(screen.get_by_role("heading", name="確認が必要なホスト")).to_have_count(0)
    await expect(screen.get_by_role("heading", name="ホスト別の稼働状況")).to_have_count(0)


@routed_responses
@pytest.mark.parametrize("current_fails", [False, True])
@pytest.mark.asyncio(loop_scope="session")
async def test_rebuilt_hosts_ignore_the_reads_of_the_previous_list(screen_harness: _ScreenHarness, current_fails: bool) -> None:
    page = screen_harness.page
    rebuilt = False
    late: list[playwright.async_api.Route] = []
    held = asyncio.Event()

    async def answer(route: playwright.async_api.Route) -> None:
        if not rebuilt:
            late.append(route)
            if len(late) == 2:
                held.set()
        elif "/hosts" in route.request.url:
            await route.fulfill(json={"remote": []})
        elif current_fails:
            await route.fulfill(json={"error": "一覧を返せません"})
        else:
            await route.fulfill(json={"roots": [{"id": "current", "name": "現在の担当", "status": "running", "children": []}]})

    await page.route("**/api/agents/list*", answer)
    await page.route("**/api/agents/hosts", answer)
    stopped: list[str] = []
    page.on("requestfailed", lambda request: stopped.append(request.url))
    await page.goto(screen_harness.base_url + "/agents")
    await held.wait()

    rebuilt = True
    await page.evaluate("document.dispatchEvent(new CustomEvent('atk-observation', {detail: {kind: 'hosts'}}))")

    expect = playwright.async_api.expect
    panel = page.locator("#agents-hosts")
    status = page.locator("#update-status")
    if current_fails:
        await expect(status).to_contain_text("エージェント一覧を取得できません。")
    else:
        await expect(panel.locator('[data-agent-id="current"]')).to_be_visible()
        await expect(status).to_be_hidden()
    await expect(panel.locator("section")).to_have_count(1)
    await expect(panel.locator(".loading-state")).to_have_count(0)
    assert {route.request.url for route in late} <= set(stopped)


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_agent_progress_and_last_success_survive_a_read_failure(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    release = asyncio.Event()
    roots: list[dict[str, object]] | None = None
    recovered: list[dict[str, object]] | None = None

    async def agents(route: playwright.async_api.Route) -> None:
        nonlocal roots, recovered
        await release.wait()
        if recovered is not None and await retry_pressed(page):
            roots, recovered = recovered, None
        payload = {"error": "一覧を返せません"} if roots is None else {"roots": roots}
        await route.fulfill(json=payload)

    await page.route("**/api/agents/list*", agents)
    expect = playwright.async_api.expect
    await page.clock.install()
    panel = page.locator("#agents-hosts")
    failure = page.locator("#update-status")
    progress = panel.get_by_role("progressbar", name=re.compile("エージェント一覧を取得中"))
    try:
        await page.goto(screen_harness.base_url + "/agents")
        await expect(progress).to_be_visible()
        await expect(panel.get_by_text("読み込み中", exact=True)).to_have_count(0)
    finally:
        release.set()
    await expect(progress).to_have_count(0)
    await expect(failure.get_by_role("status")).to_have_text("エージェント一覧を取得できません。")
    await expect(page.get_by_role("button", name="再取得")).to_have_count(1)

    await watch_retry_presses(page)
    recovered = [
        {
            "id": "fixture-root",
            "name": "レーン担当",
            "status": "running",
            "engine": "codex",
            "record": {"engine": "codex", "id": "fixture-root"},
            "children": [],
        }
    ]
    await failure.get_by_role("button", name="再取得").click()
    row = panel.locator('[data-agent-id="fixture-root"]')
    await expect(row).to_be_visible()
    await expect(failure).to_be_hidden()
    await expect(page.locator("#agents-app")).to_be_focused()
    await page.keyboard.press("Tab")
    await expect(row.get_by_role("link", name="レーン担当")).to_be_focused()

    roots = None
    await page.clock.fast_forward(2100)
    await expect(failure).to_contain_text("エージェント一覧を取得できません。")
    await expect(row).to_be_visible()

    await watch_retry_presses(page)
    recovered = [{"id": "fixture-root", "status": "completed", "engine": "codex", "children": []}]
    await failure.get_by_role("button", name="再取得").click()
    await expect(row).to_contain_text("completed")
    await expect(failure).to_be_hidden()


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_agent_elapsed_only_change_keeps_rows(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    elapsed = {"root": "5s", "child": "3s"}

    async def agents(route: playwright.async_api.Route) -> None:
        child = {"id": "child", "name": "委譲先", "status": "running", "elapsed": elapsed["child"], "depth": 1}
        root = {"id": "root", "name": "会話", "status": "running", "elapsed": elapsed["root"], "children": [child]}
        await route.fulfill(json={"roots": [root]})

    await page.route("**/api/agents/list*", agents)
    await page.clock.install()
    await page.goto(screen_harness.base_url + "/agents")
    expect = playwright.async_api.expect
    panel = page.locator("#agents-hosts")
    child_row = panel.locator('[data-agent-id="child"] > .agent-row')
    await expect(child_row.locator(".agent-elapsed .agent-value")).to_have_text("3s")
    held = await child_row.element_handle()
    assert held is not None
    elapsed.update(root="1m7s", child="1m5s")
    await page.clock.fast_forward(2100)
    await expect(child_row.locator(".agent-elapsed .agent-value")).to_have_text("1m5s")
    await expect(panel.locator('[data-agent-id="root"] > .agent-row .agent-elapsed')).to_have_attribute("title", "1m7s")
    assert await held.evaluate("node => node.isConnected")
    await expect(child_row.locator(".agent-elapsed")).to_have_attribute("title", "1m5s")
    await expect(child_row.locator(".agent-elapsed .visually-hidden")).to_have_text("経過時間: ")


def _agent(identifier: str, action: str = "", depth: int = 1, **values: object) -> dict[str, object]:
    return {"id": identifier, "name": f"担当{identifier}", "status": "running", "action": action, "depth": depth, **values}


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_agent_changes_keep_the_selection_press_and_place_in_other_rows(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    command = "commandExecution: command=uv run --frozen pytest -q"
    held = _agent("held", command)
    record = {"engine": "codex", "path": "/records/held.jsonl"}

    def root(*children: dict[str, object]) -> dict[str, object]:
        return {"id": "root", "name": "会話", "status": "running", "children": list(children)}

    roots = [root(_agent("other", "確認1"), held)]
    await page.route("**/api/agents/list*", lambda route: route.fulfill(json={"roots": roots}))
    await page.clock.install()
    await page.goto(screen_harness.base_url + "/agents")
    expect = playwright.async_api.expect
    panel = page.locator("#agents-hosts")
    row = panel.locator('[data-agent-id="held"] > .agent-row')
    summary = row.locator("summary")
    await summary.click()
    text = row.locator("details > :not(summary)")
    await text.select_text()
    selected = await page.evaluate("getSelection().toString()")
    assert selected == "uv run --frozen pytest -q"

    async def show(*following: dict[str, object], shown: str) -> None:
        roots[:] = following
        await page.clock.fast_forward(2100)
        await expect(panel.locator('[data-agent-id="other"] .agent-action').first).to_have_text(shown)

    for number, (changed, name) in enumerate(
        [
            ([root(_agent("other", "確認2"), held)], "動作の変化"),
            ([root(_agent("new"), _agent("other", "確認3"), held)], "追加"),
            ([root(held, _agent("other", "確認4"))], "並びの変化と削除"),
            ([root(_agent("other", "確認5"), {**held, "depth": 2})], "親の変化"),
            ([root(_agent("other", "確認6")), {**held, "children": []}], "先頭の段への移動"),
        ],
        start=2,
    ):
        await show(*changed, shown=f"確認{number}")
        assert await page.evaluate("getSelection().toString()") == selected, name
        await expect(text).to_be_visible()
        await expect(summary).to_be_focused()

    roots[:] = [root(_agent("other", "確認6"), {**held, "usage": "46k/5%"})]
    await page.clock.fast_forward(2100)
    await expect(row.locator(".agent-usage")).to_contain_text("46k/5%")
    assert await page.evaluate("getSelection().toString()") == selected, "その行の使用量の変化"
    await expect(summary).to_be_focused()

    roots[:] = [root(_agent("other", "確認6"), {**held, "record": record})]
    await page.clock.fast_forward(2100)
    link = row.get_by_role("link", name="担当held")
    await link.hover()
    await page.mouse.down()
    await show(
        root(_agent("other", "確認7"), {**held, "action": "別の動作", "usage": "47k/5%", "record": record}), shown="確認7"
    )
    await page.mouse.up()
    await expect(page.locator("#screen-sessions")).to_be_visible()


async def _baseline_gap(first: playwright.async_api.Locator, second: playwright.async_api.Locator) -> float:
    script = """node => {
      const probe = document.createElement("span");
      probe.style.cssText = "display:inline-block;inline-size:0;block-size:0;vertical-align:baseline";
      node.prepend(probe);
      const bottom = probe.getBoundingClientRect().bottom;
      probe.remove();
      return bottom;
    }"""
    return abs(await measure(first, script) - await measure(second, script))


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_agent_row_values_match_shared_statusline_contract(screen_harness: _ScreenHarness) -> None:
    path = pathlib.Path(__file__).resolve().parents[4] / "rust/claude-statusline/testdata/agents_server_state.json"
    contract = json.loads(path.read_text(encoding="utf-8"))
    now = datetime.datetime.fromisoformat(contract["row_now"])
    cases = contract["row_cases"]
    rows = [
        {
            "id": case["id"],
            "name": f"担当 {case['id']} (codex:sol/high)",
            "children": [],
            **_agent_row_status(case["session"], now),
        }
        for case in cases
    ]
    page = screen_harness.page
    await page.route("**/api/agents/list**", lambda route: route.fulfill(json={"roots": rows}))
    await page.goto(screen_harness.base_url + "/agents")
    panel = page.locator("#agents-hosts")
    for width in (1366, 700, 680, 320):
        await page.set_viewport_size({"width": width, "height": 650})
        for case in cases:
            row = panel.locator(f'[data-agent-id="{case["id"]}"] > .agent-row')
            values = row.locator(".agent-value")
            shown = [value for value in case["values"] if value not in {"?", "HTTP ?", "解除時刻確認中", "running"}]
            await playwright.async_api.expect(values).to_have_text(shown)
            assert await measure_all(
                values,
                """nodes => {
              const range = document.createRange();
              if (!nodes.every(node => {
                range.selectNodeContents(node);
                return range.getClientRects().length === 1;
              })) return false;
              // 状態は狭い幅でも名前の行に置くため、読む順は経過時間などの値の間で比べる。
              const cells = nodes.filter(node => !node.closest(".agent-status"))
                .map(node => node.parentElement.getBoundingClientRect());
              return cells.every((cell, i) => i === 0 || cell.top > cells[i - 1].top ||
                (cell.top === cells[i - 1].top && cell.left > cells[i - 1].left));
            }""",
            ), (case["id"], width)
            status = row.locator(".agent-status .agent-value")
            if await status.count():
                assert await _baseline_gap(row.locator(".agent-name"), status) <= 1, (case["id"], width)
        scroll, client = await page.evaluate("[document.documentElement.scrollWidth, document.documentElement.clientWidth]")
        assert scroll <= client


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_agent_document_scroll_and_compact_values(screen_harness: _ScreenHarness) -> None:
    rows = [
        {
            "id": f"internal-session-{number}",
            "name": f"担当{number} (codex:sol/high)",
            "engine": "codex:sol/high",
            "status": "running",
            "elapsed": "13h25m",
            "usage": "360.9k/36%",
            "record": {"host": "browser-test", "engine": "codex", "path": f"/{number}.jsonl"},
            "children": [],
        }
        for number in range(40)
    ]
    page = screen_harness.page
    await page.route("**/api/agents/list**", lambda route: route.fulfill(json={"roots": rows}))
    await page.goto(screen_harness.base_url + "/agents")
    panel = page.locator("#agents-hosts")
    expect = playwright.async_api.expect
    await expect(panel.locator(".agent-row")).to_have_count(len(rows))
    row = panel.locator(".agent-row").first
    await expect(row.locator(".agent-name")).to_have_text("担当0 (codex:sol/high)")
    await expect(row).not_to_contain_text("internal-session-0")
    assert await row.locator(".agent-elapsed .agent-value").inner_text() == "13h25m"
    assert await row.locator(".agent-usage .agent-value").inner_text() == "360.9k/36%"
    for width in (1366, 390, 320):
        await page.set_viewport_size({"width": width, "height": 450})
        await page.evaluate("window.scrollTo(0, 700)")
        assert await page.evaluate("window.scrollY") > 0
        assert await measure(panel, "node => node.closest('main').scrollTop") == 0
        assert await measure_all(
            row.locator(".agent-status, .agent-status .status-chip, .agent-elapsed, .agent-usage"),
            "cells => cells.every(cell => cell.scrollWidth <= cell.clientWidth)",
        )
        await row.locator(".agent-name").focus()
        await page.evaluate("window.scrollTo(0, 100)")
        await panel.locator(".agent-name").nth(12).focus()
        for number in range(11, -1, -1):
            await page.keyboard.press("Shift+Tab")
            name = panel.locator(".agent-name").nth(number)
            await expect(name).to_be_focused()
            top = await measure(name, "e => e.getBoundingClientRect().top")
            bar = await measure(page.locator(".app-header:visible"), "e => e.getBoundingClientRect().bottom")
            assert top >= bar + 2, (width, number, top, bar)


@pytest.mark.asyncio(loop_scope="session")
@routed_responses
async def test_unresolved_allocation(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    issues = [
        (1798400000, "利用枠の配分が未保存（解決待ち）　担当の起動を拒否：" + "入力の確認に失敗。" * 18 + "…"),
        (1798390000, "リセット権の判断が未確認（見直し中）　確認結果を保存できません"),
    ]

    async def agents(route: playwright.async_api.Route) -> None:
        await route.fulfill(json={"roots": [], "allocation_issues": issues})

    await page.route("**/api/agents/list*", agents)
    await page.goto(screen_harness.base_url + "/agents")
    panel = page.locator("#agents-hosts")
    expect = playwright.async_api.expect
    await expect(panel.locator(".empty-state").first).to_be_visible()
    await page.keyboard.press("Tab")
    for width in (1280, 390):
        await page.set_viewport_size({"width": width, "height": 800})
    await expect(panel.get_by_role("status").filter(has_text=issues[0][1]).first).to_be_visible()
    issues.clear()
    await page.reload()
    await expect(panel.locator(".empty-state").first).to_be_visible()
    await expect(panel.get_by_text("利用枠の配分が未保存", exact=False)).to_have_count(0)


@pytest.mark.cpu_limit(2.0, reason="元画像相当のDBから実ブラウザーで親子階層・経路見出し・同名リンクの遷移先を確認する。")
@pytest.mark.asyncio(loop_scope="session")
async def test_agent_tree_nests_cross_owner_trials_under_process_loop(
    browser: playwright.async_api.Browser, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit._atk.loop_state import orchestrator_identity
    from agent_toolkit._common import agents_db

    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    state_root = tmp_path / "state" / "agent-toolkit"
    monkeypatch.setattr(state_paths, "state_dir", lambda: state_root)
    supervisor = "sup-f4a0f9a6"
    sup_dir = orchestrator_identity.supervisor_directory(state_root)
    sup_dir.mkdir(parents=True, exist_ok=True)
    (sup_dir / "state.json").write_text(json.dumps({"supervisor_id": supervisor}), encoding="utf-8")
    parent_id = "a2-62ba69da-0000-4000-8000-000000000001"
    parent_conv = "01a2bf25-0000-4000-8000-000000000001"
    started = datetime.datetime.now(datetime.UTC).isoformat()
    trials = [
        ("a2-28e24f39-0000-4000-8000-000000000001", "conv-trial-1", "比較試行1の記録"),
        ("a2-662152e7-0000-4000-8000-000000000002", "conv-trial-2", "比較試行2の記録"),
        ("a2-7dfc61c9-0000-4000-8000-000000000003", "conv-trial-3", "比較試行3の記録"),
    ]
    for conv_id, text in ((parent_conv, "親の記録"), *((conv, text) for _, conv, text in trials)):
        record = tmp_path / "claude" / "projects" / "fixture" / f"{conv_id}.jsonl"
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(
            json.dumps({"type": "user", "message": {"content": text}, "timestamp": started}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    parent_row = {
        "session_id": parent_id,
        "turn_seq": 1,
        "status": "completed",
        "label": "lane-01-exec",
        "launch_kind": "delegate",
        "engine": "claude",
        "model": "opus",
        "effort": "high",
        "connection": "subscription",
        "started_at": started,
        "updated_at": started,
    }
    with agents_db.connect(state_root) as connection:
        opening = agents_db.create(
            connection,
            agent_id=parent_id,
            owner_root=supervisor,
            owner_writer="root.json",
            launcher=supervisor,
            parent_id=None,
            cwd="/work",
            caller={"environment": {}},
            plugin_root="/plugin",
            launch={},
            row=parent_row,
        )
        agents_db.update(connection, parent_id, state="active", conv_id=parent_conv)
        agents_db.finish_turn(connection, parent_id, turn_seq=1, row=parent_row, result=None, answers={opening: {}})
        for trial_id, conv_id, _text in trials:
            trial_row = {
                "session_id": trial_id,
                "turn_seq": 1,
                "status": "completed",
                "label": "delegate",
                "launch_kind": "delegate",
                "engine": "claude",
                "model": "opus",
                "effort": "high",
                "connection": "subscription",
                "started_at": started,
                "updated_at": started,
            }
            trial_opening = agents_db.create(
                connection,
                agent_id=trial_id,
                owner_root=parent_conv,
                owner_writer="root.json",
                launcher=parent_conv,
                parent_id=parent_id,
                cwd="/work",
                caller={"environment": {}},
                plugin_root="/plugin",
                launch={},
                row=trial_row,
            )
            agents_db.update(connection, trial_id, state="active", conv_id=conv_id)
            agents_db.finish_turn(
                connection,
                trial_id,
                turn_seq=1,
                row=trial_row,
                result={"status": "completed", "agent_message": "完了"},
                answers={trial_opening: {}},
            )

    plans = tmp_path / "plans"
    plans.mkdir()
    app = _browser_app(tmp_path, plans, agent_listing=atk.serve_agent_listing)
    async with _serve(app, browser) as (_context, page, port):
        await page.goto(f"http://127.0.0.1:{port}/agents")
        panel = page.locator("#agents-hosts")
        expect = playwright.async_api.expect
        top_items = panel.locator("section > div > ul > li")
        await expect(top_items).to_have_count(1)
        await expect(top_items.first).to_have_attribute("data-agent-id", supervisor)
        parent_item = panel.locator(f'li[data-agent-id="{supervisor}"] > ul > li[data-agent-id="{parent_id}"]')
        await expect(parent_item).to_be_visible()
        await expect(parent_item.locator(":scope > .agent-row .agent-name")).to_have_text("lane-01-exec (claude:opus/high)")
        await expect(parent_item.locator(":scope > .agent-row .agent-status")).to_have_count(0)
        await expect(parent_item.locator(":scope > .agent-row[data-attention]")).to_have_count(0)
        child_items = parent_item.locator(":scope > ul > li")
        await expect(child_items).to_have_count(3)
        hrefs: list[str] = []
        for trial_id, _conv_id, _text in trials:
            item = parent_item.locator(f':scope > ul > li[data-agent-id="{trial_id}"]')
            link = item.locator(":scope > .agent-row a.agent-name")
            await expect(link).to_have_text("delegate (claude:opus/high)")
            href = await link.get_attribute("href")
            assert href is not None
            hrefs.append(href)
        assert len(set(hrefs)) == 3
        await parent_item.locator(f':scope > ul > li[data-agent-id="{trials[1][0]}"] > .agent-row a.agent-name').click()
        await expect(page.locator("#screen-sessions")).to_be_visible()
        await expect(page.get_by_text("比較試行2の記録", exact=True).first).to_be_visible()
