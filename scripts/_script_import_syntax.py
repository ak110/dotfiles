from __future__ import annotations

import ast
import dataclasses
import functools
import importlib.util
import os
import pathlib
import re
import symtable
import tomllib
from collections.abc import Iterable, Iterator

_SHEBANG = "#!/usr/bin/env -S uv run --script"

_DEPENDENCY_IMPORT_NAMES = {
    "libarchive-c": "libarchive",
    "markdown-it-py": "markdown_it",
    "pillow": "PIL",
    "pyfltr2": "pyfltr",
    "pytilpack2": "pytilpack",
    "pyyaml": "yaml",
}

_PEP723_BLOCK_RE = re.compile(r"(?m)^# /// (?P<type>[A-Za-z0-9-]+)$\s(?P<content>(?:^#(?:| .*)$\s)+)^# ///$")


@dataclasses.dataclass(frozen=True)
class ImportReference:
    name: str
    fallback: str | None = None
    lineno: int = 0


@functools.cache
def python_files(root: pathlib.Path) -> tuple[pathlib.Path, ...]:
    return tuple(sorted(path for path in root.rglob("*.py") if "__pycache__" not in path.parts))


@functools.cache
def read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def is_pep723_script(text: str) -> bool:
    first_line = text.splitlines()[0] if text else ""
    return first_line.startswith(_SHEBANG)


def dependency_import_name(requirement: str) -> str:
    distribution = re.split(r"[<>=!~\[; ]", requirement, maxsplit=1)[0].strip().lower()
    return _DEPENDENCY_IMPORT_NAMES.get(distribution, distribution.replace("-", "_"))


def read_pep723_dependencies(text: str) -> set[str]:
    for match in _PEP723_BLOCK_RE.finditer(text):
        if match.group("type") != "script":
            continue
        content = "".join(
            line[2:] if line.startswith("# ") else line[1:] for line in match.group("content").splitlines(keepends=True)
        )
        metadata = tomllib.loads(content)
        deps = metadata.get("dependencies", [])
        return {dependency_import_name(dep) for dep in deps if isinstance(dep, str)}
    return set()


def _catches_optional_import(handler: ast.ExceptHandler) -> bool:
    exception = handler.type
    if isinstance(exception, ast.Tuple):
        names = tuple(exception.elts)
    elif exception is not None:
        names = (exception,)
    else:
        names = ()
    return any(isinstance(name, ast.Name) and name.id in {"ImportError", "ModuleNotFoundError"} for name in names)


_STATEMENT_FIELDS = ("body", "handlers", "orelse", "finalbody", "cases")


def statements(tree: ast.Module) -> Iterator[ast.AST]:
    queued: list[ast.AST] = [tree]
    for node in queued:
        yield node
        for field in _STATEMENT_FIELDS:
            queued.extend(getattr(node, field, ()))


@functools.cache
def parse(path: pathlib.Path, source: str) -> ast.Module:
    return ast.parse(source, filename=str(path))


class StatementVisitor(ast.NodeVisitor):
    def generic_visit(self, node: ast.AST) -> None:
        for field in _STATEMENT_FIELDS:
            for child in getattr(node, field, ()):
                self.visit(child)


class ImportVisitor(StatementVisitor):
    def __init__(self, *, include_optional: bool = False) -> None:
        self.include_optional = include_optional
        self.references: list[ImportReference] = []

    def visit_Import(self, node: ast.Import) -> None:  # noqa: N802
        self.references.extend(ImportReference(alias.name, lineno=node.lineno) for alias in node.names)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:  # noqa: N802
        if not node.level and node.module:
            self.references.append(ImportReference(node.module, lineno=node.lineno))
            self.references.extend(
                ImportReference(f"{node.module}.{alias.name}", fallback=node.module, lineno=node.lineno)
                for alias in node.names
                if alias.name != "*"
            )

    def visit_Try(self, node: ast.Try) -> None:  # noqa: N802
        if self.include_optional or not any(_catches_optional_import(handler) for handler in node.handlers):
            for statement in node.body:
                self.visit(statement)
        for handler in node.handlers:
            self.visit(handler)
        for statement in (*node.orelse, *node.finalbody):
            self.visit(statement)


def extract_imports(tree: ast.Module, *, include_optional: bool = False) -> tuple[ImportReference, ...]:
    visitor = ImportVisitor(include_optional=include_optional)
    visitor.visit(tree)
    return tuple(visitor.references)


def dynamic_import_names(tree: ast.Module, text: str) -> tuple[str, ...]:
    if "import_module" not in text:
        return ()
    names: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
        arguments = [*node.args[:1], *(keyword.value for keyword in node.keywords if keyword.arg == "name")]
        if called != "import_module" or not arguments:
            continue
        value = arguments[0].values[0] if isinstance(arguments[0], ast.JoinedStr) and arguments[0].values else arguments[0]
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            names.append(value.value.rstrip("."))
    return tuple(names)


