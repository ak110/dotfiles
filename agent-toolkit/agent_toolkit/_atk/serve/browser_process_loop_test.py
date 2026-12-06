import os
import re
import time
from pathlib import Path

import playwright.async_api
import psutil
import pytest

from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import reports
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._atk.serve import assets
from agent_toolkit._atk.serve.browser_support_test import (  # noqa: F401  # pylint: disable=unused-import
    _browser_fixture,
    _screen_harness_fixture,
    _ScreenHarness,
)
from agent_toolkit._common.process_identity import ProcessIdentity

pytestmark = [pytest.mark.browser]

_QUESTION = "統合先のdevelopが先へ進んだ。取り込み直して続けるか、このレーンを打ち切るかを決めてほしい。"


def seed_process_loop(directory: Path, now: float, *, answered: bool = False) -> None:
    lanes = {
        "lane-01": ("github.com/example/alpha", m.LanePhase.ESCALATED, ("20261010-135045-001.md",)),
        "lane-03": ("github.com/example/dotfiles", m.LanePhase.IMPLEMENTING, ("20261201-153131-001.md",)),
        "lane-04": ("github.com/example/lc", m.LanePhase.INTEGRATION_REVIEW, ("20261201-113807-001.md",)),
        "lane-05": ("github.com/example/dotfiles", m.LanePhase.PLANNING, ("20261130-182214-001.md", "20261130-182214-002.md")),
    }
    state = m.LoopState(
        scheduler_id="s",
        selection_paused=False,
        lanes={
            lane_id: m.Lane(
                lane_id=lane_id,
                uid=f"uid-{lane_id}",
                repo=repo,
                wis=wis,
                phase=phase,
                phase_since=now - 900,
                created_at=now - 3600,
            )
            for lane_id, (repo, phase, wis) in lanes.items()
        },
        capacity=m.Capacity(lanes=4, reason="直近の窓で失敗が無い"),
        escalations={
            "esc-lane-01-1": m.EscalationLine(
                escalation_id="esc-lane-01-1", lane_id="lane-01", question=_QUESTION, at=now - 600
            ),
            "esc-loop-2": m.EscalationLine(
                escalation_id="esc-loop-2",
                lane_id=None,
                question="公開のCIが3回続けて失敗した。再試行するかを決めてほしい。",
                at=now - 300,
            ),
        },
        recent_decisions=tuple(
            m.DecisionLine(
                judgment_id=f"accept-lane-04-{index}",
                kind="accept",
                outcome="revise" if index % 2 else "accept",
                summary=f"検収の要約{index}。計画ファイルと対象のWIが一致し、作業ツリーはクリーンである。",
                at=now - 1200 + index,
            )
            for index in range(3)
        ),
    )
    store = loop_store.Store(directory)
    for index in range(25):
        at = now - 60 * (25 - index)
        kind = "escalation" if index % 5 == 4 else "periodic"
        store.write_report(reports.build_report(state, report_id=f"r-{index:04d}", kind=kind, since=at - 600, now=at))
    if answered:
        state = state.model_copy(update={"escalations": {}})
    store.state_path.write_text(state.model_dump_json(), encoding="utf-8")
    pause = m.InboxRequest(request_id="q1", at=now - 500, kind="action", action=m.PauseSelection(kind="pause_selection"))
    loop_store.submit_request(directory, pause)
    (directory / "requests").mkdir(exist_ok=True)
    (directory / "inbox" / "q1.json").replace(directory / "requests" / "q1.json")
    applied = m.AppliedAction(kind="pause_selection", ok=True, detail="新しい選定を止めた")
    store.write_response(m.Response(request_id="q1", at=now - 495, status="handled", text="選定を止めた。", actions=(applied,)))
    loop_store.submit_request(directory, m.InboxRequest(request_id="q2", at=now - 30, kind="abort"))
    process = ProcessIdentity.capture(psutil.Process()).payload()
    loop_store.write_heartbeat(
        directory, pid=os.getpid(), process=process, started_at=now - 3600, cycle_at=now, version="x", scheduler_id="s"
    )


