from __future__ import annotations

import ast
import pathlib
import re

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_BROAD = {"ValueError", "RuntimeError", "Exception"}
_MIXED = {"OSError", "SubprocessError", "CalledProcessError", "Exception"}
_EXCEPT_CLAUSE = re.compile(r"\bexcept\b((?:#[^\n]*|[^:#])*):")
_EXEMPT_REASONS = {
    "agent_toolkit/_agents_server/direct.py": "送ったか分からない要求の再送を止める案内を、原因より優先する",
    "agent_toolkit/_common/delivery_class.py": "次の操作を持つ例外は、前の節で受けている",
    "agent_toolkit/_agents_server/role_runtime.py": "例外の案内を引き継いだ上で、バージョンの違いだけを優先する",
}


def _names(node: ast.expr | None) -> set[str]:
    if isinstance(node, ast.Tuple):
        return set().union(*(_names(item) for item in node.elts))
    if isinstance(node, (ast.Name, ast.Attribute)):
        return {ast.unparse(node).rpartition(".")[2]}
    return set()


def _mixes(clause: str) -> bool:
    return any(name in clause for name in _BROAD) and any(name in clause for name in _MIXED)


def _overwrites(source: str) -> list[int]:
    if "next_action" not in source or not any(_mixes(clause) for clause in _EXCEPT_CLAUSE.findall(source)):
        return []
    lines = []
    for handler in ast.walk(ast.parse(source)):
        if not isinstance(handler, ast.ExceptHandler):
            continue
        names = _names(handler.type)
        if not (names & _BROAD and names & _MIXED):
            continue
        for node in ast.walk(handler):
            lines += [action.lineno for action in _actions(node) if "for_error" not in ast.unparse(action)]
    return lines


def _actions(node: ast.AST) -> list[ast.expr]:
    if isinstance(node, ast.Dict):
        return [
            value
            for key, value in zip(node.keys, node.values, strict=True)
            if isinstance(key, ast.Constant) and key.value == "next_action"
        ]
    if not isinstance(node, ast.Call):
        return []
    place = {"with_next_action": 1, "next_action_line": 0}.get(ast.unparse(node.func).rpartition(".")[2])
    positional = [] if place is None else node.args[place : place + 1]
    return positional + [keyword.value for keyword in node.keywords if keyword.arg == "next_action"]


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
    ("caught", "statement", "expected"),
    [
        ("(OSError, ValueError)", "report('理由', next_action='固定')", [4]),
        ("(OSError, ValueError)", "print({'text': '理由', 'next_action': '固定'})", [4]),
        ("(OSError, ValueError)", "print(with_next_action('理由', '固定'))", [4]),
        ("(OSError, ValueError)", "report('理由', next_action=for_error(error, hint='手掛かり'))", []),
        ("(OSError, ValueError)", "print({'next_action': next_action_line(for_error(error))})", []),
        ("(\n    OSError,  # 注記: 通信\n    ValueError,\n)", "report('理由', next_action='固定')", [7]),
        ("ValueError", "report('理由', next_action='原因が1つの案内')", []),
    ],
)
def test_overwriting_handlers_are_found(caught: str, statement: str, expected: list[int]) -> None:
    assert _overwrites(f"try:\n    work()\nexcept {caught} as error:\n    {statement}\n") == expected
