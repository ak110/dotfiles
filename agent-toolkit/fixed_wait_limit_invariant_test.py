"""試験と試験補助が外部の処理の完了を固定の短い上限で待たないことを確かめる。

高負荷の統合時検証では、子プロセス・スレッド・サーバー・ブラウザの完了が10秒以下の固定の上限を超え、
試験全体の打ち切り（pytest-timeout）より先に揺れとして失敗する。完了はイベントやブロッキング呼び出しで待ち、
止まった場合の検出は試験全体の打ち切りに任せる。
成功を指定する独立Python子プロセスは、cold起動とimportを含み15秒を超えた事例があるため30秒までを検出する。
上限内に完了しないことを確かめる否定の待ちと、タイムアウト例外を期待・捕捉する待ちは対象外にする。

pyfltr: allow-comment
"""

import ast
import bisect
import re

import pytest

from scripts.verification_scan_rules import scan_files

_EXTERNAL_WORK = re.compile(
    r"to_thread|run_in_executor|threading\.Thread|create_subprocess|subprocess\.|Popen|open_connection|open_unix|"
    r"start_server|service\.run\(|hypercorn|page\.|_owned_async_child|create_process"
)
_QUICK_CANDIDATE = re.compile(
    r"wait_for\(|asyncio\.timeout\(|\.(?:wait|join|communicate|acquire|poll)\(\s*[^)\s]|"
    r"\.get\([^)\n]*(?:timeout\s*=|(?:True|False)\s*,)|"
    r"subprocess\.(?:run|call|check_call|check_output)\("
)
# 上限の数値を持つ呼び出しは、このいずれかの形を本文に持つ。  pyfltr: allow-comment
_GAP = r"(?:[\s(]|#[^\n]*\n)*"
_LIMIT_CANDIDATE = re.compile(
    rf"timeout\s*={_GAP}[\d.]|\.\s*(?:wait|join|poll|timeout){_GAP}\({_GAP}[\d.]|"
    rf"wait_for|\.\s*get{_GAP}\({_GAP}(?:True|False)"
)
_SUBPROCESS_ATTRS = frozenset({"run", "call", "check_call", "check_output"})
_SYNC_ATTRS = frozenset({"wait", "join", "communicate", "acquire", "poll"})
_TEST_TIMEOUT_SECONDS = 10
_CHECKED_PYTHON_CHILD_TIMEOUT_SECONDS = 30
_SCHEDULING_FLOOR_SECONDS = 1


def _const_number(node: ast.AST | None) -> float | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, int | float) and not isinstance(node.value, bool):
        return float(node.value)
    return None


def _async_limit(node: ast.Call) -> float | None:
    func = node.func
    if not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name) or func.value.id != "asyncio":
        return None
    if func.attr == "wait_for":
        value = next((keyword.value for keyword in node.keywords if keyword.arg == "timeout"), None)
        if value is None and len(node.args) > 1:
            value = node.args[1]
        return _const_number(value)
    if func.attr == "timeout":
        return _const_number(node.args[0] if node.args else None)
    return None


def _is_checked_python_child(node: ast.Call) -> bool:
    if not isinstance(node.func, ast.Attribute) or node.func.attr != "run":
        return False
    args = node.args[0] if node.args else next((item.value for item in node.keywords if item.arg == "args"), None)
    if not isinstance(args, ast.List | ast.Tuple) or not args.elts:
        return False
    program = args.elts[0]
    check = next((item.value for item in node.keywords if item.arg == "check"), None)
    return (
        isinstance(program, ast.Attribute)
        and isinstance(program.value, ast.Name)
        and program.value.id == "sys"
        and program.attr == "executable"
        and isinstance(check, ast.Constant)
        and check.value is True
    )


def _sync_limit(node: ast.Call) -> tuple[float, str] | None:
    func = node.func
    if not isinstance(func, ast.Attribute):
        return None
    attr = func.attr
    if attr in _SUBPROCESS_ATTRS and isinstance(func.value, ast.Name) and func.value.id == "subprocess":
        value = next((keyword.value for keyword in node.keywords if keyword.arg == "timeout"), None)
        limit = _const_number(value)
        return (limit, "subprocess") if limit is not None else None
    if isinstance(func.value, ast.Name) and func.value.id in {"asyncio", "page"}:
        return None
    if attr in _SYNC_ATTRS:
        value = next((keyword.value for keyword in node.keywords if keyword.arg == "timeout"), None)
        if value is None and attr in {"wait", "join", "poll"} and node.args:
            value = node.args[0]
        limit = _const_number(value)
        return (limit, attr) if limit is not None else None
    if attr == "get":
        value = next((keyword.value for keyword in node.keywords if keyword.arg == "timeout"), None)
        if (
            value is None
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, bool)
        ):
            value = node.args[1]
        limit = _const_number(value)
        return (limit, "get") if limit is not None else None
    return None