def _top_level_assignments(tree: ast.Module) -> dict[str, ast.expr]:
    assignments: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            assignments[node.target.id] = node.value
    return assignments


def _evaluate_path(
    expression: ast.expr,
    *,
    source_path: pathlib.Path,
    assignments: dict[str, ast.expr],
    evaluating: frozenset[str] = frozenset(),
) -> pathlib.Path | None:
    if isinstance(expression, ast.Name) and expression.id in assignments and expression.id not in evaluating:
        return _evaluate_path(
            assignments[expression.id],
            source_path=source_path,
            assignments=assignments,
            evaluating=evaluating | {expression.id},
        )
    if isinstance(expression, ast.Call) and len(expression.args) == 1 and not expression.keywords:
        if isinstance(expression.func, ast.Name) and expression.func.id == "str":
            return _evaluate_path(expression.args[0], source_path=source_path, assignments=assignments, evaluating=evaluating)
        is_path = isinstance(expression.func, ast.Name) and expression.func.id == "Path"
        is_pathlib_path = (
            isinstance(expression.func, ast.Attribute)
            and isinstance(expression.func.value, ast.Name)
            and expression.func.value.id == "pathlib"
            and expression.func.attr == "Path"
        )
        if (is_path or is_pathlib_path) and isinstance(expression.args[0], ast.Name) and expression.args[0].id == "__file__":
            return source_path
    if (
        isinstance(expression, ast.Call)
        and not expression.args
        and not expression.keywords
        and isinstance(expression.func, ast.Attribute)
        and expression.func.attr == "resolve"
    ):
        value = _evaluate_path(expression.func.value, source_path=source_path, assignments=assignments, evaluating=evaluating)
        return value.resolve() if value is not None else None
    if isinstance(expression, ast.Attribute) and expression.attr == "parent":
        value = _evaluate_path(expression.value, source_path=source_path, assignments=assignments, evaluating=evaluating)
        return value.parent if value is not None else None
    if (
        isinstance(expression, ast.Subscript)
        and isinstance(expression.value, ast.Attribute)
        and expression.value.attr == "parents"
        and isinstance(expression.slice, ast.Constant)
        and isinstance(expression.slice.value, int)
    ):
        value = _evaluate_path(expression.value.value, source_path=source_path, assignments=assignments, evaluating=evaluating)
        if value is None or expression.slice.value < 0:
            return None
        try:
            return value.parents[expression.slice.value]
        except IndexError:
            return None
    if (
        isinstance(expression, ast.BinOp)
        and isinstance(expression.op, ast.Div)
        and isinstance(expression.right, ast.Constant)
        and isinstance(expression.right.value, str)
    ):
        value = _evaluate_path(expression.left, source_path=source_path, assignments=assignments, evaluating=evaluating)
        return value / expression.right.value if value is not None else None
    return None


def _inserted_search_paths(tree: ast.Module, source_path: pathlib.Path, source: str) -> tuple[pathlib.Path, ...]:
    if not names_word(source, ("insert",)):
        return ()
    assignments = _top_level_assignments(tree)
    paths: list[pathlib.Path] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and len(node.args) >= 2
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "insert"
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "path"
            and isinstance(node.func.value.value, ast.Name)
            and node.func.value.value.id == "sys"
        ):
            continue
        path = _evaluate_path(node.args[1], source_path=source_path, assignments=assignments)
        if path is not None and path not in paths:
            paths.append(path)
    return tuple(paths)


@functools.cache
def script_imports(source_path: pathlib.Path, source: str) -> tuple[tuple[ImportReference, ...], tuple[pathlib.Path, ...]]:
    tree = parse(source_path, source)
    return extract_imports(tree), _inserted_search_paths(tree, source_path, source)


def _resolve_internal_module(name: str, search_paths: list[pathlib.Path]) -> tuple[pathlib.Path, ...] | None:
    parts = name.split(".")
    for search_path in search_paths:
        base = search_path.joinpath(*parts)
        candidates = (base.with_suffix(".py"), base / "__init__.py")
        module_path = next((candidate for candidate in candidates if candidate.is_file()), None)
        if module_path is None:
            continue
        package_initializers = tuple(
            initializer
            for index in range(1, len(parts) + 1)
            if (initializer := search_path.joinpath(*parts[:index], "__init__.py")).is_file()
        )
        return tuple(dict.fromkeys((*package_initializers, module_path)))
    return None


