from __future__ import annotations

import ast
import pathlib
import subprocess
from collections.abc import Sequence

from _test_helpers import REPO_ROOT, direct_pytest_targets, load_workflow


def _tracked_test_files() -> list[pathlib.Path]:
    completed = subprocess.run(
        ["git", "ls-files", "-z", "--", "*_test.py", "test_*.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    )
    return sorted(REPO_ROOT / path for path in completed.stdout.decode("utf-8").split("\0") if path)


def _windows_direct_targets() -> set[str]:
    workflow = load_workflow()
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return set()
    windows_jobs = {
        name: job for name in ("test-windows-tests", "test-windows-codex") if isinstance(job := jobs.get(name), dict)
    }
    targets = direct_pytest_targets({"jobs": windows_jobs})
    return {target.split("::", maxsplit=1)[0] for target in targets}


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else None
    return None


def _is_windows_only_condition(node: ast.AST, aliases: dict[str, ast.AST]) -> bool:
    if isinstance(node, ast.Name) and node.id in aliases:
        return _is_windows_only_condition(aliases[node.id], {k: v for k, v in aliases.items() if k != node.id})
    if isinstance(node, ast.BoolOp):
        return any(_is_windows_only_condition(value, aliases) for value in node.values)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        operand = node.operand
        if isinstance(operand, ast.Call):
            callee = _dotted_name(operand.func)
            if callee == "sys.platform.startswith" and operand.args:
                arg = operand.args[0]
                return isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("win")
            if callee == "shutil.which" and operand.args:
                arg = operand.args[0]
                return (
                    isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                    and arg.value.lower()
                    in {
                        "powershell",
                        "powershell.exe",
                    }
                )
        return False
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and len(node.comparators) == 1:
        left, op, right = node.left, node.ops[0], node.comparators[0]
        if isinstance(op, ast.NotEq):
            pairs = ((left, right), (right, left))
            for expr, const in pairs:
                if not isinstance(const, ast.Constant) or not isinstance(const.value, str):
                    continue
                name = _dotted_name(expr)
                if name == "sys.platform" and const.value == "win32":
                    return True
                if name == "os.name" and const.value == "nt":
                    return True
                if isinstance(expr, ast.Call) and _dotted_name(expr.func) == "platform.system" and const.value == "Windows":
                    return True
        if isinstance(op, ast.Is):
            pairs = ((left, right), (right, left))
            for expr, const in pairs:
                if (
                    isinstance(const, ast.Constant)
                    and const.value is None
                    and isinstance(expr, ast.Call)
                    and _dotted_name(expr.func) == "shutil.which"
                    and expr.args
                ):
                    arg = expr.args[0]
                    if (
                        isinstance(arg, ast.Constant)
                        and isinstance(arg.value, str)
                        and arg.value.lower()
                        in {
                            "powershell",
                            "powershell.exe",
                        }
                    ):
                        return True
    return False


def _flatten_marks(node: ast.AST, aliases: dict[str, ast.AST]) -> list[ast.AST]:
    if isinstance(node, (ast.List, ast.Tuple)):
        result: list[ast.AST] = []
        for elt in node.elts:
            result.extend(_flatten_marks(elt, aliases))
        return result
    if isinstance(node, ast.Name) and node.id in aliases:
        return _flatten_marks(aliases[node.id], {k: v for k, v in aliases.items() if k != node.id})
    return [node]


def _mark_flags(marks: Sequence[ast.AST], aliases: dict[str, ast.AST]) -> tuple[bool, bool]:
    has_windows_mark = False
    has_windows_skipif = False
    for raw in marks:
        for mark in _flatten_marks(raw, aliases):
            if _dotted_name(mark) == "pytest.mark.windows":
                has_windows_mark = True
            elif isinstance(mark, ast.Call):
                callee = _dotted_name(mark.func)
                if callee == "pytest.mark.windows":
                    has_windows_mark = True
                elif callee == "pytest.mark.skipif":
                    condition: ast.AST | None = mark.args[0] if mark.args else None
                    if condition is None:
                        for kw in mark.keywords:
                            if kw.arg == "condition":
                                condition = kw.value
                                break
                    if condition is not None and _is_windows_only_condition(condition, aliases):
                        has_windows_skipif = True
    return has_windows_mark, has_windows_skipif


def _param_label(call: ast.Call, index: int) -> str:
    for kw in call.keywords:
        if kw.arg == "id" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            return kw.value.value
    if call.args and isinstance(call.args[0], ast.Constant):
        return str(call.args[0].value)
    return f"param#{index}"


def _find_violations_in_source(source: str, relpath: str) -> list[str]:
    tree = ast.parse(source, filename=relpath)
    aliases: dict[str, ast.AST] = {}
    module_marks: list[ast.AST] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name = stmt.targets[0].id
            if name == "pytestmark":
                module_marks.append(stmt.value)
            else:
                aliases[name] = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            if stmt.target.id == "pytestmark":
                module_marks.append(stmt.value)
            else:
                aliases[stmt.target.id] = stmt.value

    mod_win, mod_skip = _mark_flags(module_marks, aliases)
    violations: list[str] = []

    def check_function(
        fn: ast.FunctionDef | ast.AsyncFunctionDef,
        qualname: str,
        inherited_win: bool,
        inherited_skip: bool,
    ) -> None:
        fn_win, fn_skip = _mark_flags(fn.decorator_list, aliases)
        has_win = inherited_win or fn_win
        has_skip = inherited_skip or fn_skip
        if has_skip and not has_win:
            violations.append(
                f"{relpath}::{qualname}: Windows専用のskipifがあるのに`pytest.mark.windows`が無い。"
                "試験関数・クラス・モジュールへ`@pytest.mark.windows`を付ける。"
            )
        for decorator in fn.decorator_list:
            if not (isinstance(decorator, ast.Call) and _dotted_name(decorator.func) == "pytest.mark.parametrize"):
                continue
            values_node: ast.AST | None = decorator.args[1] if len(decorator.args) >= 2 else None
            if values_node is None:
                for kw in decorator.keywords:
                    if kw.arg == "argvalues":
                        values_node = kw.value
                        break
            if not isinstance(values_node, (ast.List, ast.Tuple)):
                continue
            for index, item in enumerate(values_node.elts):
                if not (isinstance(item, ast.Call) and _dotted_name(item.func) == "pytest.param"):
                    continue
                param_marks = [kw.value for kw in item.keywords if kw.arg == "marks"]
                p_win, p_skip = _mark_flags(param_marks, aliases)
                if (has_skip or p_skip) and not (has_win or p_win):
                    label = _param_label(item, index)
                    violations.append(
                        f"{relpath}::{qualname}[{label}]: Windows専用のskipifがあるのに`pytest.mark.windows`が無い。"
                        "`pytest.param(..., marks=[pytest.mark.windows, ...])`へ`pytest.mark.windows`を付ける。"
                    )

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith("test_"):
            check_function(stmt, stmt.name, mod_win, mod_skip)
        elif isinstance(stmt, ast.ClassDef) and stmt.name.startswith("Test"):
            cls_win, cls_skip = _mark_flags(stmt.decorator_list, aliases)
            for member in stmt.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name.startswith("test_"):
                    check_function(member, f"{stmt.name}::{member.name}", mod_win or cls_win, mod_skip or cls_skip)

    return violations


def test_windows_only_tests_have_windows_mark() -> None:
    excluded = _windows_direct_targets()
    violations: list[str] = []
    for path in _tracked_test_files():
        relpath = path.relative_to(REPO_ROOT).as_posix()
        if relpath in excluded:
            continue
        source = path.read_text(encoding="utf-8")
        if "skipif" not in source:
            continue
        violations.extend(_find_violations_in_source(source, relpath))
    assert not violations, "Windows専用の試験に`pytest.mark.windows`が不足:\n" + "\n".join(violations)


def test_detects_missing_windows_mark_on_decorator_and_param() -> None:
    decorator_source = (
        "import sys, pytest\n"
        '@pytest.mark.skipif(sys.platform != "win32", reason="Windows専用")\n'
        "def test_win_only():\n"
        "    pass\n"
    )
    decorator_violations = _find_violations_in_source(decorator_source, "sample_test.py")
    assert len(decorator_violations) == 1
    assert "sample_test.py::test_win_only" in decorator_violations[0]
    assert "pytest.mark.windows" in decorator_violations[0]

    param_source = (
        "import shutil, sys, pytest\n"
        '@pytest.mark.parametrize("shell", [\n'
        '    pytest.param("powershell", marks=pytest.mark.skipif(\n'
        '        sys.platform != "win32" or shutil.which("powershell") is None, reason="WinPS"\n'
        "    )),\n"
        "])\n"
        "def test_param_win_only(shell):\n"
        "    pass\n"
    )
    param_violations = _find_violations_in_source(param_source, "sample_test.py")
    assert len(param_violations) == 1
    assert "sample_test.py::test_param_win_only[powershell]" in param_violations[0]
    assert "pytest.mark.windows" in param_violations[0]
