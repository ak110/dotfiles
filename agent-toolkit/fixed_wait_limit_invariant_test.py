"""試験が外部の処理の完了を固定の短い上限で待たないことを確かめる。

高負荷の統合時検証では、子プロセス・スレッド・サーバー・ブラウザの完了が10秒以下の固定の上限を超え、
試験全体の打ち切り（pytest-timeout）より先に揺れとして失敗する。完了はイベントで待ち、止まった場合の検出は試験全体の打ち切りに任せる。
上限内に完了しないことを確かめる否定の待ちは、負荷で合否が変わらないため対象外にする。

pyfltr: allow-comment
"""

import ast
import re

import pytest

from scripts.verification_scan_rules import scan_files

_EXTERNAL_WORK = re.compile(
    r"to_thread|run_in_executor|threading\.Thread|create_subprocess|subprocess\.|Popen|open_connection|open_unix|"
    r"start_server|service\.run\(|hypercorn|page\.|_owned_async_child|create_process"
)
_TEST_TIMEOUT_SECONDS = 10
_SCHEDULING_FLOOR_SECONDS = 1


def _limit(node: ast.Call) -> float | None:
    name = ast.unparse(node.func)
    if name == "asyncio.wait_for":
        value = next((keyword.value for keyword in node.keywords if keyword.arg == "timeout"), None)
        if value is None and len(node.args) > 1:
            value = node.args[1]
    elif name == "asyncio.timeout":
        value = node.args[0] if node.args else None
    else:
        return None
    if isinstance(value, ast.Constant) and isinstance(value.value, int | float) and not isinstance(value.value, bool):
        return float(value.value)
    return None


def _expects_timeout(ancestors: list[ast.AST]) -> bool:
    for ancestor in ancestors:
        if isinstance(ancestor, ast.With | ast.AsyncWith):
            for item in ancestor.items:
                text = ast.unparse(item.context_expr)
                if "raises" in text and "Timeout" in text:
                    return True
        if isinstance(ancestor, ast.Try) and any(
            handler.type is not None and "Timeout" in ast.unparse(handler.type) for handler in ancestor.handlers
        ):
            return True
    return False


def _violations(source: str) -> list[tuple[int, float]]:
    found: list[tuple[int, float]] = []
    if "wait_for(" not in source and "asyncio.timeout(" not in source:
        return found
    lines = source.splitlines()

    def visit(node: ast.AST, ancestors: list[ast.AST], external: bool) -> None:
        if not external and isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            external = bool(_EXTERNAL_WORK.search("\n".join(lines[node.lineno - 1 : node.end_lineno])))
        if isinstance(node, ast.Call):
            limit = _limit(node)
            if (
                limit is not None
                and limit > 0
                and (limit < _SCHEDULING_FLOOR_SECONDS or (external and limit <= _TEST_TIMEOUT_SECONDS))
                and not _expects_timeout(ancestors)
            ):
                found.append((node.lineno, limit))
        for child in ast.iter_child_nodes(node):
            visit(child, [*ancestors, node], external)

    visit(ast.parse(source), [], False)
    return found


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("async def t():\n    await asyncio.to_thread(f)\n    await asyncio.wait_for(e.wait(), 5)\n", [(3, 5.0)]),
        (
            "async def t():\n    p = await asyncio.create_subprocess_exec('x')\n"
            "    async with asyncio.timeout(3):\n        pass\n",
            [(3, 3.0)],
        ),
        ("async def t():\n    await asyncio.wait_for(e.wait(), timeout=0.1)\n", [(2, 0.1)]),
        (
            "async def t(page):\n    await page.goto('/')\n\n    async def handler():\n"
            "        await asyncio.wait_for(e.wait(), 5)\n",
            [(5, 5.0)],
        ),
        ("async def t():\n    await asyncio.wait_for(e.wait(), 5)\n", []),
        ("async def t():\n    await asyncio.to_thread(f)\n    await asyncio.wait_for(e.wait(), 30)\n", []),
        (
            "async def t():\n    await asyncio.to_thread(f)\n    with pytest.raises(TimeoutError):\n"
            "        await asyncio.wait_for(e.wait(), 0.1)\n",
            [],
        ),
        (
            "async def t():\n    await asyncio.to_thread(f)\n    try:\n        await asyncio.wait_for(e.wait(), 1)\n"
            "    except TimeoutError:\n        pass\n",
            [],
        ),
    ],
)
def test_detection_rules(source: str, expected: list[tuple[int, float]]) -> None:
    assert _violations(source) == expected


@pytest.mark.cpu_limit(
    3.0,
    reason="agent_toolkit配下の全ての試験ファイルのASTを走査し、任意の新規の待ちも検出する。",
)
def test_tests_do_not_wait_for_external_work_with_short_fixed_limits() -> None:
    violations = [
        f"{path.as_posix()}:{line}: 上限{limit:g}秒"
        for path in scan_files(__file__)
        for line, limit in _violations(path.read_text(encoding="utf-8"))
    ]
    assert not violations, (
        "試験が固定の短い上限で完了を待っている。上限を外して完了をイベントで待ち、"
        "止まった場合の検出は試験全体の打ち切り（pytest-timeout）に任せる:\n" + "\n".join(violations)
    )