def _expects_timeout(ancestors: list[ast.AST]) -> bool:
    for ancestor in ancestors:
        if isinstance(ancestor, ast.With | ast.AsyncWith):
            for item in ancestor.items:
                text = ast.unparse(item.context_expr)
                if ("raises" in text or "suppress" in text) and (
                    "Timeout" in text or "Empty" in text or "BrokenBarrier" in text
                ):
                    return True
        if isinstance(ancestor, ast.Try) and any(
            handler.type is not None and ("Timeout" in ast.unparse(handler.type) or "Empty" in ast.unparse(handler.type))
            for handler in ancestor.handlers
        ):
            return True
    return False


def _is_negated_or_polling(attr: str, limit: float, ancestors: list[ast.AST], next_stmt: ast.AST | None) -> bool:
    if not ancestors:
        return False
    parent = ancestors[-1]
    if (
        isinstance(parent, ast.UnaryOp)
        and isinstance(parent.op, ast.Not)
        and len(ancestors) >= 2
        and isinstance(ancestors[-2], ast.Assert)
    ):
        return True
    if attr == "wait" and limit <= 0.1 and isinstance(parent, ast.If) and any(isinstance(a, ast.While) for a in ancestors):
        return True
    if attr == "poll" and isinstance(parent, ast.If) and "EOFError" in ast.unparse(parent):
        return True
    return (
        attr == "join"
        and limit < _SCHEDULING_FLOOR_SECONDS
        and next_stmt is not None
        and "is_alive()" in ast.unparse(next_stmt)
    )


def _violations(source: str, *, helper_module: bool = False) -> list[tuple[int, float]]:
    found: list[tuple[int, float]] = []
    if not _QUICK_CANDIDATE.search(source):
        return found
    lines = source.splitlines()
    candidates: list[int] = []
    line = position = 0
    for match in _LIMIT_CANDIDATE.finditer(source):
        line += source.count("\n", position, match.end())
        position = match.end()
        candidates.append(line + 1)
    if not candidates:
        return found

    def has_candidate(stmt: ast.stmt) -> bool:
        start = min([stmt.lineno, *(decorator.lineno for decorator in getattr(stmt, "decorator_list", ()))])
        index = bisect.bisect_left(candidates, start)
        assert stmt.end_lineno is not None
        return index < len(candidates) and candidates[index] <= stmt.end_lineno

    def visit_block(stmts: list[ast.stmt], ancestors: list[ast.AST], external: bool) -> None:
        for index, stmt in enumerate(stmts):
            # 上限を持つ呼び出しを含まない文は、たどっても検出が増えない。  pyfltr: allow-comment
            if not has_candidate(stmt):
                continue
            next_stmt = stmts[index + 1] if index + 1 < len(stmts) else None
            visit(stmt, ancestors, external, next_stmt)

    def visit(node: ast.AST, ancestors: list[ast.AST], external: bool, next_stmt: ast.AST | None = None) -> None:
        if not external and isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            external = helper_module or bool(_EXTERNAL_WORK.search("\n".join(lines[node.lineno - 1 : node.end_lineno])))
        if isinstance(node, ast.Call):
            async_lim = _async_limit(node)
            if (
                async_lim is not None
                and async_lim > 0
                and (async_lim < _SCHEDULING_FLOOR_SECONDS or (external and async_lim <= _TEST_TIMEOUT_SECONDS))
                and not _expects_timeout(ancestors)
            ):
                found.append((node.lineno, async_lim))
            else:
                sync = _sync_limit(node)
                if sync is not None:
                    sync_lim, attr = sync
                    threshold = (
                        _CHECKED_PYTHON_CHILD_TIMEOUT_SECONDS
                        if attr == "subprocess" and _is_checked_python_child(node)
                        else _TEST_TIMEOUT_SECONDS
                    )
                    if (
                        0 < sync_lim <= threshold
                        and not _expects_timeout(ancestors)
                        and not _is_negated_or_polling(attr, sync_lim, ancestors, next_stmt)
                    ):
                        found.append((node.lineno, sync_lim))
        next_ancestors = [*ancestors, node]
        for field, value in ast.iter_fields(node):
            if isinstance(value, list) and value and all(isinstance(item, ast.stmt) for item in value):
                visit_block(value, next_ancestors, external)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, ast.AST):
                        visit(item, next_ancestors, external, next_stmt)
            elif isinstance(value, ast.AST):
                visit(value, next_ancestors, external, next_stmt if field != "body" else None)

    visit(ast.parse(source), [], helper_module)
    return found