@pytest.mark.cpu_limit(1.75, reason="実ブラウザーでホイール操作を送り、画面の最下部への到達を観測する。")
@pytest.mark.parametrize(
    ("path", "ready"),
    [("/process-loop", "#process-loop-more"), ("/settings", "#settings-app h2"), ("/usage", "#usage-workspace h2")],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_long_screen_scrolls_to_the_bottom_with_the_wheel(screen_harness: _ScreenHarness, path: str, ready: str) -> None:
    seed_process_loop(loop_store.root(), time.time())
    page = screen_harness.page
    await page.set_viewport_size({"width": 900, "height": 320})
    await page.goto(screen_harness.base_url + path)
    await page.locator(ready).first.wait_for(state="visible")
    content_bottom = "document.querySelector('.screen:not([hidden]) > main').lastElementChild.getBoundingClientRect().bottom"
    assert await page.evaluate(content_bottom) > 320

    await page.mouse.move(450, 250)
    for _ in range(40):
        await page.mouse.wheel(0, 2000)
    await page.wait_for_function(f"() => {content_bottom} <= innerHeight + 1", timeout=5000)
    if path == "/process-loop":
        button = await page.locator("#process-loop-more").bounding_box()
        assert button is not None and button["y"] + button["height"] <= 320


@pytest.mark.asyncio(loop_scope="session")
async def test_overview_shows_work_and_questions_in_user_terms(screen_harness: _ScreenHarness) -> None:
    seed_process_loop(loop_store.root(), time.time())
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/process-loop")

    await expect(page.locator("#process-loop-status")).to_have_text("稼働中")
    attention = page.get_by_role("region", name="判断が必要")
    await expect(attention.get_by_role("listitem")).to_have_text(
        [f"alpha 20261010-135045-001.md: {_QUESTION}", re.compile("^公開のCI")]
    )
    await expect(attention).to_contain_text("/intervene")
    lanes = page.get_by_role("region", name="進行中の作業").get_by_role("listitem")
    await expect(lanes).to_have_count(4)
    await expect(lanes.nth(1)).to_contain_text("dotfiles 20261201-153131-001.md")
    await expect(lanes.nth(1)).to_contain_text("実装中")
    await expect(page.get_by_role("region", name="依頼と結果").get_by_role("listitem").nth(1)).to_contain_text("完了")
    text = await page.locator("#process-loop-app").inner_text()
    for internal in ("lane-0", "uid", "並行レーン", "受付箱", "処理可能", "周期", "implementing"):
        assert internal not in text, internal


@pytest.mark.asyncio(loop_scope="session")
async def test_unstarted_loop_hides_empty_sections(screen_harness: _ScreenHarness) -> None:
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/process-loop")

    await expect(page.locator("#process-loop-status")).to_contain_text("未起動")
    await expect(page.locator("#process-loop-lanes-empty")).to_be_visible()
    await expect(page.locator("#process-loop-attention")).to_be_hidden()
    await expect(page.locator("#process-loop-history")).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
async def test_answered_questions_stay_readable_in_the_report_they_were_asked_in(screen_harness: _ScreenHarness) -> None:
    seed_process_loop(loop_store.root(), time.time(), answered=True)
    page = screen_harness.page
    expect = playwright.async_api.expect
    await page.goto(screen_harness.base_url + "/process-loop")
    report = page.locator("#report-r-0024")
    await expect(report.get_by_role("heading")).to_contain_text("判断の依頼")

    await expect(page.locator("#process-loop-attention")).to_be_hidden()
    question = report.get_by_text(f"alpha 20261010-135045-001.md: {_QUESTION}")
    await expect(question).to_be_hidden()
    await report.locator("summary").click()
    await expect(question).to_be_visible()


@pytest.mark.asyncio(loop_scope="session")
async def test_open_screen_reloads_for_new_assets_once_nothing_typed_is_on_screen(
    screen_harness: _ScreenHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = screen_harness.page
    await page.goto(screen_harness.base_url + "/")
    await page.locator("#entry-list").wait_for(state="visible")
    await page.evaluate("window.openedBeforeUpdate = true")
    await page.locator("#search-input").fill("入力中")

    monkeypatch.setattr(assets, "ASSET_VERSION", "next")
    await page.evaluate("fetch(location.origin + '/process-loop').then(response => response.text())")
    await page.wait_for_timeout(500)
    assert await page.evaluate("window.openedBeforeUpdate === true")

    async with page.expect_event("load"):
        await page.locator("nav.app-nav").get_by_role("link", name="統括").click()
    await page.locator("#process-loop-status").get_by_text("未起動").wait_for()
    assert await page.evaluate("window.openedBeforeUpdate === undefined")
