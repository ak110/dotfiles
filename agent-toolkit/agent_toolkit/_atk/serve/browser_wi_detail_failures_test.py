import json
import re

import playwright.async_api
import pytest

from agent_toolkit._atk.serve.browser_settings_test import _screenshot
from agent_toolkit._testing.serve_browser_harness_support import (  # noqa: F401
    _browser_harness_fixture,
    _screen_harness_fixture,
)
from agent_toolkit._testing.serve_browser_layout_support import measure
from agent_toolkit._testing.serve_browser_support import (  # noqa: F401
    _at_viewport,
    _browser_fixture,
    _BrowserHarness,
)
from agent_toolkit._testing.serve_browser_transport import routed_responses
from agent_toolkit._testing.serve_browser_wi_support import _FREE_FORM_UWI, _entry_path

pytestmark = [pytest.mark.browser]

_STORAGE_LABEL = "/home/demo/projects/fixtures/wi/notes"
_REASON = "権限がありません"
_NEXT_ACTION = "編集できる状態にしてから再試行してください。"


async def _set_example_storage_label(route: playwright.async_api.Route) -> None:
    response = await route.fetch()
    html = await response.text()

    def set_label(match: re.Match[str]) -> str:
        bootstrap = json.loads(match[2])
        bootstrap["wi_root"] = _STORAGE_LABEL
        return match[1] + json.dumps(bootstrap, ensure_ascii=False) + match[3]

    altered, matches = re.subn(r'(id="serve-bootstrap" type="application/json">)(.*?)(</script>)', set_label, html)
    assert matches == 1
    await route.fulfill(response=response, body=altered)