def resolved_files(reference: ImportReference, search_paths: list[pathlib.Path]) -> tuple[pathlib.Path, ...] | None:
    resolved = _resolve_internal_module(reference.name, search_paths)
    if resolved is None and reference.fallback is not None:
        resolved = _resolve_internal_module(reference.fallback, search_paths)
    return resolved


RELATIVE_IMPORT_RE = re.compile(r"from[\s\\]*\.", re.ASCII)

_IMPORT_TEXT_RE = re.compile(r"\b(?:from|import)\b(?:[^\n\\(]|\\\n?)*(?:\((?:[^)#]|#[^\n]*)*\))?", re.ASCII)


@functools.cache
def import_text(text: str) -> str:
    return "\n".join(_IMPORT_TEXT_RE.findall(text))


def names_word(text: str, names: Iterable[str]) -> bool:
    return any(name in text and re.search(rf"\b{re.escape(name)}\b", text, re.ASCII) is not None for name in names)


def may_import(text: str, names: tuple[str, ...]) -> bool:
    """構文解析は所要の過半を占めるため、違反しえないファイルを本文の照合だけで除く。
    インポートする対象の名前は、インポート文か`import_module`へ渡す文字列に必ず現れるので、見逃しは増えない。
    pyfltr: allow-comment(判断の理由)
    """
    return names_word(text, names) and ("import_module" in text or names_word(import_text(text), names))


_NAMESPACE_WRITE_METHODS = frozenset({"setdefault", "update", "__setitem__"})


def check_syntax(path: pathlib.Path, text: str) -> None:
    """構文木をPythonのオブジェクトにすると所要の過半を占めるため、構文の誤りだけを確かめる。
    今のソースから作られたバイトコードがあれば、Python自身がそのソースのコンパイルに成功している。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        with pathlib.Path(importlib.util.cache_from_source(path)).open("rb") as file:
            header = file.read(16)
    except OSError:
        header = b""
    stat = path.stat()
    current = [0, int(stat.st_mtime) & 0xFFFFFFFF, stat.st_size & 0xFFFFFFFF]
    if header != importlib.util.MAGIC_NUMBER + b"".join(value.to_bytes(4, "little") for value in current):
        symtable.symtable(text, os.fspath(path), "exec")


def _is_namespace_call(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"vars", "globals"}


def _is_sys_modules_subscript(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "modules"
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "sys"
    )


def namespace_write_description(node: ast.AST) -> str | None:
    for inner in ast.walk(node):
        if isinstance(inner, ast.Assign | ast.AugAssign | ast.AnnAssign):
            targets = inner.targets if isinstance(inner, ast.Assign) else [inner.target]
            for target in targets:
                if isinstance(target, ast.Subscript) and _is_namespace_call(target.value):
                    return f"`{ast.unparse(target.value)}[...]`への代入"
                if isinstance(target, ast.Attribute) and target.attr == "__class__" and _is_sys_modules_subscript(target.value):
                    return "`sys.modules[...].__class__`の置換"
        if (
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Attribute)
            and inner.func.attr in _NAMESPACE_WRITE_METHODS
            and _is_namespace_call(inner.func.value)
        ):
            return f"`{ast.unparse(inner.func.value)}.{inner.func.attr}(...)`"
    return None


def top_level_statements(body: list[ast.stmt]) -> list[ast.stmt]:
    statements: list[ast.stmt] = []
    for node in body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        if isinstance(node, ast.If | ast.For | ast.AsyncFor | ast.While | ast.With | ast.AsyncWith):
            statements.extend(top_level_statements([*node.body, *getattr(node, "orelse", [])]))
            continue
        if isinstance(node, ast.Try):
            handlers = [statement for handler in node.handlers for statement in handler.body]
            statements.extend(top_level_statements([*node.body, *handlers, *node.orelse, *node.finalbody]))
            continue
        statements.append(node)
    return statements


def top_level_bound_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.Import):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names)
    return names


def static_import_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in statements(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names if alias.name != "*")
    return names


def module_of(path: pathlib.Path, package_root: pathlib.Path) -> str:
    module = os.fspath(path)[len(os.fspath(package_root.parent)) + 1 :].removesuffix(".py").replace(os.sep, ".")
    return module.removesuffix(".__init__")


def within(name: str, prefixes: tuple[str, ...]) -> str | None:
    return next((prefix for prefix in prefixes if name == prefix or name.startswith(f"{prefix}.")), None)


_SUBPROCESS_LAUNCHERS = frozenset({"run", "Popen", "call", "check_call", "check_output"})


def git_subprocess_lines(tree: ast.Module) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _SUBPROCESS_LAUNCHERS
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "subprocess"
        and node.args
        and isinstance(node.args[0], ast.List | ast.Tuple)
        and node.args[0].elts
        and isinstance(node.args[0].elts[0], ast.Constant)
        and node.args[0].elts[0].value == "git"
    ]
