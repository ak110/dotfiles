import ast
import re

import pytest

from scripts.verification_scan_rules import scan_files

_GAP = r"(?:\s|#[^\n]*\n)*"
_LIMIT = rf"{_GAP}(?!None\b)(?:\d|\.\d|_?[A-Z]|[a-z_]*(?:timeout|limit|seconds|delay))"
_CANDIDATE = re.compile(
    rf"wait_for\s*\(|to_thread\s*\(|fail_after|asyncio\.timeout|timeout\s*={_LIMIT}|\b(?:sleep|wait_for_timeout)\s*\(|"
    rf"\.\s*(?:wait|join|poll|result)\s*\({_LIMIT}|\.\s*(?:communicate|acquire)\s*\(|\.\s*get\s*\({_GAP}(?:True|False)\b|"
    rf"(?:monotonic|perf_counter|time)\(\)\s*[-+]|\+\s*[\w.()]{{0,60}}(?:monotonic|perf_counter|time)\(\)"
)
_SUBPROCESS_ATTRS = frozenset({"run", "call", "check_call", "check_output"})
_POSITIONAL_WAIT_ATTRS = frozenset({"wait", "join", "poll", "result"})
_SYNC_ATTRS = _POSITIONAL_WAIT_ATTRS | {"communicate", "acquire", "get", "wait_for"}
_DIAGNOSTIC_RUN = "run_with_timeout_diagnostics"
_TREE_RUN = "run_with_timeout"
_WAIT_ATTRS = _SUBPROCESS_ATTRS | _SYNC_ATTRS | {_DIAGNOSTIC_RUN, _TREE_RUN, "timeout", "fail_after", "wait_procs"}
_CHILD_ATTRS = frozenset({"subprocess", "communicate", _DIAGNOSTIC_RUN, _TREE_RUN})
_TIMEOUT_NAMES = ("Timeout", "Empty", "BrokenBarrier")
_LIMIT_SECONDS = 10
_CHILD_LIMIT_SECONDS = 20
_PYTHON_CHILD_LIMIT_SECONDS = 30
_SCHEDULING_FLOOR_SECONDS = 1


def _argument(node: ast.Call, name: str, position: int | None = None) -> ast.expr | None:
    value = next((keyword.value for keyword in node.keywords if keyword.arg == name), None)
    if value is None and position is not None and len(node.args) > position:
        return node.args[position]
    return value


def _threaded_call(node: ast.Call) -> ast.Call:
    func = node.func
    if (
        not isinstance(func, ast.Attribute)
        or func.attr != "to_thread"
        or not isinstance(func.value, ast.Name)
        or func.value.id != "asyncio"
        or not node.args
    ):
        return node
    return ast.Call(func=node.args[0], args=node.args[1:], keywords=node.keywords)


def _call_limit(node: ast.Call) -> tuple[ast.expr | None, str]:
    if isinstance(node.func, ast.Name):
        return (_argument(node, "timeout"), _DIAGNOSTIC_RUN) if node.func.id == _DIAGNOSTIC_RUN else (None, "")
    if not isinstance(node.func, ast.Attribute):
        return None, ""
    attr = node.func.attr
    if attr not in _WAIT_ATTRS:
        return None, ""
    owner = node.func.value.id if isinstance(node.func.value, ast.Name) else ""
    if attr in {_DIAGNOSTIC_RUN, _TREE_RUN}:
        return _argument(node, "timeout"), attr
    if owner == "asyncio":
        if attr == "wait_for":
            return _argument(node, "timeout", 1), attr
        if attr == "wait":
            return _argument(node, "timeout"), attr
        return (_argument(node, "delay", 0), attr) if attr == "timeout" else (None, "")
    if owner == "anyio":
        return (_argument(node, "delay", 0), "timeout") if attr == "fail_after" else (None, "")
    if owner == "psutil":
        return (_argument(node, "timeout", 1), "wait") if attr == "wait_procs" else (None, "")
    if owner == "subprocess":
        return (_argument(node, "timeout"), "subprocess") if attr in _SUBPROCESS_ATTRS else (None, "")
    if attr not in _SYNC_ATTRS or owner == "page":
        return None, ""
    if attr == "wait_for":
        return (_argument(node, "timeout", 1), "wait") if _argument(node, "predicate", 0) else (None, "")
    if attr == "get":
        blocking = bool(node.args) and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, bool)
        return _argument(node, "timeout", 1 if blocking else None), attr
    return _argument(node, "timeout", 0 if attr in _POSITIONAL_WAIT_ATTRS else 1), attr


