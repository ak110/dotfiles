from __future__ import annotations

import ast
import pathlib
import re

import pytest

_ROOT = pathlib.Path(__file__).parent
_NEXT_ACTION = "agent_toolkit._common.next_action"
_UNPREFIXED = {
    "_atk/outcome.py": "`失敗: `を付けて渡す",
    "_atk/check_dash.py": "atk run-scriptの検査",
    "_atk/verification_runner.py": "atk run-scriptの検査",
}
_NOTES = {
    "_agents_server/commands.py": "解析できない行の案内",
    "_agents_server/launch_runtime.py": "フックの起動部分",
    "_agents_server/logs_export.py": "出力に無い会話と、解析できない行の案内",
    "_atk/git_sync.py": "upstreamがない時の注記",
    "_atk/orchestrator.py": "モデルの候補の経過",
    "_atk/serve/cli.py": "atk serve",
    "_atk/wi/snapshot.py": "開始時集合を残せない時の案内",
}


def _callers(source: str) -> set[str]:
    if "next_action" not in source or not re.search(r"\breport(_unprefixed_failure)?\b", source):
        return set()
    tree = ast.parse(source)
    functions: dict[str, str] = {}
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == _NEXT_ACTION:
            functions.update({alias.asname or alias.name: alias.name for alias in node.names})
        elif isinstance(node, ast.ImportFrom) and node.module == "agent_toolkit._common":
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == "next_action")
    called: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id in functions:
            called.add(functions[node.func.id])
        elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id in modules:
            called.add(node.func.attr)
    return called


def test_only_listed_modules_report_without_the_failure_prefix() -> None:
    called = {
        path.relative_to(_ROOT).as_posix(): _callers(path.read_text(encoding="utf-8"))
        for directory in ("_atk", "_agents_server")
        for path in (_ROOT / directory).rglob("*.py")
        if not path.name.endswith("_test.py")
    }
    fix = "失敗は`_atk.outcome.report_failure`で報告する。接頭辞のない出力を残す時は、`NONZERO_RESULT_HELP`の案内も合わせる"
    assert {name for name, names in called.items() if "report_unprefixed_failure" in names} == set(_UNPREFIXED), fix
    assert {name for name, names in called.items() if "report" in names} == set(_NOTES), fix


@pytest.mark.parametrize(
    "source",
    [
        "from agent_toolkit._common.next_action import report_unprefixed_failure as fail\nfail('x', next_action='y')",
        "from agent_toolkit._common import next_action as n\nn.report_unprefixed_failure('x', next_action='y')",
    ],
)
def test_callers_are_found_through_import_names(source: str) -> None:
    assert _callers(source) == {"report_unprefixed_failure"}
