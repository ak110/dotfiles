from __future__ import annotations

import ast
import pathlib

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_BROAD = {"ValueError", "RuntimeError", "Exception"}
_MIXED = {"OSError", "SubprocessError", "CalledProcessError", "Exception"}
_EXEMPT_REASONS = {
    "agent_toolkit/_agents_server/direct.py": "送ったか分からない要求の再送を止める案内を、原因より優先する",
    "agent_toolkit/_common/delivery_class.py": "次の操作を持つ例外は、前の節で受けている",
    "agent_toolkit/_agents_server/role_runtime.py": "例外の案内を引き継いだ上で、版の違いだけを優先する",
}


def _names(node: ast.expr | None) -> set[str]:
    if isinstance(node, ast.Tuple):
        return set().union(*(_names(item) for item in node.elts))
    if isinstance(node, (ast.Name, ast.Attribute)):
        return {ast.unparse(node).rpartition(".")[2]}
    return set()


def _overwrites(source: str) -> list[int]:
    lines = []
    for handler in ast.walk(ast.parse(source)):
        if not isinstance(handler, ast.ExceptHandler):
            continue
        names = _names(handler.type)
        if not (names & _BROAD and names & _MIXED):
            continue
        for call in (node for node in ast.walk(handler) if isinstance(node, ast.Call)):
            for keyword in call.keywords:
                if keyword.arg == "next_action" and "for_error" not in ast.unparse(keyword.value):
                    lines.append(call.lineno)
    return lines


def test_handlers_of_mixed_causes_never_replace_the_action_of_the_lower_layer() -> None:
    found = {}
    for path in _ROOT.rglob("*.py"):
        relative = path.relative_to(_ROOT).as_posix()
        if path.name.endswith("_test.py") or "_testing/" in relative or relative in _EXEMPT_REASONS:
            continue
        if lines := _overwrites(path.read_text(encoding="utf-8")):
            found[relative] = lines
    assert not found, "`next_action`には`for_error(error, hint=…)`の結果を渡す"


@pytest.mark.parametrize(
    ("caught", "action", "expected"),
    [
        ("(OSError, ValueError)", "'固定'", [4]),
        ("(OSError, ValueError)", "for_error(error, hint='手掛かり')", []),
        ("ValueError", "'原因が1つの案内'", []),
    ],
)
def test_overwriting_handlers_are_found(caught: str, action: str, expected: list[int]) -> None:
    source = f"try:\n    work()\nexcept {caught} as error:\n    report('理由', next_action={action})\n"
    assert _overwrites(source) == expected
