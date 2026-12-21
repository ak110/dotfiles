"""画面の間隔・配置を部品に持たせる規約を、静的資産の全件で検査する。  pyfltr: allow-comment

部品へ移した画面は例外なしで検査し、移していない画面の既存の指定は許可リストで固定する。
"""

import pathlib

import pytest

from agent_toolkit._atk.serve import shell_routes
from agent_toolkit._testing import serve_layout_guard

# 部品へ移した要素と画面のファイル。許可リストにも残してはならない。 pyfltr: allow-comment
_MIGRATED = (
    "detail-scroll-actions",
    "dialog-message",
    "settings-host-failures p",
    "settings-host-failures button",
    "\tapp_wi_list.css\t",
    "\twi_feedback.js\t",
    "\twi_reference.js\t",
    "\twi_detail.js\t",
    "#screen-wi",
    "#screen-plans",
    "\tplans.js\t",
    "\tplans_preview.js\t",
    "detail-toolbar",
    "pane-search",
    "update-status",
    "\tapp_plans.css\t",
    "#screen-sessions",
    "\tsessions.js\t",
    "\tsessions_detail.js\t",
    ".session-",
    ".subagent",
    ".event",
    ".reading-tools",
    ".pane-item",
    ".browse-icon-action",
    "scroll-edges",
    "#screen-process-loop",
    "#process-loop",
    "#report-",
    "\tprocess_loop.js\t",
    "\tapp_process_loop.css\t",
    "process-loop-",
    ".markdown-body",
    ".uwi-",
    "\tapp_markdown.css\t",
    "\tapp_wi_dialogs.css\t",
    "#agents",
    "#screen-agents",
    "\tagents.js\t",
    "\tapp_agents.css\t",
    ".agent-row",
    ".agent-list",
    ".agent-action",
    "#settings",
    "\tapp_settings.css\t",
    "\tsettings_view.js\t",
    ".settings-",
    ".permission-",
    "#usage",
    "#screen-usage",
    "\tusage.js\t",
    "\tusage_display.js\t",
    "\tapp_monitoring.css\t",
    ".metric-",
    ".monitor-",
)


def test_static_assets_have_no_layout_outside_components_except_allowlist() -> None:
    actual = serve_layout_guard.violations()
    allowed = serve_layout_guard.read_allowlist()
    added = sorted((actual - allowed).elements())
    resolved = sorted((allowed - actual).elements())
    assert not added, "部品の外に間隔・配置・styleの直接操作が増えた。部品を使うか部品を広げて解消する:\n" + "\n".join(added)
    assert not resolved, (
        "許可リストに解消済みの行が残っている。`python -m agent_toolkit._testing.serve_layout_guard --shrink`で消す:\n"
        + "\n".join(resolved)
    )


def test_components_and_migrated_parts_have_no_allowlisted_layout() -> None:
    rows = list(serve_layout_guard.read_allowlist().elements())
    assert not [row for row in rows if row.split("\t")[1] == "app_ui.css"]
    assert not [row for row in rows if any(name in row for name in _MIGRATED)]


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
        ("@layer primitives { .a { gap: var(--space-2); } } @layer tokens { :root { --gap: 1px; } }", []),
        ("@layer screens { .a { color: red; } #b { color: red; } }", []),
    ],
)
def test_css_guard_reports_spacing_outside_components_and_id_placement(css: str, expected: list[tuple[str, ...]]) -> None:
    assert serve_layout_guard._css_violations("x.css", css) == expected  # noqa: SLF001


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


def test_shrink_removes_only_resolved_rows(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    static = tmp_path / "static"
    static.mkdir()
    (static / "a.css").write_text(".a { gap: 1px; } .b { gap: 1px; }", encoding="utf-8")
    allowlist = tmp_path / "allow.txt"
    allowlist.write_text(
        "# 見出し\ncss\ta.css\t(なし)\t.a\tspacing:gap\ncss\ta.css\t(なし)\t.gone\tspacing:gap\n", encoding="utf-8"
    )
    monkeypatch.setattr(serve_layout_guard, "STATIC", static)
    serve_layout_guard.shrink_allowlist(allowlist)
    assert allowlist.read_text(encoding="utf-8") == "# 見出し\ncss\ta.css\t(なし)\t.a\tspacing:gap\n"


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
