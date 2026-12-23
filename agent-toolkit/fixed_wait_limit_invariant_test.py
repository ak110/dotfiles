"""試験と試験補助が、処理の完了を固定の短い上限で待たないことを確かめる。

混んだ環境では、子プロセス・スレッド・サーバー・同じループ内の処理のどれも10秒を超えることがある。
完了は条件だけで待ち、止まった場合の検出は試験全体の打ち切り（pytest-timeout）に任せる。
待つ相手の種類では除外しない。同じループ内の待ちを除いた時に、残した5秒の待ちがCIで落ちた。
成功を指定する独立Python子プロセスは、起動とimportを含み15秒を超えた事例があるため30秒までを検出する。
除くのは、上限内に完了しないことを確かめる待ちと、時間切れを期待・捕捉する待ちだけとする。
製品へ渡す期限（引数に渡す時刻と、待つ時間を引数で受ける関数の呼び出し）は見ない。

pyfltr: allow-comment
"""

import ast
import functools
import re

import pytest

from scripts.verification_scan_rules import scan_files

# 上限は数値、大文字の名前の定数、上限を表す名前の引数のどれかで書かれる。  pyfltr: allow-comment
_GAP = r"(?:\s|#[^\n]*\n)*"
_LIMIT = rf"{_GAP}(?!None\b)(?:\d|\.\d|_?[A-Z]|[a-z_]*(?:timeout|limit|seconds|delay))"
_CANDIDATE = re.compile(
    rf"wait_for\s*\(|fail_after|asyncio\.timeout|timeout\s*={_LIMIT}|"
    rf"\.\s*(?:wait|join|poll|result)\s*\({_LIMIT}|\.\s*get\s*\({_GAP}(?:True|False)\b|"
    rf"(?:monotonic|perf_counter|time)\(\)\s*\+|\+\s*[\w.()]{{0,60}}(?:monotonic|perf_counter|time)\(\)"
)
_SUBPROCESS_ATTRS = frozenset({"run", "call", "check_call", "check_output"})
_POSITIONAL_WAIT_ATTRS = frozenset({"wait", "join", "poll", "result"})
_SYNC_ATTRS = _POSITIONAL_WAIT_ATTRS | {"communicate", "acquire", "get"}
_WAIT_ATTRS = _SUBPROCESS_ATTRS | _SYNC_ATTRS | {"wait_for", "timeout", "fail_after", "wait_procs"}
_TIMEOUT_NAMES = ("Timeout", "Empty", "BrokenBarrier")
_LIMIT_SECONDS = 10
_CHECKED_PYTHON_CHILD_LIMIT_SECONDS = 30
_SCHEDULING_FLOOR_SECONDS = 1


def _argument(node: ast.Call, name: str, position: int | None = None) -> ast.expr | None:
    value = next((keyword.value for keyword in node.keywords if keyword.arg == name), None)
    if value is None and position is not None and len(node.args) > position:
        return node.args[position]
    return value


def _is_checked_python_child(node: ast.Call) -> bool:
    args, check = _argument(node, "args", 0), _argument(node, "check")
    return (
        isinstance(args, ast.List | ast.Tuple)
        and bool(args.elts)
        and ast.unparse(args.elts[0]) == "sys.executable"
        and isinstance(check, ast.Constant)
        and check.value is True
    )


def _call_limit(node: ast.Call) -> tuple[ast.expr | None, str]:
    """待つ呼び出しの上限の式と種類を返す。待つ呼び出しでなければ種類を空にする。  pyfltr: allow-comment"""
    if not isinstance(node.func, ast.Attribute):
        return None, ""
    attr = node.func.attr
    if attr not in _WAIT_ATTRS:
        return None, ""
    owner = ast.unparse(node.func.value)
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
    if attr == "get":
        blocking = bool(node.args) and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, bool)
        return _argument(node, "timeout", 1 if blocking else None), attr
    return _argument(node, "timeout", 0 if attr in _POSITIONAL_WAIT_ATTRS else None), attr


def _is_clock(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    return node.func.attr in {"monotonic", "perf_counter"} or (
        node.func.attr == "time" and "loop" in ast.unparse(node.func.value)
    )


class _Source:
    def __init__(self, source: str) -> None:
        self.tree = ast.parse(source)
        self.constants = {
            target.id: node.value
            for node in self.tree.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name)
        }

    @functools.cached_property
    def parents(self) -> dict[ast.AST, ast.AST]:
        return {child: node for node in ast.walk(self.tree) for child in ast.iter_child_nodes(node)}

    def number(self, node: ast.AST | None) -> float | None:
        """数値か、数値を持つ定数・引数の既定値の秒数を返す。  pyfltr: allow-comment"""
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

    def expects_timeout(self, node: ast.AST, attr: str) -> bool:
        """時間切れの後も続ける待ちかを返す。

        時間切れを失敗へ言い換える所と、製品が返す別の文面の時間切れを期待する所は、完了の待ちとして扱う。
        pyfltr: allow-comment
        """
        asynchronous = attr in {"wait_for", "timeout"}
        names = ("TimeoutError",) if asynchronous else _TIMEOUT_NAMES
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

    def deadline_limit(self, node: ast.Assign) -> float | None:
        """完了を待つループの期限の秒数を返す。時計を進める値や、起きないことを見る間のループは除く。  pyfltr: allow-comment"""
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
    for node in ast.walk(parsed.tree):
        if isinstance(node, ast.Assign):
            limit = parsed.deadline_limit(node)
            if limit is not None and 0 < limit <= _LIMIT_SECONDS:
                found.append((node.lineno, limit))
        elif isinstance(node, ast.Call):
            expression, attr = _call_limit(node)
            limit = parsed.number(expression)
            threshold = (
                _CHECKED_PYTHON_CHILD_LIMIT_SECONDS
                if attr == "subprocess" and _is_checked_python_child(node)
                else _LIMIT_SECONDS
            )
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
        ("def t():\n    subprocess.run(['echo'], timeout=10)\n", [(2, 10.0)]),
        ("def t():\n    assert peer.poll(5)\n", [(2, 5.0)]),
        ("def t():\n    q.get(True, 5)\n", [(2, 5.0)]),
        ("def t():\n    assert not event.wait(0.2)\n", []),
        ("def t():\n    thread.join(0.2)\n    assert thread.is_alive()\n", []),
        ("def t():\n    while not done:\n        if stop.wait(0.01):\n            return\n", []),
        ("def t():\n    d = {'a': 1}\n    return d.get('a', 0)\n", []),
        ("def t():\n    subprocess.run(['echo'], timeout=30)\n", []),
        ("def t():\n    subprocess.run([sys.executable, 'cold.py'], timeout=15, check=True)\n", [(2, 15.0)]),
        ("def t():\n    subprocess.run(args=(sys.executable, 'probe.py'), timeout=30, check=True)\n", [(2, 30.0)]),
        ("def t():\n    subprocess.run([sys.executable, 'cold.py'], timeout=30, check=False)\n", []),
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
        ("def t():\n    product.call(deadline=time.monotonic() + 5)\n", []),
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
        "試験または試験補助が固定の短い上限で完了を待っている。上限を外して条件だけで待ち、"
        "止まった場合の検出は試験全体の打ち切り（pytest-timeout）に任せる:\n" + "\n".join(violations)
    )
