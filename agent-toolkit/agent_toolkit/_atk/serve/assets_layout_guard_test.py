import pathlib

import pytest

from agent_toolkit._atk.serve import shell_routes
from agent_toolkit._testing import serve_layout_guard


def test_static_assets_have_no_layout_outside_components() -> None:
    found = sorted(serve_layout_guard.violations().elements())
    assert not found, "部品の外に間隔・配置・styleの直接操作がある。部品を使うか部品を広げて解消する:\n" + "\n".join(found)


def test_spacing_parts_are_shared_by_screens() -> None:
    found = serve_layout_guard.single_use_parts()
    assert not found, "1か所でしか使わない余白の部品がある。面と行の既存の型へ寄せる:\n" + "\n".join(found)


def _write_screen(root: pathlib.Path, css: str, html: str, python: str = "") -> pathlib.Path:
    static = root / "static"
    static.mkdir()
    (static / "app_ui.css").write_text(f"@layer components {{ {css} }}", encoding="utf-8")
    (static / "index.html").write_text(html, encoding="utf-8")
    (root / "views.py").write_text(python, encoding="utf-8")
    return static


@pytest.mark.parametrize(
    ("css", "html", "expected"),
    [
        (".ui-one { padding: 1px; }", '<p class="ui-one"></p>', ["ui-one"]),
        (".ui-one { padding: 1px; }", '<p class="ui-one"></p><p class="ui-one"></p>', []),
        (".ui-one { color: red; }", '<p class="ui-one"></p>', []),
        (".ui-dialog { padding: 1px; }", '<p class="ui-dialog"></p>', []),
        (
            '.ui-two[data-size="x"] { gap: 1px; }',
            '<p class="ui-two" data-size="x"></p><p class="ui-two"></p>',
            ["ui-two[data-size=x]"],
        ),
    ],
)
def test_guard_reports_spacing_parts_used_once(tmp_path: pathlib.Path, css: str, html: str, expected: list[str]) -> None:
    static = _write_screen(tmp_path, css, html)
    assert serve_layout_guard.single_use_parts(static) == expected


@pytest.mark.parametrize(
    ("html", "python", "expected"),
    [
        ("", """'<p class="ui-one"></p><p class="ui-one"></p>'""", []),
        ('<p class="ui-one"></p>', """'<p class="ui-one"></p>'""", []),
        ("", """'<p class="ui-one"></p>'""", ["ui-one"]),
    ],
)
def test_guard_counts_parts_written_by_the_server(tmp_path: pathlib.Path, html: str, python: str, expected: list[str]) -> None:
    static = _write_screen(tmp_path, ".ui-one { padding: 1px; }", html, python)
    assert serve_layout_guard.single_use_parts(static) == expected


def test_screens_use_only_defined_parts() -> None:
    found = serve_layout_guard.undefined_parts()
    assert not found, "CSSに定義がない部品を使っている。今ある部品へ替える:\n" + "\n".join(found)


def test_guard_reports_parts_without_a_definition(tmp_path: pathlib.Path) -> None:
    css = "/* .ui-gone */ .ui-one { color: red; }"
    static = _write_screen(tmp_path, css, '<p class="ui-one ui-lost"></p>', """'<p class="ui-gone"></p>'""")
    assert serve_layout_guard.undefined_parts(static) == ["ui-gone", "ui-lost"]


def test_static_assets_use_only_declared_layers() -> None:
    declared, used = serve_layout_guard.declared_layers(), serve_layout_guard.used_layers()
    assert declared == ("reset", "tokens", "base", "vendor", "primitives", "components", "screens")
    assert set(used) <= set(declared), sorted(set(used) - set(declared))
    assert used.get("vendor", set()) <= {"plans_preview.js"}
    assert "@layer vendor {" in shell_routes.served_css()


@pytest.mark.parametrize(
    ("css", "expected"),
    [
        ("@layer screens { .a { margin-left: 4px; } }", [("spacing", "x.css", "screens", ".a", "margin-left")]),
        (".a { gap: 3px; }", [("spacing", "x.css", "(なし)", ".a", "gap")]),
        (
            "@layer screens { @media (width <= 30rem) { .a { padding: 0; } } }",
            [("spacing", "x.css", "screens", "@media (width <= 30rem) .a", "padding")],
        ),
        (
            "@layer components { #x .a { display: grid; } }",
            [("id-placement", "x.css", "components", "#x .a", "display")],
        ),
        ("@layer screens { .a { color: red; } #b { color: red; } }", []),
    ],
)
def test_css_guard_reports_spacing_outside_components_and_id_placement(css: str, expected: list[tuple[str, ...]]) -> None:
    assert serve_layout_guard._css_violations("x.css", css) == expected  # noqa: SLF001


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("app_ui.css", []),
        ("app_events.css", []),
        ("app_settings.css", [("spacing", "app_settings.css", "components", ".a", "gap")]),
    ],
)
def test_screen_files_cannot_write_spacing_even_in_component_layers(name: str, expected: list[tuple[str, ...]]) -> None:
    css = "@layer primitives { .a { gap: var(--space-2); } } @layer tokens { :root { --gap: 1px; } }"
    found = serve_layout_guard._css_violations(name, css.replace("primitives", "components"))  # noqa: SLF001
    assert found == expected


@pytest.mark.parametrize(
    ("name", "line", "found"),
    [
        ("x.js", "row.style.paddingInlineStart = '1px';", True),
        ("x.js", "row.style.setProperty('--depth', 1);", True),
        ("x.js", "row.setAttribute('style', 'gap: 1px');", True),
        ("x.js", "row.innerHTML = '<span style=\"margin: 0\"></span>';", True),
        ("x.js", "const sheets = document.styleSheets;", False),
        ("x.js", "const style = getComputedStyle(row);", False),
        ("x.html", '<div style="gap: 1px"></div>', True),
        ("x.html", '<div class="ui-actions"></div>', False),
        ("x.js", "const style = document.createElement('style');", True),
        ("x.js", "sheet.insertRule('.a { color: red; }');", True),
        ("x.js", "document.adoptedStyleSheets = [sheet];", True),
        ("x.js", "panel.innerHTML = '<style>.a { color: red; }</style>';", True),
        ("x.js", "for (const style of node.querySelectorAll('style')) style.textContent = text;", False),
    ],
)
def test_script_guard_reports_direct_style(name: str, line: str, found: bool) -> None:
    assert bool(serve_layout_guard._script_violations(name, line)) is found  # noqa: SLF001


def test_served_css_has_no_rule_outside_layers() -> None:
    assert serve_layout_guard.unlayered_rules(shell_routes.served_css()) == []


@pytest.mark.parametrize(
    ("css", "expected"),
    [
        ("@layer a, b; @layer a { pre { line-height: 1; } } @layer b { @media (width <= 1px) { .x {} } }", []),
        ("@layer a { .x {} } pre { line-height: 125%; }", ["pre"]),
        ("@media (width <= 1px) { .x {} }", ["@media (width <= 1px)"]),
        ('@import url("a.css"); @layer a { .x {} }', ['@import url("a.css")']),
    ],
)
def test_unlayered_rules_reports_top_level_rules_outside_layers(css: str, expected: list[str]) -> None:
    assert serve_layout_guard.unlayered_rules(css) == expected
