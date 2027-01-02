import argparse
import pathlib
import re

import playwright.async_api
import pytest

from agent_toolkit._atk.serve import runtime
from agent_toolkit._atk.wi import constants as wi_constants
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._atk.wi import show, uwi_thread
from agent_toolkit._testing.serve_browser_layout_support import measure, measured_box
from agent_toolkit._testing.serve_browser_support import (
    _at_viewport,
    _BrowserHarness,
    _fetch_json,
    _open_filters,
    _wait_connected,
)
from agent_toolkit._testing.serve_browser_transport import SEND_ATTEMPTS, lose_answers, routed_responses, wait_out_resends
from agent_toolkit._testing.serve_browser_wi_support import (
    _entry_path,
    _open_detail_more_if_needed,
    _wait_create_candidates,
)

pytestmark = [
    pytest.mark.browser,
]


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
async def test_work_item_hostile_html_keeps_text_without_execution_or_external_requests(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    hostile = (
        "安全な本文\n\n<script>window.__wiXss = 1</script>\n\n"
        '<img src="https://invalid.example/tracker" onerror="window.__wiXss = 2">\n\n'
        "[危険リンク](javascript:window.__wiXss=3)\n"
    )
    _entry_path(harness.root, "hostile.md").write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n" + hostile, encoding="utf-8"
    )
    page = harness.page
    requests: list[str] = []
    page.on("request", lambda request: requests.append(request.url))

    async def allow_local_only(route: playwright.async_api.Route) -> None:
        if route.request.url.startswith(harness.base_url + "/"):
            await route.continue_()
        else:
            await route.abort()

    await page.route("**/*", allow_local_only)
    await page.goto(harness.base_url + "/?filename=hostile.md")
    body = page.locator("#detail-content")
    await playwright.async_api.expect(body).to_contain_text("安全な本文")
    await playwright.async_api.expect(body).to_contain_text("<script>window.__wiXss = 1</script>")
    assert await body.locator("script, img, [onerror], [onload], a[href^='javascript:']").count() == 0
    assert await page.evaluate("window.__wiXss") is None
    assert any(url.endswith("/api/entries/hostile.md") for url in requests)
    assert all(url.startswith(harness.base_url + "/") for url in requests)


