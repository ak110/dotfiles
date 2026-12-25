import ast
import functools
import re

import pytest

from scripts.verification_scan_rules import scan_files

_CANDIDATE = re.compile(r"\.\s*(?:evaluate|evaluate_all|bounding_box)\s*\(")
_REPLACEMENTS = {"evaluate": "measure", "evaluate_all": "measure_all", "bounding_box": "measured_box"}
_MEASUREMENT = re.compile(
    r"\b(?:getBoundingClientRect|getClientRects|getComputedStyle|checkVisibility|elementFromPoint|"
    r"(?:scroll|client|offset)(?:Width|Height|Top|Left))\b"
)
_SCROLL_ASSIGNMENT = re.compile(r"\.scroll(?:Top|Left)\s*[-+]?=(?!=)[^;}]*")


def _is_page(owner: ast.expr) -> bool:
    name = owner.attr if isinstance(owner, ast.Attribute) else owner.id if isinstance(owner, ast.Name) else ""
    return name == "page" or name.endswith("_page")


@functools.cache
def _parse(source: str) -> ast.Module:
    return ast.parse(source)


def _scripts(source: str) -> dict[str, str]:
    return {
        target.id: ast.unparse(node.value)
        for node in ast.walk(_parse(source))
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _measures(script: ast.expr, scripts: dict[str, str]) -> bool:
    text = scripts.get(script.id, "") if isinstance(script, ast.Name) else ast.unparse(script)
    return _MEASUREMENT.search(_SCROLL_ASSIGNMENT.sub("", text)) is not None


def _violations(source: str, shared_scripts: dict[str, str]) -> list[tuple[int, str]]:
    if not _CANDIDATE.search(source):
        return []
    scripts = shared_scripts | _scripts(source)
    found = []
    for node in ast.walk(_parse(source)):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        attr = node.func.attr
        if attr not in _REPLACEMENTS or _is_page(node.func.value):
            continue
        script = next((item.value for item in node.keywords if item.arg == "expression"), None)
        script = node.args[0] if node.args else script
        if attr == "bounding_box" or (script is not None and _measures(script, scripts)):
            found.append((node.lineno, _REPLACEMENTS[attr]))
    return sorted(found)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("await row.evaluate('e => e.scrollWidth <= e.clientWidth')\n", [(1, "measure")]),
        ("await rows.evaluate_all('es => es.map(e => e.getBoundingClientRect().height)')\n", [(1, "measure_all")]),
        ("await page.locator('p').evaluate('e => e.checkVisibility()')\n", [(1, "measure")]),
        ("await row.bounding_box()\n", [(1, "measured_box")]),
        ("_WIDTH = 'e => e.offsetWidth'\nawait row.evaluate(_WIDTH)\n", [(2, "measure")]),
        ("await row.evaluate(SHARED)\n", [(1, "measure")]),
        ("await row.evaluate(expression='e => e.offsetWidth')\n", [(1, "measure")]),
        ("await body.evaluate('e => { e.scrollTop = 120; return e.scrollTop; }')\n", [(1, "measure")]),
        ("await body.evaluate('e => { e.scrollTop = e.scrollHeight; }')\n", []),
        ("await row.evaluate('e => e.click()')\n", []),
        ("await measure(row, 'e => e.scrollWidth')\n", []),
        ("await page.evaluate('() => document.documentElement.scrollWidth')\n", []),
        ("await harness.page.evaluate('() => document.documentElement.scrollWidth')\n", []),
    ],
)
def test_detection_rules(source: str, expected: list[tuple[int, str]]) -> None:
    assert _violations(source, {"SHARED": "'root => root.getClientRects().length'"}) == expected


@pytest.mark.cpu_limit(8.0, reason="画面の試験と試験補助の全体の構文木を走査し、補助を使わない測定を検出する。")
def test_screen_tests_measure_through_the_shared_helpers() -> None:
    sources = {path: path.read_text(encoding="utf-8") for kind in ("source", "testing") for path in scan_files(__file__, kind)}
    shared = {name: text for path in scan_files(__file__, "testing") for name, text in _scripts(sources[path]).items()}
    violations = [
        f"{path.as_posix()}:{line}: {helper}"
        for path, source in sources.items()
        for line, helper in _violations(source, shared)
    ]
    assert not violations, (
        "要素の大きさ・位置・見た目を、画面の描き直しと重なると外れた要素を測る呼び出しで測っている。"
        "各行に示した`_testing/serve_browser_layout_support.py`の補助を使う:\n" + "\n".join(violations)
    )