@routed_responses
@pytest.mark.parametrize("answer", [False, True], ids=["body", "answer"])
@pytest.mark.asyncio(loop_scope="session")
async def test_detail_reason_and_action_precede_storage_in_browser(browser_harness: _BrowserHarness, answer: bool) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    path.write_text(_FREE_FORM_UWI, encoding="utf-8")
    url = f"{browser_harness.base_url}/?filename=target.md"
    await page.route(url, _set_example_storage_label)
    for width in [1280, 390]:
        async with _at_viewport(page, width, 840):
            await page.goto(url)
            detail = page.locator("#detail-dialog")
            await detail.wait_for(state="visible")
            if answer:
                route_pattern, field, submit, action = "**/api/entries/answer", "#answer-input", "#save-answer-button", "へ回答"
                await detail.locator(field).fill("合成の回答")
            else:
                await detail.locator("#detail-more summary").click()
                await detail.locator("#edit-button").click()
                route_pattern, field, submit, action = (
                    "**/api/entries/target.md",
                    "#edit-content",
                    "#save-entry-button",
                    "を保存",
                )
                await detail.locator(field).fill(_FREE_FORM_UWI + "\n合成の追記\n")

            async def fail_save(route: playwright.async_api.Route) -> None:
                if route.request.method in {"PUT", "POST"}:
                    await route.fulfill(status=403, json={"error": _REASON, "next_action": _NEXT_ACTION})
                else:
                    await route.continue_()

            await page.route(route_pattern, fail_save)
            await detail.locator(submit).click()
            alert = detail.locator("#detail-alert")
            expect = playwright.async_api.expect
            expected = (
                f"target.md{action}できませんでした。 {_REASON}。"
                f"次の操作: {_NEXT_ACTION} ［WI / browser-test / {_STORAGE_LABEL}］"
            )
            await expect(alert).to_have_text(expected)
            await expect(alert).to_be_in_viewport()
            await expect(detail.locator(field)).to_be_focused()
            await expect(detail.locator(field)).to_have_value("合成の回答" if answer else _FREE_FORM_UWI + "\n合成の追記\n")
            await expect(detail.locator(submit)).to_be_enabled()
            positions = await measure(
                alert.locator(":scope > span"),
                """(element, labels) => {
                  const text = element.firstChild;
                  return labels.map(label => {
                    const start = text.textContent.indexOf(label);
                    const range = document.createRange();
                    range.setStart(text, start);
                    range.setEnd(text, start + 1);
                    const {left, top} = range.getBoundingClientRect();
                    return [top, left];
                  });
                }""",
                [_REASON, "次の操作", "［WI /"],
            )
            assert positions[0] < positions[1] < positions[2]
            await expect(page.locator("#operation-notice")).to_be_hidden()
            if not answer:
                await detail.locator("#cancel-detail-edit-button").click()
                await expect(alert).to_be_hidden()
                assert path.read_text(encoding="utf-8") == _FREE_FORM_UWI


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_outside_detail_toast_keeps_api_location_prefix(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    url = f"{browser_harness.base_url}/?filename=missing-permission.md"
    await page.route(url, _set_example_storage_label)
    await page.route(
        "**/api/entries/missing-permission.md",
        lambda route: route.fulfill(status=403, json={"error": _REASON, "next_action": _NEXT_ACTION}),
    )
    await page.goto(url)
    await playwright.async_api.expect(page.locator("#detail-dialog")).to_be_hidden()
    await playwright.async_api.expect(page.locator("#operation-notice-message")).to_have_text(
        f"［WI / browser-test / {_STORAGE_LABEL} / missing-permission.md］{_REASON}。次の操作: {_NEXT_ACTION}"
    )


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_save_failure_notice_wraps_at_body_width_without_scroll(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    path = _entry_path(browser_harness.root, "target.md")
    path.write_text(_FREE_FORM_UWI, encoding="utf-8")
    url = f"{browser_harness.base_url}/?filename=target.md"
    await page.route(url, _set_example_storage_label)
    reason = "対象のWIは別の担当が更新済みのため、今回の変更は保存していません"
    next_action = "最新の内容を読み込み、変更を入れ直してから保存してください。"

    async def fail_save(route: playwright.async_api.Route) -> None:
        if route.request.method == "PUT":
            await route.fulfill(status=409, json={"error": reason, "next_action": next_action})
        else:
            await route.continue_()

    await page.route("**/api/entries/target.md", fail_save)
    for width, height in [(320, 640), (1280, 800)]:
        async with _at_viewport(page, width, height):
            await page.goto(url)
            detail = page.locator("#detail-dialog")
            await detail.wait_for(state="visible")
            await detail.locator("#detail-more summary").click()
            await detail.locator("#edit-button").click()
            await detail.locator("#edit-content").fill(_FREE_FORM_UWI + "\n合成の追記\n")
            await detail.locator("#save-entry-button").click()
            alert = detail.locator("#detail-alert")
            await playwright.async_api.expect(alert).to_contain_text(next_action)
            metrics = await measure(
                alert,
                """alert => {
                  const style = getComputedStyle(alert);
                  const content = alert.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
                  const lines = [...alert.querySelector('.ui-notice-text').getClientRects()];
                  const body = alert.closest('.dialog-body').getBoundingClientRect();
                  const box = alert.getBoundingClientRect();
                  return {
                    content,
                    widest: Math.max(...lines.map(line => line.width)),
                    lines: lines.length,
                    scrolls: alert.scrollHeight > alert.clientHeight + 1,
                    inside: box.top >= body.top - 1 && box.bottom <= body.bottom + 1,
                  };
                }""",
            )
            assert not metrics["scrolls"], metrics
            assert metrics["inside"], metrics
            assert metrics["widest"] >= metrics["content"] * 0.9, metrics
            await playwright.async_api.expect(alert.get_by_role("button", name="操作通知を閉じる")).to_be_visible()
            await _screenshot(page, f"wi-save-failure-{width}x{height}")
            cover = await measure(
                alert,
                """alert => {
                  const body = alert.closest('.dialog-body');
                  body.scrollTop = body.scrollHeight;
                  const gap = alert.getBoundingClientRect().top - body.getBoundingClientRect().top;
                  const [offset = 0, spread = 0] = (getComputedStyle(alert).boxShadow.match(/-?[\\d.]+px/g) ?? [])
                    .map(parseFloat).filter((_, index) => index === 1 || index === 3);
                  return {gap, covered: -offset + spread};
                }""",
            )
            assert cover["covered"] >= cover["gap"], cover
            await alert.get_by_role("button", name="操作通知を閉じる").click()
            await playwright.async_api.expect(alert).to_be_hidden()
            assert await page.evaluate("document.activeElement.id") in {"edit-content", "save-entry-button"}