def _is_clock(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    return node.func.attr in {"monotonic", "perf_counter"} or (
        node.func.attr == "time" and "loop" in ast.unparse(node.func.value)
    )


class _Source:
    def __init__(self, source: str) -> None:
        self.tree = ast.parse(source)
        self.nodes: list[ast.AST] = [self.tree]
        self.parents: dict[ast.AST, ast.AST] = {}
        for node in self.nodes:
            for field in node._fields:
                value = getattr(node, field, None)
                for child in value if isinstance(value, list) else (value,):
                    if isinstance(child, ast.AST) and child._fields:
                        self.parents[child] = node
                        self.nodes.append(child)
        self.constants = {
            target.id: node.value
            for node in self.tree.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name)
        }

    def number(self, node: ast.AST | None) -> float | None:
        if isinstance(node, ast.Name):
            node = self._default(node) or self.constants.get(node.id)
        if isinstance(node, ast.Name):
            node = self.constants.get(node.id)
        if isinstance(node, ast.Constant) and isinstance(node.value, int | float) and not isinstance(node.value, bool):
            return float(node.value)
        return None

    def _default(self, name: ast.Name) -> ast.expr | None:
        for scope in self.ancestors(name):
            if isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
                positional = [*scope.args.posonlyargs, *scope.args.args]
                defaults = [
                    *zip(reversed(positional), reversed(scope.args.defaults), strict=False),
                    *zip(scope.args.kwonlyargs, scope.args.kw_defaults, strict=True),
                ]
                return next((value for argument, value in defaults if argument.arg == name.id), None)
        return None

    def ancestors(self, node: ast.AST) -> list[ast.AST]:
        found = []
        while (parent := self.parents.get(node)) is not None:
            found.append(parent)
            node = parent
        return found

    def is_python_child(self, node: ast.Call) -> bool:
        args = _argument(node, "args", 0)
        if isinstance(args, ast.List | ast.Tuple) and args.elts and isinstance(args.elts[0], ast.Starred):
            args = args.elts[0].value
        if isinstance(args, ast.Name):
            args = self._assigned_value(args)
        if isinstance(args, ast.Call):
            return ast.unparse(args.func) in {"runner.children.argv", "children.argv", "child_atk.argv"}
        return isinstance(args, ast.List | ast.Tuple) and bool(args.elts) and ast.unparse(args.elts[0]) == "sys.executable"

    def _assigned_value(self, name: ast.Name) -> ast.expr | None:
        scope = next(
            ancestor
            for ancestor in self.ancestors(name)
            if isinstance(ancestor, ast.FunctionDef | ast.AsyncFunctionDef | ast.Module)
        )
        for statement in reversed(scope.body):
            if not isinstance(statement, ast.Assign) or statement.lineno >= name.lineno:
                continue
            if any(isinstance(target, ast.Name) and target.id == name.id for target in statement.targets):
                return statement.value
        return None

    def expects_timeout(self, node: ast.AST, attr: str) -> bool:
        asynchronous = attr in {"wait_for", "timeout"}
        names = ("TimeoutError",) if asynchronous else _TIMEOUT_NAMES
        if attr == _DIAGNOSTIC_RUN:
            names = ("Failed",)
        elif attr == _TREE_RUN:
            names = (*_TIMEOUT_NAMES, "ReclaimError")
        inner = node
        for ancestor in self.ancestors(node):
            if isinstance(ancestor, ast.With | ast.AsyncWith) and any(
                re.search(r"raises|suppress", text)
                and any(name in text for name in names)
                and not (asynchronous and "match=" in text)
                for text in (ast.unparse(item.context_expr) for item in ancestor.items)
            ):
                return True
            if isinstance(ancestor, ast.Try) and inner in ancestor.body:
                for handler in ancestor.handlers:
                    if handler.type is not None and any(name in ast.unparse(handler.type) for name in names):
                        return not any(
                            isinstance(inside, ast.Raise)
                            or (isinstance(inside, ast.Call) and ast.unparse(inside.func) == "pytest.fail")
                            for statement in handler.body
                            for inside in ast.walk(statement)
                        )
            inner = ancestor
        return False

    def is_negated_or_polling(self, node: ast.Call, attr: str, limit: float) -> bool:
        ancestors = self.ancestors(node)
        if _threaded_call(node) is not node and isinstance(ancestors[0], ast.Await):
            ancestors = ancestors[1:]
        parent = ancestors[0]
        if isinstance(parent, ast.UnaryOp) and isinstance(parent.op, ast.Not) and isinstance(ancestors[1], ast.Assert):
            return True
        if attr == "wait" and limit <= 0.1 and isinstance(parent, ast.If) and any(isinstance(a, ast.While) for a in ancestors):
            return True
        if attr == "poll" and isinstance(parent, ast.If) and "EOFError" in ast.unparse(parent):
            return True
        if attr != "join" or limit >= _SCHEDULING_FLOOR_SECONDS:
            return False
        body = getattr(ancestors[1], "body", [])
        following = body[body.index(parent) + 1 :][:1] if parent in body else []
        return any("is_alive()" in ast.unparse(statement) for statement in following)

    def range_limit(self, node: ast.For) -> float | None:
        iterator = node.iter
        if not isinstance(iterator, ast.Call) or not isinstance(iterator.func, ast.Name) or iterator.func.id != "range":
            return None
        count = self.number(iterator.args[0]) if len(iterator.args) == 1 else None
        if count is None:
            return None
        exits = False
        delay = 0.0
        pending: list[ast.AST] = list(node.body)
        while pending:
            item = pending.pop()
            if isinstance(item, ast.For | ast.AsyncFor | ast.While | ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
                continue
            if isinstance(item, ast.Break | ast.Return):
                exits = True
            if isinstance(item, ast.Call) and isinstance(item.func, ast.Name | ast.Attribute):
                name = item.func.id if isinstance(item.func, ast.Name) else item.func.attr
                if name == "sleep":
                    delay += self.number(_argument(item, "delay", 0)) or 0
                elif name == "wait_for_timeout":
                    delay += (self.number(_argument(item, "timeout", 0)) or 0) / 1000
            pending.extend(ast.iter_child_nodes(item))
        return count * delay if exits else None

    def elapsed_limit(self, node: ast.Assert) -> float | None:
        compared = node.test
        if (
            not isinstance(compared, ast.Compare)
            or not isinstance(compared.ops[0], ast.Lt | ast.LtE)
            or not isinstance(compared.left, ast.BinOp)
            or not isinstance(compared.left.op, ast.Sub)
            or not _is_clock(compared.left.left)
        ):
            return None
        return self.number(compared.comparators[0])

    def deadline_limit(self, node: ast.Assign) -> float | None:
        value, target = node.value, node.targets[0]
        if not isinstance(value, ast.BinOp) or not isinstance(value.op, ast.Add) or not isinstance(target, ast.Name):
            return None
        if _is_clock(value.left):
            limit = self.number(value.right)
        elif _is_clock(value.right):
            limit = self.number(value.left)
        else:
            return None
        scope = next(
            ancestor
            for ancestor in self.ancestors(node)
            if isinstance(ancestor, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.Module)
        )
        for use in ast.walk(scope):
            if not isinstance(use, ast.Name) or use.id != target.id or not isinstance(use.ctx, ast.Load):
                continue
            loops = [ancestor for ancestor in self.ancestors(use) if isinstance(ancestor, ast.While | ast.For)]
            if not loops:
                continue
            loop, compared = loops[0], self.parents[use]
            observing = (
                isinstance(loop, ast.While)
                and compared is loop.test
                and not any(isinstance(inner, ast.Break | ast.Return) for inner in ast.walk(loop))
            )
            if not observing:
                return limit
        return None


def _violations(source: str) -> list[tuple[int, float]]:
    if not _CANDIDATE.search(source):
        return []
    parsed = _Source(source)
    found: list[tuple[int, float]] = []
    for node in parsed.nodes:
        if isinstance(node, ast.Assign | ast.For | ast.Assert):
            if isinstance(node, ast.Assign):
                limit = parsed.deadline_limit(node)
            else:
                limit = parsed.range_limit(node) if isinstance(node, ast.For) else parsed.elapsed_limit(node)
            if limit is not None and 0 < limit <= _LIMIT_SECONDS:
                found.append((node.lineno, limit))
        elif isinstance(node, ast.Call):
            called = _threaded_call(node)
            expression, attr = _call_limit(called)
            limit = parsed.number(expression)
            threshold = _LIMIT_SECONDS
            if attr in _CHILD_ATTRS:
                python_child = attr != "communicate" and parsed.is_python_child(called)
                threshold = _PYTHON_CHILD_LIMIT_SECONDS if python_child else _CHILD_LIMIT_SECONDS
            if (
                limit is not None
                and 0 < limit <= threshold
                and not parsed.expects_timeout(node, attr)
                and not parsed.is_negated_or_polling(node, attr, limit)
            ):
                found.append((node.lineno, limit))
    return sorted(found)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("async def t():\n    await asyncio.wait_for(e.wait(), 5)\n", [(2, 5.0)]),
        ("async def t():\n    async with asyncio.timeout(3):\n        pass\n", [(2, 3.0)]),
        ("async def t():\n    await asyncio.wait_for(e.wait(), timeout=0.1)\n", [(2, 0.1)]),
        ("async def t():\n    await asyncio.wait_for(e.wait(), 30)\n", []),
        ("async def t():\n    assert not await asyncio.wait_for(f(), 5)\n", [(2, 5.0)]),
        ("async def t():\n    with pytest.raises(TimeoutError):\n        await asyncio.wait_for(e.wait(), 0.1)\n", []),
        ("def t():\n    try:\n        p.wait(5)\n    except subprocess.TimeoutExpired:\n        p.kill()\n", []),
        ("def t():\n    try:\n        f()\n    except subprocess.TimeoutExpired:\n        p.wait(5)\n", [(5, 5.0)]),
        (
            "async def t():\n    try:\n        await asyncio.wait_for(f(), 5)\n    except TimeoutError:\n        raise E\n",
            [(3, 5.0)],
        ),
        (
            "async def t():\n    with pytest.raises(TimeoutError, match='x'):\n        await asyncio.wait_for(f(), 1)\n",
            [(3, 1.0)],
        ),
        ("_WAIT = 5\ndef t():\n    assert event.wait(_WAIT)\n", [(3, 5.0)]),
        ("def t():\n    thread.join(timeout=10)\n", [(2, 10.0)]),
        ("self._changed.wait_for(lambda: ready, timeout=10)", [(1, 10.0)]),
        ("condition.wait_for(ready, 11)", []),
        ("locator.wait_for(state='attached', timeout=10)", []),
        ("subprocess_diagnostics.run_with_timeout_diagnostics([sys.executable], timeout=30)", [(1, 30.0)]),
        ("run_with_timeout_diagnostics(runner.children.argv(args), timeout=20)", [(1, 20.0)]),
        ("cmd = [sys.executable]\nrun_with_timeout_diagnostics([*cmd, '--list'], timeout=30)", [(2, 30.0)]),
        ("run_with_timeout_diagnostics([sys.executable], timeout=31)", []),
        ("run_with_timeout_diagnostics(['echo'], timeout=30)", []),
        ("with pytest.raises(Failed):\n    run_with_timeout_diagnostics([sys.executable], timeout=0.3)", []),
        ("def t():\n    subprocess.run(['echo'], timeout=20)\n", [(2, 20.0)]),
        ("def t():\n    process.communicate(timeout=20)\n", [(2, 20.0)]),
        ("def t():\n    process.communicate(timeout=21)\n", []),
        ("def t():\n    process_tree.run_with_timeout(['echo'], timeout=20)\n", [(2, 20.0)]),
        ("def t():\n    process_tree.run_with_timeout([sys.executable], timeout=30)\n", [(2, 30.0)]),
        ("with pytest.raises(process_tree.ReclaimError):\n    process_tree.run_with_timeout(['echo'], timeout=1)", []),
        ("def t():\n    assert peer.poll(5)\n", [(2, 5.0)]),
        ("def t():\n    q.get(True, 5)\n", [(2, 5.0)]),
        ("def t():\n    assert not event.wait(0.2)\n", []),
        ("async def t():\n    assert await asyncio.to_thread(event.wait, 5)\n", [(2, 5.0)]),
        ("async def t():\n    await asyncio.to_thread(process.wait, timeout=2)\n", [(2, 2.0)]),
        ("async def t():\n    await asyncio.to_thread(lock.acquire, True, 5)\n", [(2, 5.0)]),
        ("async def t():\n    await asyncio.to_thread(lock.acquire, timeout=5)\n", [(2, 5.0)]),
        ("async def t():\n    await asyncio.to_thread(p.communicate, None, 5)\n", [(2, 5.0)]),
        ("async def t():\n    await asyncio.to_thread(p.communicate, timeout=5)\n", [(2, 5.0)]),
        ("async def t():\n    await asyncio.to_thread(p.communicate, data)\n", []),
        ("async def t():\n    assert not await asyncio.to_thread(lock.acquire, True, 5)\n", []),
        (
            "async def t():\n    with pytest.raises(subprocess.TimeoutExpired):\n        await asyncio.to_thread(p.communicate, None, 5)\n",
            [],
        ),
        ("async def t():\n    await asyncio.to_thread(event.wait)\n", []),
        ("async def t():\n    await asyncio.to_thread(event.wait, 30)\n", []),
        ("async def t():\n    assert not await asyncio.to_thread(event.wait, 0.2)\n", []),
        ("async def t():\n    with pytest.raises(queue.Empty):\n        await asyncio.to_thread(q.get, timeout=1)\n", []),
        ("def t():\n    thread.join(0.2)\n    assert thread.is_alive()\n", []),
        ("def t():\n    while not done:\n        if stop.wait(0.01):\n            return\n", []),
        ("def t():\n    d = {'a': 1}\n    return d.get('a', 0)\n", []),
        ("def t():\n    subprocess.run(['echo'], timeout=30)\n", []),
        ("def t():\n    subprocess.run([sys.executable, 'cold.py'], timeout=15, check=True)\n", [(2, 15.0)]),
        ("def t():\n    subprocess.run(args=(sys.executable, 'probe.py'), timeout=30, check=True)\n", [(2, 30.0)]),
        ("def t():\n    subprocess.run([sys.executable, 'cold.py'], timeout=30, check=False)\n", [(2, 30.0)]),
        ("def t():\n    subprocess.run([sys.executable, 'cold.py'], timeout=31, check=True)\n", []),
        (
            "def t():\n    end = time.monotonic() + 5\n    while not done() and time.monotonic() < end:\n        pass\n",
            [(2, 5.0)],
        ),
        ("def t():\n    end = 5 + loop.time()\n    while not done():\n        assert loop.time() < end\n", [(2, 5.0)]),
        (
            "def t():\n    end = time.monotonic() + 1\n    while time.monotonic() < end:\n        if f():\n            break\n",
            [(2, 1.0)],
        ),
        ("def t():\n    end = time.monotonic() + 1\n    while time.monotonic() < end:\n        assert not done()\n", []),
        ("def t():\n    end = time.monotonic() + 30\n    while not done():\n        assert time.monotonic() < end\n", []),
        (
            "async def until(done, *, timeout: float = 5.0):\n    end = loop.time() + timeout\n"
            "    while not done():\n        assert loop.time() < end\n",
            [(2, 5.0)],
        ),
        ("def t():\n    future.result(timeout=5)\n", [(2, 5.0)]),
        ("def t():\n    future.result(5)\n", [(2, 5.0)]),
        ("async def t():\n    with anyio.fail_after(3):\n        await e.wait()\n", [(2, 3.0)]),
        ("async def t():\n    await asyncio.wait({task}, timeout=2)\n", [(2, 2.0)]),
        ("def t():\n    psutil.wait_procs(children, timeout=5)\n", [(2, 5.0)]),
        ("def t():\n    now = loop.time() + 0.1\n    clock.setattr(loop, 'time', lambda: now)\n", []),
        ("def t():\n    assert time.monotonic() - started < 3, 'x'\n", [(2, 3.0)]),
        ("_MAX = 10\nasync def t():\n    assert asyncio.get_running_loop().time() - started <= _MAX\n", [(3, 10.0)]),
        ("def t():\n    assert time.monotonic() - started < 11\n", []),
        ("def t():\n    assert time.monotonic() - started >= 3\n", []),
        ("def t():\n    product.call(deadline=time.monotonic() + 5)\n", []),
        ("for _ in range(200):\n    if ready: break\n    time.sleep(0.05)", [(1, 10.0)]),
        ("async def t():\n    for _ in range(20):\n        if ready: return\n        await asyncio.sleep(0.01)", [(2, 0.2)]),
        ("for _ in range(10):\n    if ready: break\n    page.wait_for_timeout(100)", [(1, 1.0)]),
        ("for _ in range(101):\n    if ready: break\n    page.wait_for_timeout(100)", []),
        ("for _ in range(4):\n    page.clock.run_for(100)\n    sleep(0.05)", []),
        ("for _ in range(4):\n    if ready: break\n    asyncio.sleep(0)", []),
        ("for _ in range(4):\n    def f(): return True\n    sleep(0.05)", []),
    ],
)
def test_detection_rules(source: str, expected: list[tuple[int, float]]) -> None:
    assert _violations(source) == expected


@pytest.mark.cpu_limit(8.0, reason="試験と試験補助の全体の構文木を走査し、固定の短い待ちを検出する。")
def test_tests_do_not_wait_with_short_fixed_limits() -> None:
    violations = [
        f"{path.as_posix()}:{line}: 上限{limit:g}秒"
        for kind in ("source", "testing")
        for path in scan_files(__file__, kind)
        for line, limit in _violations(path.read_text(encoding="utf-8"))
    ]
    assert not violations, (
        "試験または試験補助が、固定の短い上限で完了を待つか、経過時間を短い上限と比べている。上限を外して条件だけで待ち、"
        "止まった場合の検出は試験全体の打ち切り（pytest-timeout）に任せる:\n" + "\n".join(violations)
    )