@pytest.mark.asyncio(loop_scope="session")
async def test_batch_input_error_shows_reason_and_fix_action(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")
    await page.get_by_role("button", name="新規追加").click()
    create_dialog = page.get_by_role("dialog", name="新規追加")
    await create_dialog.wait_for(state="visible")
    await create_dialog.locator("#create-kind").select_option("batch")
    invalid = "### broken.md [inbox]\n---\ntype: awi\n---\n\n対象リポジトリの無い本文\n"
    await create_dialog.locator("#create-content").fill(invalid)

    await create_dialog.get_by_role("button", name="追加").click()

    alert = create_dialog.get_by_role("alert").filter(has_text="項目を追加できませんでした")
    await playwright.async_api.expect(alert).to_be_visible()
    await playwright.async_api.expect(alert).to_contain_text("項目を追加できませんでした。")
    await playwright.async_api.expect(alert).to_contain_text("broken.md")
    await playwright.async_api.expect(alert).to_contain_text("次の操作: ")
    await playwright.async_api.expect(alert).to_contain_text("再投入する")
    await playwright.async_api.expect(create_dialog.locator("#create-content")).to_have_value(invalid)
    assert not _entry_path(harness.root, "broken.md").exists()


@pytest.mark.asyncio(loop_scope="session")
async def test_show_import_reports_missing_attachments_and_saved_items(
    browser_harness: _BrowserHarness, tmp_path_factory: pytest.TempPathFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path_factory.mktemp("source")
    original = "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n# 添付のある項目\n\nattachment:a.png\n"
    attached = {"attached.md": ("a.png", "b.png"), "another.md": ("a.png",)}
    for filename, names in attached.items():
        _entry_path(source, filename).write_text(original, encoding="utf-8")
        folder = source / "attachments" / pathlib.Path(filename).stem
        folder.mkdir(parents=True)
        for name in names:
            (folder / name).write_bytes(b"image")
    saved = _entry_path(browser_harness.root, "awi.md")
    _entry_path(source, saved.name).write_bytes(saved.read_bytes())
    args = argparse.Namespace(filenames=[*attached, saved.name], type=["all"], source=None, target_repo=None, skip_pull=True)
    capsys.readouterr()
    show.cmd_show(args, source)
    exported = capsys.readouterr().out

    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    notice = page.locator("#operation-notice-message")
    expect = playwright.async_api.expect
    for kind in ("batch", "awi"):
        await page.get_by_role("button", name="新規追加").click()
        await page.locator("#create-kind").select_option(kind)
        await page.locator("#create-content").fill(exported)
        await page.locator("#create-submit-button").click()
        await expect(notice).to_contain_text("同名の既存項目と保存内容が一致")
        await expect(notice.get_by_role("link", name=saved.name)).to_be_visible()
        if kind == "batch":
            await expect(notice).to_contain_text("未取り込みの添付")
            for filename, names in attached.items():
                await expect(notice).to_contain_text(f"{filename}（{len(names)}件）")
                await expect(notice.get_by_role("link", name=filename, exact=True)).to_have_count(1)
            assert (await notice.inner_text()).count("atk wi attach") == 1
            await page.get_by_role("button", name="操作通知を閉じる").click()
        else:
            await expect(notice).to_contain_text("取り込み0件。3件スキップ")
            await expect(notice).not_to_contain_text("取り込みました")
            await expect(notice).not_to_contain_text("atk wi attach")
        assert _entry_path(browser_harness.root, "attached.md").read_text(encoding="utf-8") == original


@pytest.mark.asyncio(loop_scope="session")
async def test_create_dialog_supports_batch_import_and_omitted_target_repo(
    browser_harness: _BrowserHarness,
) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")

    await page.get_by_role("button", name="新規追加").click()
    create_dialog = page.get_by_role("dialog", name="新規追加")
    await create_dialog.wait_for(state="visible")
    await create_dialog.locator("#create-kind").select_option("batch")
    await playwright.async_api.expect(create_dialog.locator("#create-repo-fields")).to_be_hidden()
    await playwright.async_api.expect(create_dialog.locator("#create-content-label")).to_have_text("show形式テキスト")
    batch_text = (
        "# awi\n## target_repo: batch/repo\n"
        "### imported.md [inbox]\n---\ntarget_repo: batch/repo\ntype: awi\n---\n\n一括取り込みの本文\n\n"
    )
    await create_dialog.locator("#create-content").fill(batch_text)
    async with page.expect_request("**/api/entries/batch") as batch_request_info:
        await create_dialog.get_by_role("button", name="追加").click()
    batch_request = await batch_request_info.value
    assert batch_request.post_data_json == {"text": batch_text}
    await create_dialog.wait_for(state="hidden")
    await page.get_by_role("status").filter(has_text="取り込み1件").wait_for(state="visible")
    await page.locator('.entry-select[data-key="imported.md"]').wait_for(state="visible")
    assert (_entry_path(harness.root, "imported.md")).read_text(encoding="utf-8") == (
        "---\nstate: inbox\ntarget_repo: batch/repo\ntype: awi\n---\n\n一括取り込みの本文\n"
    )
    before = {path: path.read_bytes() for path in harness.root.rglob("*.md")}
    status, repeated = await _fetch_json(page, "/api/entries/batch", {"text": batch_text})
    assert status == 201
    assert repeated["skipped"] == ["imported.md"]
    assert {path: path.read_bytes() for path in harness.root.rglob("*.md")} == before

    await _open_filters(page)
    await page.locator("#kind-filter").select_option("uwi")
    await page.locator("#search-input").fill("新しい項目を隠す条件")
    await playwright.async_api.expect(page.locator("#empty-state")).to_be_visible()
    await page.get_by_role("button", name="新規追加").click()
    await create_dialog.wait_for(state="visible")
    await playwright.async_api.expect(create_dialog.locator("#create-repo-fields")).to_be_visible()
    await playwright.async_api.expect(create_dialog.locator("#create-target")).to_have_value("")
    await create_dialog.locator("#create-content").fill(
        "---\ntarget_repo: github.com/frontmatter/repo\n---\n\nfrontmatter指定の本文"
    )
    async with page.expect_request(lambda request: request.url.endswith("/api/entries") and request.method == "POST"):
        await create_dialog.get_by_role("button", name="追加").click()
    await create_dialog.wait_for(state="hidden")
    assert harness.operations.add_calls[-1]["target_repo"] == wi_constants.UNDECIDED_REPO
    detail = page.locator("#detail-dialog")
    await playwright.async_api.expect(detail).to_be_hidden()
    await page.locator("#entry-list .entry-row").filter(has_text="frontmatter指定の本文").wait_for(state="visible")
    assert len(harness.operations.add_calls) == 1
    await playwright.async_api.expect(page.locator("#wi-mode-normal")).to_be_checked()
    await playwright.async_api.expect(page.locator("#kind-filter")).to_have_value("all")
    await playwright.async_api.expect(page.locator("#search-input")).to_have_value("")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.usefixtures("wi_creation_repositories")
async def test_create_dialog_auto_switches_show_format_to_batch(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.locator("#entry-list .entry-select").first.wait_for(state="visible")

    await page.get_by_role("button", name="新規追加").click()
    create_dialog = page.get_by_role("dialog", name="新規追加")
    await create_dialog.wait_for(state="visible")
    await create_dialog.locator("#create-kind").select_option("uwi")

    question_type = create_dialog.locator("#create-question-type")
    await playwright.async_api.expect(question_type).to_have_value("yes-no")
    assert await question_type.locator("option").evaluate_all("options => options.map(option => option.value)") == [
        "yes-no",
        "post-approval",
        "choice",
    ]
    await question_type.select_option("choice")
    await playwright.async_api.expect(create_dialog.locator("#choice-fields")).to_be_visible()
    await question_type.select_option("post-approval")
    await playwright.async_api.expect(create_dialog.locator("#choice-fields")).to_be_hidden()
    await create_dialog.locator("#create-target").select_option("github.com/ignored/repo")
    show_text = (
        "## target_repo: batch/repo\n"
        "### auto-imported.md [inbox]\n---\ntarget_repo: batch/repo\ntype: awi\n---\n\n自動切替の本文  \n"
    )
    await create_dialog.locator("#create-content").fill(show_text)
    async with page.expect_request(
        lambda request: request.url.endswith("/api/entries") and request.method == "POST"
    ) as request_info:
        await create_dialog.get_by_role("button", name="追加").click()
    request = await request_info.value
    request_body = request.post_data_json
    assert isinstance(request_body, dict)
    assert request_body["raw_text"] == show_text
    await create_dialog.wait_for(state="hidden")
    notice = page.get_by_role("status").filter(has_text="show形式のため一括登録")
    await notice.wait_for(state="visible")

    await playwright.async_api.expect(page.locator("#operation-notice-message")).to_have_text(
        re.compile(r"取り込み1件。.*使わなかった入力欄: 対象リポジトリ、回答形式$")
    )
    await page.locator('.entry-select[data-key="auto-imported.md"]').wait_for(state="visible")
    assert harness.operations.batch_calls[-1] == show_text
    assert (_entry_path(harness.root, "auto-imported.md")).read_text(encoding="utf-8") == (
        "---\nstate: inbox\ntarget_repo: batch/repo\ntype: awi\n---\n\n自動切替の本文  \n"
    )


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.usefixtures("wi_creation_repositories")
async def test_create_dialog_choice_validation_precedes_only_single_entry(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await _wait_create_candidates(page)
    await page.get_by_role("button", name="新規追加").click()
    dialog = page.get_by_role("dialog", name="新規追加")
    await dialog.locator("#create-kind").select_option("uwi")
    await dialog.locator("#create-question-type").select_option("choice")
    await playwright.async_api.expect(dialog.locator("label[for='create-choices']")).to_have_text("選択肢（1行1件）")
    await dialog.locator("#create-target").select_option("github.com/example/repo")
    await dialog.locator("#create-content").fill("質問の本文")
    choices = dialog.locator("#create-choices")
    await choices.fill("一択")
    await dialog.get_by_role("button", name="追加").click()
    await playwright.async_api.expect(dialog.locator("#create-choices-error")).to_have_text("選択肢を2件以上入力してください。")
    await playwright.async_api.expect(choices).to_be_focused()
    assert harness.operations.add_calls == []

    await choices.fill("第一\n第二")
    await playwright.async_api.expect(dialog.locator("#create-choices-error")).to_be_hidden()
    await playwright.async_api.expect(choices).not_to_have_attribute("aria-invalid", "true")
    async with page.expect_request(lambda request: request.url.endswith("/api/entries") and request.method == "POST") as info:
        await dialog.get_by_role("button", name="追加").click()
    single_payload = (await info.value).post_data_json
    assert isinstance(single_payload, dict)
    assert single_payload["choices"] == ["第一", "第二"]
    await dialog.wait_for(state="hidden")
    assert harness.operations.add_calls[-1]["messages"] == ["質問の本文"]
    created = page.locator("#entry-list .entry-row").filter(has_text="質問の本文").locator(".entry-select")
    await created.wait_for(state="visible")
    filename = await created.get_attribute("data-key")
    assert filename is not None
    saved = wi_frontmatter.parse_frontmatter(_entry_path(harness.root, filename).read_text(encoding="utf-8"))
    assert saved is not None
    metadata, body = saved
    assert metadata["type"] == "uwi"
    assert metadata["state"] == "inbox"
    assert metadata["target_repo"] == "github.com/example/repo"
    assert metadata["question_type"] == "choice"
    assert "choices" not in metadata
    assert "source" not in metadata
    thread = uwi_thread.parse(body)
    assert thread.title == "質問の本文"
    assert (thread.posts[0].author, thread.posts[0].kind) == (uwi_thread.AUTHOR_USER, uwi_thread.KIND_QUESTION)
    assert [choice.label for choice in thread.posts[0].choices] == ["第一", "第二"]

    await page.get_by_role("button", name="新規追加").click()
    await dialog.locator("#create-kind").select_option("uwi")
    await dialog.locator("#create-question-type").select_option("choice")
    show_text = (
        "## target_repo: batch/repo\n### pasted.md [inbox]\n---\ntarget_repo: batch/repo\ntype: awi\n---\n\n貼り付けた本文\n"
    )
    await dialog.locator("#create-content").fill(show_text)
    await playwright.async_api.expect(dialog.locator("#create-choices")).to_have_value("")
    await playwright.async_api.expect(dialog.locator("#create-mode-hint")).to_have_count(0)
    await playwright.async_api.expect(dialog.locator("#uwi-fields")).to_be_hidden()
    await playwright.async_api.expect(dialog.locator("#create-repo-fields")).to_be_hidden()
    await dialog.locator("#create-content").fill("単件の本文")
    await playwright.async_api.expect(dialog.locator("#uwi-fields")).to_be_visible()
    await dialog.locator("#create-content").fill(show_text)
    async with page.expect_request(lambda request: request.url.endswith("/api/entries") and request.method == "POST") as info:
        await dialog.get_by_role("button", name="追加").click()
    show_payload = (await info.value).post_data_json
    assert isinstance(show_payload, dict)
    assert show_payload["raw_text"] == show_text
    await dialog.wait_for(state="hidden")
    assert harness.operations.batch_calls[-1] == show_text
    assert (_entry_path(harness.root, "pasted.md")).read_text(encoding="utf-8") == (
        "---\nstate: inbox\ntarget_repo: batch/repo\ntype: awi\n---\n\n貼り付けた本文\n"
    )
    await page.locator('.entry-select[data-key="pasted.md"]').wait_for(state="visible")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.usefixtures("wi_creation_repositories")
async def test_create_dialog_show_text_after_preface_stays_single_entry(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    await page.goto(harness.base_url + "/")
    await page.get_by_role("button", name="新規追加").click()
    dialog = page.get_by_role("dialog", name="新規追加")
    await dialog.locator("#create-kind").select_option("uwi")
    await dialog.locator("#create-question-type").select_option("choice")
    await dialog.locator("#create-target").select_option("github.com/example/repo")
    await dialog.locator("#create-content").fill(
        "次の項目について確認したい。\n\n"
        "### pasted.md [inbox]\n---\ntarget_repo: batch/repo\ntype: awi\n---\n\n貼り付けた本文\n"
    )
    await playwright.async_api.expect(dialog.locator("#uwi-fields")).to_be_visible()
    await playwright.async_api.expect(dialog.locator("#create-repo-fields")).to_be_visible()
    await dialog.locator("#create-choices").fill("一択")
    await dialog.get_by_role("button", name="追加").click()
    await playwright.async_api.expect(dialog.locator("#create-choices-error")).to_have_text("選択肢を2件以上入力してください。")
    assert harness.operations.add_calls == []
    assert harness.operations.batch_calls == []


@pytest.mark.cpu_limit(
    1.75,
    reason=(
        "不正な入力欄へフォーカスが戻った直後に対応するエラーの全文が見え、本文をスクロールしてもヘッダー"
        "とフッターの位置は変わらない。実ブラウザーの観測とトレース回収が必要（CPU最大実測0.748"
        "秒）。"
    ),
)
@pytest.mark.asyncio(loop_scope="session")
async def test_invalid_input_focus_keeps_whole_error_in_dialog_body(browser_harness: _BrowserHarness) -> None:
    harness = browser_harness
    page = harness.page
    (_entry_path(harness.root, "long-entry.md")).write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n" + "長い先行本文\n\n" * 120,
        encoding="utf-8",
    )
    for width, height, input_height in [(320, 720, None), (1280, 900, 480)]:
        async with _at_viewport(page, width, height):
            await page.goto(harness.base_url + "/")
            await _wait_connected(page)
            for case in ("content", "choice", "both", "edit", "answer"):
                if case in {"content", "choice", "both"}:
                    await page.get_by_role("button", name="新規追加").click()
                    dialog = page.get_by_role("dialog", name="新規追加")
                    if case != "content":
                        await dialog.locator("#create-kind").select_option("uwi")
                        await dialog.locator("#create-question-type").select_option("choice")
                        await dialog.locator("#create-choices").fill("選択肢1")
                    if case == "choice":
                        await dialog.locator("#create-content").fill("確認する本文")
                    input_id = "create-choices" if case == "choice" else "create-content"
                    submit = "追加"
                else:
                    key = "long-entry.md" if case == "edit" else "question.md"
                    await page.locator(f'.entry-select[data-key="{key}"]').click()
                    dialog = page.locator("#detail-dialog")
                    if case == "edit":
                        await dialog.get_by_role("button", name="編集", exact=True).click()
                    input_id = "edit-content" if case == "edit" else "answer-input"
                    await dialog.locator(f"#{input_id}").fill("")
                    submit = "保存" if case == "edit" else "回答を保存"
                field = dialog.locator(f"#{input_id}")
                if input_height is not None:
                    await field.evaluate(
                        "(element, height) => { element.style.minHeight = '0'; element.style.height = `${height}px`; }",
                        input_height,
                    )
                await dialog.get_by_role("button", name=submit, exact=True).click()
                await playwright.async_api.expect(field).to_be_focused()
                await playwright.async_api.expect(field).to_have_attribute("aria-invalid", "true")
                if case == "both":
                    await playwright.async_api.expect(dialog.locator("#create-choices")).to_have_attribute(
                        "aria-invalid", "true"
                    )
                error = dialog.locator(f"#{input_id}-error")
                await playwright.async_api.expect(error).to_be_visible()

                metrics = await measure(
                    error,
                    """error => {
                  const body = error.closest('.dialog-body') || error.closest('.dialog-footer');
                  const bounds = body.getBoundingClientRect();
                  const message = error.getBoundingClientRect();
                  return {
                    top: message.top, bottom: message.bottom,
                    visibleTop: bounds.top + body.clientTop,
                    visibleBottom: bounds.top + body.clientTop + body.clientHeight
                  };
                }""",
                )
                assert metrics["top"] >= metrics["visibleTop"], (case, metrics)
                assert metrics["bottom"] <= metrics["visibleBottom"], (case, metrics)
                header = await measured_box(dialog.locator(".dialog-header"))
                footer = await measured_box(dialog.locator(".dialog-footer"))
                await dialog.locator(".dialog-body").evaluate("element => { element.scrollTop = 0; }")
                assert await measured_box(dialog.locator(".dialog-header")) == header
                assert await measured_box(dialog.locator(".dialog-footer")) == footer
                await field.evaluate("element => element.removeAttribute('style')")
                await dialog.locator("#detail-close-button, #create-close-button").click()
                await playwright.async_api.expect(dialog).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.usefixtures("wi_creation_repositories")
async def test_missing_target_repo_moves_focus_to_the_registered_choices(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.set_viewport_size({"width": 390, "height": 650})
    await page.goto(browser_harness.base_url + "/")
    await _wait_create_candidates(page)
    await page.get_by_role("button", name="新規追加").click()
    dialog = page.get_by_role("dialog", name="新規追加")
    content = dialog.locator("#create-content")
    target = dialog.locator("#create-target")
    hint = dialog.locator("#create-target-error")
    expect = playwright.async_api.expect
    await expect(target.locator("option").first).to_have_text("おまかせ")
    await dialog.locator("#create-kind").select_option("uwi")
    await expect(target.locator("option").first).to_have_text("選択してください")
    await content.fill("対象の選び直し")
    await dialog.get_by_role("button", name="追加", exact=True).click()
    await expect(hint).to_have_text("登録済みの対象リポジトリを選んでください。")
    await expect(hint).to_be_in_viewport()
    await expect(target).to_be_focused()
    await dialog.locator("#create-kind").select_option("awi")
    await expect(hint).to_be_hidden()
    await expect(target).not_to_have_attribute("aria-invalid", "true")
    await dialog.locator("#create-kind").select_option("uwi")
    await expect(content).to_have_value("対象の選び直し")
    await target.select_option("github.com/example/repo")
    await expect(hint).to_be_hidden()
    await dialog.get_by_role("button", name="追加", exact=True).click()
    await expect(dialog).to_be_hidden()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.usefixtures("wi_creation_repositories")
async def test_awi_without_a_chosen_repository_waits_for_its_destination(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    await page.goto(browser_harness.base_url + "/")
    await page.get_by_role("button", name="新規追加").click()
    dialog = page.get_by_role("dialog", name="新規追加")
    await dialog.locator("#create-content").fill("行き先を任せる依頼")
    await dialog.get_by_role("button", name="追加", exact=True).click()
    await expect(dialog).to_be_hidden()
    row = page.locator("#entry-list .entry-row").filter(has_text="行き先を任せる依頼")
    await expect(row).to_contain_text("対象は未定")
    await row.locator(".entry-select").click()
    detail = page.locator("#detail-dialog")
    await expect(detail.locator("#detail-metadata")).to_contain_text("対象は未定")
    await _open_detail_more_if_needed(page, "#destination-select")
    choice, change = detail.locator("#destination-select"), detail.locator("#settings-button")
    await expect(choice).to_have_value(wi_constants.UNDECIDED_REPO)
    await expect(change).to_be_disabled()
    await choice.select_option("github.com/example/repo")
    await change.click()
    await expect(row).not_to_contain_text("対象は未定")
    (saved,) = browser_harness.root.rglob(await row.locator(".entry-select").get_attribute("data-key") or "")
    assert "target_repo: github.com/example/repo" in saved.read_text(encoding="utf-8")


@routed_responses
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.usefixtures("wi_creation_repositories")
async def test_create_failure_is_visible_inside_open_dialog(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    await page.goto(browser_harness.base_url + "/")
    await _wait_create_candidates(page)

    async def fail_create(route: playwright.async_api.Route) -> None:
        await route.fulfill(status=500, json={"error": "追加処理に失敗しました"})

    await page.route("**/api/entries", fail_create)
    await page.get_by_role("button", name="新規追加").click()
    create_dialog = page.get_by_role("dialog", name="新規追加")
    await create_dialog.locator("#create-content").fill("新規本文")
    await create_dialog.locator("#create-target").select_option("github.com/example/repo")
    await create_dialog.get_by_role("button", name="追加").click()

    await playwright.async_api.expect(create_dialog.locator("#create-alert")).to_contain_text("追加処理に失敗しました")
    await playwright.async_api.expect(create_dialog.locator("#create-alert")).to_be_visible()
    await playwright.async_api.expect(create_dialog.locator("#create-content")).to_be_focused()
    await playwright.async_api.expect(page.locator("#operation-notice")).to_be_hidden()
    await page.unroute("**/api/entries", fail_create)


@routed_responses
@pytest.mark.parametrize("interruption", ["shutdown", "connection"])
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.usefixtures("wi_creation_repositories")
async def test_create_interrupted_by_shutdown_does_not_claim_failure(
    browser_harness: _BrowserHarness, interruption: str
) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    await page.clock.install()
    await page.goto(browser_harness.base_url + "/")
    await _wait_connected(page)
    await _wait_create_candidates(page)

    async def interrupt(route: playwright.async_api.Route) -> None:
        if route.request.method == "POST":
            assert (await route.fetch()).status == 201
            await route.fulfill(status=503, content_type="application/json", body=runtime.SHUTDOWN_RESPONSE_BODY)
        else:
            await route.continue_()

    if interruption == "shutdown":
        await page.route("**/api/entries", interrupt)
    else:
        await lose_answers(page, "**/api/entries", SEND_ATTEMPTS)
    await page.get_by_role("button", name="新規追加").click()
    dialog = page.get_by_role("dialog", name="新規追加")
    await dialog.locator("#create-content").fill("# 停止と重なった要望")
    await dialog.locator("#create-target").select_option("github.com/example/repo")
    submit = dialog.get_by_role("button", name="追加", exact=True)
    await submit.click()
    alert = dialog.locator("#create-alert")
    if interruption == "shutdown":
        await expect(alert).to_contain_text("終わっている場合があります")
        await expect(alert).to_contain_text("最新の内容を確かめ")
        await page.unroute("**/api/entries", interrupt)
    else:
        await wait_out_resends(page, alert, "確かめられません")
    await expect(alert).not_to_contain_text("できませんでした")
    await expect(dialog.locator("#create-content")).to_have_value("# 停止と重なった要望")

    def saved() -> list[pathlib.Path]:
        return [path for path in browser_harness.root.glob("20*/*/*.md") if "停止と重なった要望".encode() in path.read_bytes()]

    (first,) = saved()
    await browser_harness.restart()
    async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/entries")) as resent:
        await submit.press("Enter")
    assert (await resent.value).status == 409
    await expect(alert).to_contain_text("再起動したため")
    assert saved() == [first]


@pytest.mark.asyncio(loop_scope="session")
async def test_create_dialog_hands_focus_to_search_when_its_button_disappeared(browser_harness: _BrowserHarness) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    added = _entry_path(browser_harness.root, "20260101-000000-001.md")
    for width, height in [(1280, 800), (320, 640)]:
        async with _at_viewport(page, width, height):
            for path in browser_harness.root.glob("2*/*/*.md"):
                path.unlink()
            await page.goto(browser_harness.base_url + "/?view=search&status=all&period=all")
            await _wait_connected(page)
            button = page.locator("#empty-create-button")
            await expect(button).to_be_visible()
            await button.press("Enter")
            await expect(page.locator("#create-content")).to_be_focused()
            added.write_text("---\ntype: awi\nstate: inbox\ntarget_repo: example/repo\n---\n\n# 項目\n", encoding="utf-8")
            browser_harness.current_state.publish()
            await expect(page.locator("#entry-list .entry-select")).to_have_count(1)
            await expect(button).to_be_hidden()
            await page.keyboard.press("Escape")
            await expect(page.locator("#create-dialog")).to_be_hidden()
            await expect(page.locator("#search-input")).to_be_focused()


@pytest.mark.parametrize("query", ["/?view=waiting", "/?view=search&status=adopted&period=all&q=%E9%A0%85%E7%9B%AE"])
@pytest.mark.asyncio(loop_scope="session")
async def test_creation_keeps_the_shown_list_conditions(browser_harness: _BrowserHarness, query: str) -> None:
    page = browser_harness.page
    expect = playwright.async_api.expect
    await page.goto(browser_harness.base_url + query)
    await _wait_connected(page)
    mode = await page.locator('input[name="wi-display-mode"]:checked').input_value()
    conditions = await page.locator("#wi-effective-conditions").inner_text()
    before = page.url

    await page.locator("#create-button").click()
    await page.locator("#create-content").fill("# 条件を保って追加する項目")
    await page.locator("#create-submit-button").click()

    await expect(page.locator("#operation-notice-message")).to_contain_text("を追加しました。")
    await expect(page.locator("#entry-list")).to_have_attribute("aria-busy", "false")
    assert page.url == before
    await expect(page.locator('input[name="wi-display-mode"]:checked')).to_have_value(mode)
    await expect(page.locator("#wi-effective-conditions")).to_have_text(conditions)
    await expect(page.locator("#entry-list")).not_to_contain_text("条件を保って追加する項目")
    saved = [
        path
        for path in browser_harness.root.glob("2*/*/*.md")
        if "条件を保って追加する項目" in path.read_text("utf-8", errors="replace")
    ]
    assert len(saved) == 1
