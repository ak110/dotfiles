import json
import os
import pathlib
import shlex
import subprocess
from collections.abc import Iterator
from typing import Any

import playwright.sync_api
import pytest
from agent_toolkit._testing.isolation import restore_host_environment

from pytools import dirsize_test

pytestmark = pytest.mark.browser


@pytest.fixture(name="browser")
def _browser(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[playwright.sync_api.Browser]:
    # ブラウザーの探索はdriver起動時に行われるため、その区間だけホスト環境へ戻す。
    with monkeypatch.context() as driver_environment:
        restore_host_environment(driver_environment)
        engine = playwright.sync_api.sync_playwright().start()
    try:
        browser = engine.chromium.launch()
        try:
            yield browser
        finally:
            browser.close()
    finally:
        engine.stop()


def test_cli_html_candidate_selection_download_and_search(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: playwright.sync_api.Browser,
) -> None:
    target = tmp_path / "fixture"
    target.mkdir()
    root = target / "uv ' $ cache"
    root.mkdir()
    (root / "archive").mkdir()
    (root / "archive" / "wheel").write_bytes(b"1" * 41)
    long_name = "長いパス" * 18
    (target / long_name).mkdir()
    for index in range(123):
        (target / long_name / f"project-{index:03d}").write_bytes(b"1" * (index + 1))
    hostile = "<img src=x onerror=alert(1)> & '" if os.name != "nt" else "& ' $ text"
    (target / hostile).write_bytes(b"1" * 7)
    calls = dirsize_test.mock_uv(monkeypatch, root)
    output = tmp_path / "report"
    data = dirsize_test.run_report(monkeypatch, target, output)
    with browser.new_context(accept_downloads=True, viewport={"width": 1000, "height": 800}) as context:
        page = context.new_page()
        errors: list[str] = []
        requests: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda request: requests.append(request.url))
        page.goto((output / "report.html").as_uri())
        expect = playwright.sync_api.expect
        expect(page.get_by_role("heading", name="容量レポート", exact=True)).to_be_visible()
        tile_style = page.locator(".tile").first
        expect(tile_style).to_have_css("font-size", "14px")
        page.locator("html").evaluate("(root) => { root.style.fontSize = '32px'; }")
        expect(tile_style).to_have_css("font-size", "28px")
        page.locator("html").evaluate("(root) => { root.style.removeProperty('font-size'); }")
        areas = page.locator(".tile").evaluate_all(
            "tiles => tiles.map(t => ({title:t.title, area:parseFloat(t.style.width)*parseFloat(t.style.height)}))"
        )
        assert len(areas) == 125
        assert sum(tile["area"] for tile in areas) == pytest.approx(10000)
        wheel = next(tile for tile in areas if tile["title"].startswith(str(root / "archive" / "wheel") + " "))

        assert wheel["area"] == pytest.approx(10000 * 41 / 7674, rel=1e-5)
        expect(page.get_by_role("status").first).to_contain_text("件")
        expect(page.get_by_role("button", name="Shellをダウンロード", exact=True)).to_be_disabled()
        expect(page.get_by_role("button", name="次のページ")).to_be_enabled()
        page.get_by_role("button", name="次のページ").click()
        expect(page.locator("#page")).to_have_text("2 / 2")
        page.get_by_label("パスを検索").fill(hostile)
        expect(page.get_by_role("row")).to_have_count(2)
        expect(page.get_by_role("cell").first).to_contain_text(hostile)
        expect(page.locator("img")).to_have_count(0)
        page.get_by_label("表示範囲").select_option("directory")
        expect(page.get_by_role("status").first).to_contain_text("一致するパスなし")
        page.get_by_label("パスを検索").fill("")
        expect(page.get_by_role("status").first).to_contain_text("件")
        choice = page.get_by_role("checkbox", name="uvキャッシュルート全体を選択")
        choice.focus()
        page.keyboard.press("Space")
        expect(choice).to_be_checked()
        expect(page.locator("#candidate-path")).to_have_text(str(root))
        expect(page.get_by_label("生成コマンドのプレビュー")).to_contain_text("--cache-dir")
        for label, suffix, encoding in [
            ("Shellをダウンロード", "sh", "utf-8"),
            ("PowerShellをダウンロード", "ps1", "utf-8-sig"),
        ]:
            with page.expect_download() as download_info:
                page.get_by_role("button", name=label, exact=True).click()
            download = download_info.value
            assert download.suggested_filename == f"uv-cache-prune.{suffix}"
            destination = tmp_path / download.suggested_filename
            download.save_as(destination)
            text = destination.read_text(encoding=encoding)
            if suffix == "sh":
                assert shlex.split(text.split("set -eu\n")[1]) == [
                    "uv",
                    "cache",
                    "prune",
                    "--no-config",
                    "--offline",
                    "--cache-dir",
                    str(root),
                ]
            else:
                assert text.replace("\n", "\r\n") == data["candidate"]["powershell"]
        choice.uncheck()
        expect(page.get_by_role("button", name="Shellをダウンロード", exact=True)).to_be_disabled()
        page.set_viewport_size({"width": 320, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors
        assert requests == [(output / "report.html").as_uri()]
    assert calls == [["uv", "cache", "dir", "--no-config"]]


def test_cli_html_paging_keeps_keyboard_operation_in_view(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: playwright.sync_api.Browser,
) -> None:
    target = tmp_path / ("deeply-nested-" * 5) / "fixture"
    target.mkdir(parents=True)
    for index in range(117):
        (target / f"project-{index:03d}-list.txt").write_bytes(b"x" * (index + 1))
    dirsize_test.mock_uv(monkeypatch, tmp_path / "outside")
    output = tmp_path / "report"
    dirsize_test.run_report(monkeypatch, target, output)

    with browser.new_context(viewport={"width": 320, "height": 840}) as context:
        page = context.new_page()
        page.goto((output / "report.html").as_uri())
        search = page.get_by_role("searchbox", name="パスを検索")
        scope = page.get_by_label("表示範囲")
        previous = page.get_by_role("button", name="前のページ")
        following = page.get_by_role("button", name="次のページ")
        number = page.locator("#page")
        rows = page.locator("#rows > tr")
        expect = playwright.sync_api.expect
        search.focus()
        for _ in range(3):
            page.keyboard.press("Tab")
            if following.evaluate("button => document.activeElement === button"):
                break
        expect(following).to_be_focused()
        for active, count, label in [(previous, 18, "2 / 2"), (following, 100, "1 / 2")]:
            page.keyboard.press("Enter")
            expect(rows).to_have_count(count)
            expect(number).to_have_text(label)
            expect(number).to_be_in_viewport(ratio=1)
            expect(active).to_be_focused()
            expect(active).to_be_enabled()
            expect(active).to_be_in_viewport(ratio=1)
            assert rows.last.get_by_role("cell").evaluate_all(
                """cells => cells.slice(0, 2).every(cell => {
                  const text = document.createRange();
                  text.selectNodeContents(cell);
                  const fragments = [...text.getClientRects()];
                  return fragments.length > 0 && fragments.every(rect => rect.top >= 0 && rect.bottom <= innerHeight);
                })"""
            )

        search.focus()
        page.keyboard.type("project-116")
        expect(search).to_be_focused()
        expect(rows).to_have_count(1)
        expect(number).to_have_text("1 / 1")
        expect(rows).to_contain_text(["project-116-list.txt"])
        scope.select_option("directory")
        expect(rows).to_have_count(0)


def test_cli_html_at_narrow_width_with_large_default_text(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: playwright.sync_api.Browser,
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "sample.txt").write_bytes(b"x" * 17)
    dirsize_test.mock_uv(monkeypatch, tmp_path / "outside")
    output = tmp_path / "report"
    data = dirsize_test.run_report(monkeypatch, target, output)
    expect = playwright.sync_api.expect
    with browser.new_context(viewport={"width": 390, "height": 780}) as context:
        page = context.new_page()
        cdp = context.new_cdp_session(page)
        code = page.get_by_text("uv cache prune", exact=True)
        sizes = []
        for standard, fixed in [(16, 13), (32, 26)]:
            cdp.send("Page.setFontSizes", {"fontSizes": {"standard": standard, "fixed": fixed}})
            page.goto((output / "report.html").as_uri())
            expect(page.locator("html")).to_have_css("font-size", f"{standard}px")
            sizes.append(code.evaluate("(el) => parseFloat(getComputedStyle(el).fontSize)"))
        assert sizes[0] >= 14 and sizes[1] > sizes[0]

        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        for control in (page.get_by_role("searchbox"), page.locator("label[for=search]")):
            box = control.bounding_box()
            assert box is not None and 0 <= box["x"] < box["x"] + box["width"] <= 390
        time = page.locator("#time")
        expect(time).to_have_text(f"取得時刻: {data['time']}")
        assert time.evaluate(
            "(el) => el.scrollWidth <= el.clientWidth && el.clientHeight > parseFloat(getComputedStyle(el).lineHeight)"
        )
        assert page.locator(".table-wrap").evaluate("(el) => el.scrollWidth > el.clientWidth")
        for _ in range(3):
            page.keyboard.press("Tab")
        expect(page.get_by_role("searchbox")).to_be_focused()
        page.keyboard.insert_text("sample")
        expect(page.get_by_role("cell").first).to_contain_text("sample.txt")
        expect(page.get_by_role("cell", name="17 B", exact=True)).to_be_visible()
        page.keyboard.insert_text("-missing")
        expect(page.locator("#count")).to_have_text("一致するパスなし。検索条件・表示範囲を変更する。")
        page.keyboard.press("Tab")
        expect(page.get_by_label("表示範囲")).to_be_focused()


def test_search_matches_ascii_path_with_turkish_locale(tmp_path, monkeypatch, browser):
    target = tmp_path / "target"
    target.mkdir()
    (target / "FILE.txt").write_text("fixture")
    dirsize_test.mock_uv(monkeypatch, tmp_path / "outside")
    output = tmp_path / "out"
    dirsize_test.run_report(monkeypatch, target, output)
    with browser.new_context(locale="tr-TR") as context:
        page = context.new_page()
        page.goto((output / "report.html").as_uri())
        assert page.evaluate("('FILE').toLocaleLowerCase()") == "fıle"
        page.get_by_label("パスを検索").fill("file")
        playwright.sync_api.expect(page.get_by_role("cell").first).to_contain_text("FILE.txt")


def test_cli_empty_html_has_no_candidate(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: playwright.sync_api.Browser,
) -> None:
    target = tmp_path / "empty"
    target.mkdir()
    dirsize_test.mock_uv(monkeypatch, tmp_path / "outside")
    output = tmp_path / "out"
    dirsize_test.run_report(monkeypatch, target, output)
    with browser.new_page() as page:
        page.goto((output / "report.html").as_uri())
        expect = playwright.sync_api.expect
        expect(page.locator("#total")).to_have_text("0 B")
        expect(page.locator("#map-empty")).to_contain_text("通常ファイルがない")
        expect(page.locator("#candidate-reason")).to_contain_text("生成可能な項目なし")
        expect(page.get_by_role("checkbox")).to_have_count(0)
        expect(page.get_by_role("button", name="Shellをダウンロード", exact=True)).to_be_disabled()


def test_cli_uv_failure_recovery_guidance_in_html(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: playwright.sync_api.Browser,
) -> None:
    original_lstat = pathlib.Path.lstat
    scenarios = [
        "absent",
        "timeout",
        "exit",
        "relative",
        "missing",
        "incomplete",
        "outside",
        "excluded",
        "excluded-child",
        "excluded-ancestor",
    ]
    with browser.new_page() as page:
        for scenario in scenarios:
            target = tmp_path / scenario
            target.mkdir()
            (target / "retained").write_bytes(b"1234")
            root = target / "container" / "uv" if scenario == "excluded-ancestor" else target / "uv"
            root.parent.mkdir(exist_ok=True)
            if scenario != "missing":
                root.mkdir()
                (root / "data").write_bytes(b"123")
            if scenario in {"incomplete", "excluded-child"}:
                (root / "bad").write_bytes(b"123")

            def query(
                command: list[str],
                *,
                scenario: str = scenario,
                root: pathlib.Path = root,
                **kwargs: Any,
            ) -> subprocess.CompletedProcess[str]:
                del kwargs
                assert command == ["uv", "cache", "dir", "--no-config"]
                if scenario == "absent":
                    raise FileNotFoundError("uv test double: absent")
                if scenario == "timeout":
                    raise subprocess.TimeoutExpired(command, 15)
                return subprocess.CompletedProcess(
                    command,
                    1 if scenario == "exit" else 0,
                    "relative\n" if scenario == "relative" else str(tmp_path if scenario == "outside" else root) + "\n",
                    "uv diagnostic <unavailable>" if scenario == "exit" else "",
                )

            def lstat(path: pathlib.Path, *, root: pathlib.Path = root, **kwargs: Any) -> Any:
                if path == root / "bad":
                    raise PermissionError("uv fixture: unreadable")
                return original_lstat(path, **kwargs)

            dirsize_test.mock_uv_command(monkeypatch, query)
            exclusions = {"excluded": "uv", "excluded-child": "uv/bad", "excluded-ancestor": "container"}
            extra = ("--exclude", exclusions[scenario]) if scenario in exclusions else ()
            output = tmp_path / (scenario + "-report")
            with monkeypatch.context() as boundary:
                if scenario == "incomplete":
                    boundary.setattr(pathlib.Path, "lstat", lstat)
                data = dirsize_test.run_report(monkeypatch, target, output, *extra, code=int(scenario == "incomplete"))
            assert data["candidate"] is None
            assert data["status"] == ("partial" if scenario == "incomplete" else "success")
            assert data["nodes"][0]["size"] == (4 if scenario in {"missing", "excluded", "excluded-ancestor"} else 7)
            page.goto((output / "report.html").as_uri())
            reason = page.locator("#candidate-reason")
            expect = playwright.sync_api.expect
            expect(reason).to_have_text("生成可能な項目なし: " + data["candidate_reason"])
            print(json.dumps({"scenario": scenario, "html_text": reason.inner_text()}, ensure_ascii=False))
            expect(page.get_by_role("checkbox")).to_have_count(0)
            expect(page.get_by_role("button", name="Shellをダウンロード", exact=True)).to_be_disabled()
            expect(page.locator("unavailable")).to_have_count(0)
            if scenario in {"outside", "excluded", "excluded-child", "excluded-ancestor"}:
                assert "再生成" not in data["candidate_reason"]
                continue
            expect(reason).to_contain_text("dirsize")
            expect(reason).to_contain_text("再生成")
            if scenario == "incomplete":
                expect(reason).to_contain_text("除外・未取得")
                expect(reason).to_contain_text("読み取り権限")
            else:
                expect(reason).to_contain_text("uv cache dir --no-config")
            if scenario == "absent":
                expect(reason).to_contain_text("uv --version")
            if scenario == "relative":
                expect(reason).to_contain_text("UV_CACHE_DIR")
            if scenario == "missing":
                root.mkdir()
                (root / "data").write_bytes(b"123")
            # 案内に沿って照会・取得境界を正常に戻し、同じCLIでレポートを再生成する。
            dirsize_test.mock_uv(monkeypatch, root)
            recovered = dirsize_test.run_report(monkeypatch, target, output)
            assert recovered["candidate"]["path"] == str(root)
            page.goto((output / "report.html").as_uri())
            expect(page.get_by_role("checkbox", name="uvキャッシュルート全体を選択")).to_be_visible()
