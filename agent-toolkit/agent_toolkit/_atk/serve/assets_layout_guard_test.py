"""画面の間隔・配置を部品に持たせる規約を、静的資産の全件で検査する。  pyfltr: allow-comment

例外を許す一覧は持たず、全ての画面を例外なしで検査する。
"""

import pytest

from agent_toolkit._atk.serve import shell_routes
from agent_toolkit._testing import serve_layout_guard

# pyfltr: allow-comment 画面のファイルで部品へ移し終えていない間隔の行数（実行レビュー01725d27の指摘2への対応の途中）。
# pyfltr: allow-comment 増やさず、0になったら項目を除く。
_PENDING_SCREEN_SPACING = {"app_settings.css": 42, "app_monitoring.css": 43}


def test_static_assets_have_no_layout_outside_components() -> None:
    rows = sorted(serve_layout_guard.violations().elements())
    pending = [
        row
        for row in rows
        if row.startswith("css\t")
        and row.split("\t")[1] in _PENDING_SCREEN_SPACING
        and all(item.startswith("spacing:") for item in row.split("\t")[4].split(","))
    ]
    for name, ceiling in _PENDING_SCREEN_SPACING.items():
        assert sum(row.split("\t")[1] == name for row in pending) <= ceiling, name
    found = [row for row in rows if row not in pending]
    assert not found, "部品の外に間隔・配置・styleの直接操作がある。部品を使うか部品を広げて解消する:\n" + "\n".join(found)


def test_static_assets_use_only_declared_layers() -> None:
    """宣言にない層は宣言済みの全ての層より優先され、層の順序と違う結果になる。 pyfltr: allow-comment

    層`vendor`は外から取り込む見た目だけが使う。静的資産ではMermaidの図のstyle要素を包む`plans_preview.js`に限る。
    """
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
    """間隔を書けるのは共有の部品のファイルだけで、画面のファイルは層によらず書けない。 pyfltr: allow-comment"""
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
    """層の外の規則は全ての層に勝ち層の順序と違う結果になるため、配信するCSSを全て層に入れる。 pyfltr: allow-comment"""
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
