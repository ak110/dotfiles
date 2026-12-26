import json
import os
import pathlib
import re
import shlex
from collections.abc import Iterator

import playwright.sync_api
import pytest
from agent_toolkit._testing.isolation import restore_host_environment

from pytools import dirsize_test

pytestmark = pytest.mark.browser


@pytest.fixture(name="browser")
def _browser(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[playwright.sync_api.Browser]:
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


def _tile_files(titles: list[str]) -> int:
    groups = [re.search(r" の(?:ほか)?([\d,]+)件 計 ", title) for title in titles]
    return sum(int(match[1].replace(",", "")) if match else 1 for match in groups)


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
        assert _tile_files([tile["title"] for tile in areas]) == 125
        assert sum(tile["area"] for tile in areas) == pytest.approx(10000)
        for tile in areas:
            size = int(tile["title"].removesuffix(" B").rsplit(" ", 1)[1].replace(",", ""))
            assert tile["area"] == pytest.approx(10000 * size / 7674, rel=1e-5)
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


def test_map_work_does_not_grow_with_the_number_of_files(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    browser: playwright.sync_api.Browser,
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "file").write_bytes(b"x")
    dirsize_test.mock_uv(monkeypatch, tmp_path / "outside")
    output = tmp_path / "report"
    data = dirsize_test.run_report(monkeypatch, target, output)
    report = output / "report.html"
    html = report.read_text(encoding="utf-8")
    root, file = data["nodes"]
    nodes = json.dumps(data["nodes"])
    assert html.count(nodes) == 1
    with browser.new_context(viewport={"width": 1200, "height": 800}) as context:
        context.add_init_script("""
            window.layoutReads = 0;
            for (const name of ["clientWidth", "clientHeight"]) {
              const original = Object.getOwnPropertyDescriptor(Element.prototype, name).get;
              Object.defineProperty(Element.prototype, name, {get() { window.layoutReads += 1; return original.call(this); }});
            }
        """)
        page = context.new_page()
        for count in (2_000, 20_000):
            files = [{**file, "path": f"{target}/{index}"} for index in range(count)]
            report.write_text(html.replace(nodes, json.dumps([{**root, "size": count}, *files])), encoding="utf-8")
            page.goto(report.as_uri())
            playwright.sync_api.expect(page.locator("#count")).to_have_text(f"{count + 1}件（容量の降順）")
            titles = page.locator(".tile").evaluate_all("tiles => tiles.map(tile => tile.title)")
            assert len(titles) <= 1152 * 320 / (112 * 44) * 2
            assert _tile_files(titles) == count
            assert page.evaluate("layoutReads") <= 4


@pytest.mark.parametrize("width", [320, 600, 960, 1200])
def test_map_tiles_stay_readable_and_apart(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, browser: playwright.sync_api.Browser, width: int
) -> None:
    target = tmp_path / "target"
    for folder, sizes in {"large": [60_000, 9_000, *[20] * 300], "many": [30] * 500, "deep/only": [12_000]}.items():
        (target / folder).mkdir(parents=True)
        for index, size in enumerate(sizes):
            (target / folder / f"file-{index:03d}").write_bytes(b"x" * size)
    dirsize_test.mock_uv(monkeypatch, tmp_path / "outside")
    output = tmp_path / "report"
    dirsize_test.run_report(monkeypatch, target, output)
    with browser.new_context(viewport={"width": width, "height": 800}) as context:
        page = context.new_page()
        page.goto((output / "report.html").as_uri())
        tiles = page.locator(".tile").evaluate_all("""tiles => tiles.map(tile => {
            const box = tile.getBoundingClientRect(), size = tile.children[1];
            const map = tile.parentElement.getBoundingClientRect();
            return {title: tile.title,
              box: [box.left - map.left, box.top - map.top, box.right - map.left, box.bottom - map.top],
              map: [map.width, map.height], lines: [...tile.children].map(line => line.textContent),
              cut: tile.scrollHeight > tile.clientHeight || Boolean(size && size.scrollWidth > size.clientWidth)};
        })""")
    largest = next(tile for tile in tiles if tile["title"] == f"{target / 'large' / 'file-000'} 60,000 B")
    assert largest["lines"][:2] == ["file-000", "60,000 B"]
    assert any(tile["title"] == f"{target / 'many'} の500件 計 15,000 B" for tile in tiles)
    assert _tile_files([tile["title"] for tile in tiles]) == 803
    for index, tile in enumerate(tiles):
        left, top, right, bottom = tile["box"]
        assert not tile["cut"]
        assert tile["lines"] or right - left < 72 or bottom - top < 28
        assert left >= -0.5 and top >= -0.5 and right <= tile["map"][0] + 0.5 and bottom <= tile["map"][1] + 0.5
        for other in tiles[index + 1 :]:
            x, y, x2, y2 = other["box"]
            assert min(right, x2) - max(left, x) <= 0.5 or min(bottom, y2) - max(top, y) <= 0.5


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
        assert page.locator(".table-wrap").evaluate("(el) => el.scrollWidth <= el.clientWidth")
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
        page.keyboard.press("Tab")
        expect(page.get_by_role("region", name="パス別の容量の表")).to_be_focused()
        expect(page.locator(".tile")).to_have_text("sample.txt17 B")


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
        cell = page.get_by_role("cell").first
        for query in ("file", str(target / "FILE.txt")):
            page.get_by_label("パスを検索").fill(query)
            playwright.sync_api.expect(cell).to_have_text("FILE.txt / ファイル")


def test_table_shows_relative_paths_and_only_notable_states(tmp_path, monkeypatch, browser):
    target = tmp_path / "target"
    (target / "uv").mkdir(parents=True)
    (target / "uv" / "wheel").write_bytes(b"x" * 5)
    (target / "private").mkdir()
    dirsize_test.mock_uv(monkeypatch, target / "uv")
    output = tmp_path / "out"
    expect = playwright.sync_api.expect
    for heading_count in (2, 3):
        dirsize_test.run_report(monkeypatch, target, output, "--exclude", "private")
        with browser.new_context() as context:
            page = context.new_page()
            page.goto((output / "report.html").as_uri())
            expect(page.get_by_role("columnheader")).to_have_count(heading_count)
            texts = page.locator("#rows td:first-child").all_inner_texts()
            assert sorted(text.replace("\n", "|").split("|")[0] for text in texts) == [
                "private / 種類未取得",
                "uv / ディレクトリ",
                f"uv{os.sep}wheel / ファイル",
                "対象全体 / ディレクトリ",
            ]
            assert page.locator("#rows .note").all_inner_texts() == [
                "uvルート全体: 未使用キャッシュ・キャッシュ内のPython実行環境の整理。再取得が必要になる場合あり",
                "除外: 指定・既定の除外",
            ]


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
        expect(page.get_by_role("button", name="ダウンロード")).to_have_count(0)
        expect(page.get_by_text("候補を選択すると")).to_be_hidden()