@pytest.mark.parametrize(
    ("source", "helper_module", "expected"),
    [
        ("async def t():\n    await asyncio.to_thread(f)\n    await asyncio.wait_for(e.wait(), 5)\n", False, [(3, 5.0)]),
        (
            "async def t():\n    p = await asyncio.create_subprocess_exec('x')\n"
            "    async with asyncio.timeout(3):\n        pass\n",
            False,
            [(3, 3.0)],
        ),
        ("async def t():\n    await asyncio.wait_for(e.wait(), timeout=0.1)\n", False, [(2, 0.1)]),
        ("async def helper():\n    await asyncio.wait_for(e.wait(), timeout=5)\n", True, [(2, 5.0)]),
        ("async def t():\n    await asyncio.wait_for(e.wait(), 5)\n", False, []),
        ("async def t():\n    await asyncio.to_thread(f)\n    await asyncio.wait_for(e.wait(), 30)\n", False, []),
        (
            "async def t():\n    await asyncio.to_thread(f)\n    with pytest.raises(TimeoutError):\n"
            "        await asyncio.wait_for(e.wait(), 0.1)\n",
            False,
            [],
        ),
        ("def t():\n    assert event.wait(5)\n", False, [(2, 5.0)]),
        ("def t():\n    thread.join(timeout=10)\n", False, [(2, 10.0)]),
        ("def t():\n    subprocess.run(['echo'], timeout=10)\n", False, [(2, 10.0)]),
        ("def t():\n    assert peer.poll(5)\n", False, [(2, 5.0)]),
        ("def t():\n    assert not event.wait(0.2)\n", False, []),
        ("def t():\n    thread.join(0.2)\n    assert thread.is_alive()\n", False, []),
        ("def t():\n    while not done:\n        if stop.wait(0.01):\n            return\n", False, []),
        ("def t():\n    d = {'a': 1}\n    return d.get('a', 0)\n", False, []),
        ("def t():\n    subprocess.run(['echo'], timeout=30)\n", False, []),
        ("def t():\n    subprocess.run([sys.executable, 'cold.py'], timeout=15, check=True)\n", False, [(2, 15.0)]),
        ("def t():\n    subprocess.run(args=(sys.executable, 'probe.py'), timeout=30, check=True)\n", False, [(2, 30.0)]),
        ("def t():\n    subprocess.run([sys.executable, 'cold.py'], timeout=30, check=False)\n", False, []),
        ("def t():\n    subprocess.run(['git', 'status'], timeout=30, check=True)\n", False, []),
        ("def t():\n    subprocess.run([sys.executable, 'cold.py'], timeout=31, check=True)\n", False, []),
        (
            "def t():\n    with pytest.raises(subprocess.TimeoutExpired):\n"
            "        subprocess.run([sys.executable, 'sleep.py'], timeout=15, check=True)\n",
            False,
            [],
        ),
    ],
)
def test_detection_rules(source: str, helper_module: bool, expected: list[tuple[int, float]]) -> None:
    assert _violations(source, helper_module=helper_module) == expected


@pytest.mark.cpu_limit(
    3.0,
    reason="agent-toolkit配下の全試験と_testing補助モジュールのASTを走査し、非同期・同期の固定の短い待ちを検出する。",
)
def test_tests_do_not_wait_for_external_work_with_short_fixed_limits() -> None:
    violations: list[str] = []
    for kind, helper_module in (("source", False), ("testing", True), ("root-tests", False)):
        for path in scan_files(__file__, kind):
            for line, limit in _violations(path.read_text(encoding="utf-8"), helper_module=helper_module):
                violations.append(f"{path.as_posix()}:{line}: 上限{limit:g}秒")
    assert not violations, (
        "試験または試験補助が固定の短い上限で完了を待っている。上限を外して完了をイベントやブロッキング呼び出しで待ち、"
        "止まった場合の検出は試験全体の打ち切り（pytest-timeout）に任せる:\n" + "\n".join(violations)
    )
