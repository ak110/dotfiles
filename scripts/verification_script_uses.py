import ast
import os
import pathlib
import re
import shlex
import subprocess
import symtable
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from importlib.util import resolve_name

import yaml
from agent_toolkit._git import command as git_command

from pytools._internal.common import format_cli_error

_PLUGIN = "agent-toolkit"
_RUN_SCRIPT = "agent_toolkit._atk.run_script"
_REGISTRY = f"{_PLUGIN}/agent_toolkit/_atk/run_script.py"
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (*_FUNCTIONS, ast.ClassDef, ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


@dataclass(frozen=True)
class SharedBehavior:
    name: str
    entry: str
    implementations: tuple[tuple[str, str], ...]
    context_keywords: frozenset[str] = frozenset()
    context_method: str = ""
    delivery_sites: tuple[tuple[str, str, tuple[str, ...]], ...] = ()


def _names(target: ast.AST) -> Iterator[str]:
    if isinstance(target, ast.Name):
        yield target.id
    elif isinstance(target, ast.Tuple | ast.List):
        for element in target.elts:
            yield from _names(element)
    elif isinstance(target, ast.Starred):
        yield from _names(target.value)


def _scope_nodes(body: Iterable[ast.AST]) -> Iterator[ast.AST]:
    pending = list(body)
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, _SCOPES):
            pending.extend(ast.iter_child_nodes(node))


def _bindings(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Name):
        if not isinstance(node.ctx, ast.Load):
            yield node.id
    elif isinstance(node, ast.Import | ast.ImportFrom):
        yield from (alias.asname or alias.name.partition(".")[0] for alias in node.names)
    elif isinstance(node, (*_FUNCTIONS, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        if node.name is not None:
            yield node.name
    elif isinstance(node, ast.MatchMapping) and node.rest:
        yield node.rest
    elif isinstance(node, ast.Global | ast.Nonlocal):
        yield from node.names


def _binding_counts(nodes: Iterable[ast.AST]) -> Counter[str]:
    return Counter(name for node in nodes for name in _bindings(node))


def _imports(body: Iterable[ast.stmt], package: str) -> Iterator[tuple[str, str]]:
    for node in body:
        if isinstance(node, ast.Import):
            yield from (
                (alias.asname or alias.name.partition(".")[0], alias.name if alias.asname else alias.name.partition(".")[0])
                for alias in node.names
            )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                try:
                    module = resolve_name("." * node.level + module, package)
                except ImportError:
                    continue
            yield from ((alias.asname or alias.name, f"{module}.{alias.name}") for alias in node.names if alias.name != "*")


def _qualified(node: ast.expr, imports: dict[str, str]) -> str:
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
        return imports.get(node.id, "")
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) and (prefix := _qualified(node.value, imports)):
        return f"{prefix}.{node.attr}"
    return ""


def _dispatch_argument(node: ast.Call, imports: dict[str, str]) -> ast.expr | None:
    if _qualified(node.func, imports) != f"{_RUN_SCRIPT}.dispatch":
        return None
    if len(node.args) == 1 and not node.keywords:
        return node.args[0]
    if not node.args and len(node.keywords) == 1 and node.keywords[0].arg == "args":
        return node.keywords[0].value
    return None


def _namespace_script(node: ast.expr, imports: dict[str, str]) -> str | None:
    if not isinstance(node, ast.Call) or _qualified(node.func, imports) != "argparse.Namespace":
        return None
    for keyword in node.keywords:
        if keyword.arg == "script_name" and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
            return keyword.value.value
    return None


def _local_dispatches(
    body: list[ast.stmt], nodes: list[ast.AST], imports: dict[str, str], bound: Counter[str], arguments: list[ast.expr]
) -> Iterator[str]:
    local_arguments = [arg for arg in arguments if isinstance(arg, ast.Name)]
    if not local_arguments:
        return
    local_names = {arg.id for arg in local_arguments}
    # script_argsの代入はコマンド名を変えない。他の利用では書き換えや別名への流出を否定できない。 pyfltr: allow-comment
    allowed = set(local_arguments) | {
        node.value
        for node in nodes
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and node.attr == "script_args"
    }
    for statement in body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node not in allowed:
                local_names.discard(node.id)
    for statement in body:
        if (
            isinstance(statement, ast.Assign | ast.AnnAssign)
            and statement.value is not None
            and (targets := statement.targets if isinstance(statement, ast.Assign) else [statement.target])
            and len(targets) == 1
            and isinstance(target := targets[0], ast.Name)
            and target.id in local_names
            and bound[target.id] == 1
            and (script := _namespace_script(statement.value, imports)) is not None
            and any(arg.id == target.id and arg.lineno > (statement.end_lineno or statement.lineno) for arg in local_arguments)
        ):
            yield script


def _uses(
    body: list[ast.stmt],
    package: str,
    outer: dict[str, str],
    *,
    parameters: frozenset[str] = frozenset(),
    class_scope: bool = False,
    function_scope: bool = False,
    behaviors: tuple[SharedBehavior, ...] = (),
) -> Iterator[tuple[str, str]]:
    nodes = list(_scope_nodes(body))
    bound = _binding_counts(nodes)
    inherited = {name: value for name, value in outer.items() if name not in bound and name not in parameters}
    imports = inherited | {
        name: value for name, value in _imports(body, package) if bound[name] == 1 and name not in parameters
    }
    if behaviors:
        yield from (("shared-behavior", name) for name in _behavior_calls(nodes, imports, bound, behaviors))
    arguments = []
    for node in nodes:
        if isinstance(node, ast.Name | ast.Attribute) and (reference := _qualified(node, imports)):
            yield "import", reference
        elif isinstance(node, ast.Call):
            if (arg := _dispatch_argument(node, imports)) is not None:
                arguments.append(arg)
                if (script := _namespace_script(arg, imports)) is not None:
                    yield "dispatch", script
        elif isinstance(node, _FUNCTIONS):
            yield from _uses(
                node.body,
                package,
                outer if class_scope else imports,
                parameters=frozenset(child.arg for child in ast.iter_child_nodes(node.args) if isinstance(child, ast.arg)),
                function_scope=True,
                behaviors=behaviors,
            )
        elif isinstance(node, ast.ClassDef):
            yield from _uses(node.body, package, outer if class_scope else imports, class_scope=True, behaviors=behaviors)
    if function_scope:
        yield from (("dispatch", name) for name in _local_dispatches(body, nodes, imports, bound, arguments))


def _behavior_calls(
    nodes: list[ast.AST], imports: dict[str, str], bound: Counter[str], behaviors: tuple[SharedBehavior, ...]
) -> Iterator[str]:
    calls: dict[str, list[ast.Call]] = {}
    for node in nodes:
        if isinstance(node, ast.Call) and (name := _qualified(node.func, imports)):
            calls.setdefault(name, []).append(node)
    for behavior in behaviors:
        entries = {
            call
            for call in calls.get(behavior.entry, ())
            if not behavior.context_keywords
            or any(
                kw.arg in behavior.context_keywords and not (isinstance(kw.value, ast.Constant) and kw.value.value is None)
                for kw in call.keywords
            )
        }
        if entries and (not behavior.context_method or _enters_context(nodes, entries, bound, behavior.context_method)):
            yield behavior.name


def _enters_context(nodes: list[ast.AST], entries: set[ast.Call], bound: Counter[str], method: str) -> bool:
    created = {
        name: value.end_lineno or value.lineno
        for name, _, value in _assignments(node for node in nodes if isinstance(node, ast.stmt))
        if isinstance(value, ast.Call) and value in entries and bound[name] == 1
    }
    return any(
        isinstance(node, ast.withitem)
        and isinstance(context := node.context_expr, ast.Call)
        and isinstance(attribute := context.func, ast.Attribute)
        and attribute.attr == method
        and (
            isinstance(attribute.value, ast.Call)
            and attribute.value in entries
            or isinstance(attribute.value, ast.Name)
            and context.lineno > created.get(attribute.value.id, context.lineno)
        )
        for node in nodes
    )


def _package(path: str) -> str:
    parts = pathlib.PurePosixPath(path).parent.parts
    if parts and parts[0] == _PLUGIN:
        parts = parts[1:]
    return ".".join(parts) if all(part.isidentifier() for part in parts) else ""


def _module_stems(module: str, caller: str) -> Iterator[str]:
    stem = module.replace(".", "/")
    toolkit = module == "agent_toolkit" or module.startswith("agent_toolkit.")
    if toolkit:
        yield f"{_PLUGIN}/{stem}"
    yield stem
    if not toolkit and (parent := caller.rpartition("/")[0]):
        yield f"{parent}/{stem}"


def _assignments(body: Iterable[ast.stmt]) -> Iterator[tuple[str, ast.stmt, ast.expr]]:
    for node in body:
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for name in _names(target):
                    yield name, node, node.value


def _global_reads(node: ast.stmt) -> Iterator[str]:
    pending = [symtable.symtable(ast.unparse(node), "<定義>", "exec")]
    while pending:
        table = pending.pop()
        yield from (symbol.get_name() for symbol in table.get_symbols() if symbol.is_global() and symbol.is_referenced())
        pending.extend(table.get_children())


class _Module:
    def __init__(self, name: str, source: str) -> None:
        self.body = ast.parse(source, filename=name).body
        self.package = _package(name)

    @cached_property
    def bindings(self) -> Counter[str]:
        return _binding_counts(_scope_nodes(self.body))

    @cached_property
    def imports(self) -> dict[str, str]:
        return {name: value for name, value in _imports(self.body, self.package) if self.bindings[name] == 1}

    def assigned_value(self, name: str) -> ast.expr | None:
        if self.bindings[name] == 1:
            for statement in self.body:
                if isinstance(statement, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == name for target in statement.targets
                ):
                    return statement.value
                if (
                    isinstance(statement, ast.AnnAssign)
                    and isinstance(statement.target, ast.Name)
                    and statement.target.id == name
                ):
                    return statement.value
        return None

    @cached_property
    def reexports(self) -> dict[str, str]:
        if isinstance(value := self.assigned_value("__all__"), ast.List | ast.Tuple):
            return {
                element.value: self.imports[element.value]
                for element in value.elts
                if isinstance(element, ast.Constant) and isinstance(element.value, str) and element.value in self.imports
            }
        return {}

    @cached_property
    def definitions(self) -> dict[str, ast.stmt]:
        definitions = {name: node for name, node, _ in _assignments(self.body)}
        definitions.update((node.name, node) for node in self.body if isinstance(node, (*_FUNCTIONS, ast.ClassDef)))
        definitions.update((node.name.id, node) for node in self.body if isinstance(node, ast.TypeAlias))
        return definitions

    def fingerprint(self, symbol: str) -> tuple[tuple[str, str], ...]:
        definitions: dict[str, str] = {}
        pending = {symbol}
        while pending:
            name = pending.pop()
            if name in definitions:
                continue
            owner, _, member = name.partition(".")
            node = self.definitions.get(owner)
            if member:
                node = (
                    next((method for method in node.body if isinstance(method, _FUNCTIONS) and method.name == member), None)
                    if isinstance(node, ast.ClassDef)
                    else None
                )
            if node:
                definitions[name] = ast.dump(node)
                pending.update(_global_reads(node))
            elif name in self.imports:
                definitions[name] = self.imports[name]
        return tuple(sorted(definitions.items()))


class _Sources:
    def __init__(self, root: pathlib.Path, base: str, changed: set[str]) -> None:
        self.root = root
        self.base = base
        self.changed = changed
        self._texts: dict[tuple[str, bool], str] = {}
        self._modules: dict[tuple[str, bool], _Module] = {}
        self._files: dict[str, bool] = {}
        self._resolved: dict[tuple[str, str], bool] = {}

    def _git(self, *args: str) -> str:
        result = git_command.run(
            ["-C", str(self.root), *args], capture_output=True, text=True, timeout=60, recover_stale_lock=False
        )
        if result.returncode:
            raise ValueError(f"スクリプト利用関係の基点を取得できない: {format_cli_error(result)}")
        return result.stdout

    @cached_property
    def facades(self) -> set[str]:
        result = git_command.run(
            ["-C", str(self.root), "grep", "--no-recurse-submodules", "--untracked", "-lzF", "-e", "__all__", "--", "*.py"],
            capture_output=True,
            timeout=60,
            recover_stale_lock=False,
        )
        if result.returncode != 0 and not (result.returncode == 1 and not result.stdout and not result.stderr):
            diagnostic = subprocess.CompletedProcess(
                result.args, result.returncode, os.fsdecode(result.stdout), os.fsdecode(result.stderr)
            )
            raise ValueError(f"再公開の候補を取得できない: {format_cli_error(diagnostic)}")
        return self.changed | {os.fsdecode(name) for name in result.stdout.split(b"\0") if name}

    def read(self, path: str, *, old: bool = False) -> str:
        key = path, old and path in self.changed
        if key not in self._texts:
            if key[1]:
                listed = self._git("--literal-pathspecs", "ls-tree", "-z", self.base, "--", path)
                source = self._git("show", f"{self.base}:{path}") if listed else ""
            else:
                local = self.root / path
                source = (
                    local.read_text(encoding="utf-8") if local.is_file() and local.resolve().is_relative_to(self.root) else ""
                )
            self._texts[key] = source
        return self._texts[key]

    def module(self, path: str, *, old: bool = False) -> _Module:
        key = path, old and path in self.changed
        if key not in self._modules:
            self._modules[key] = _Module(path, self.read(path, old=old))
        return self._modules[key]

    def registry(self, *, old: bool = False) -> dict[str, str]:
        module = self.module(_REGISTRY, old=old)
        if isinstance(value := module.assigned_value("SCRIPT_PATHS"), ast.Dict):
            return dict(_registered_paths(value, module.imports))
        return {}

    def _existing(self, path: str, *, old: bool) -> bool:
        if old and path in self.changed:
            return bool(self.read(path, old=True))
        if path not in self._files:
            self._files[path] = (self.root / path).is_file()
        return self._files[path]

    def _symbol(self, reference: str, caller: str, *, old: bool) -> tuple[str, str, list[str]] | None:
        parts = reference.split(".")
        for length in range(len(parts), 0, -1):
            for stem in _module_stems(".".join(parts[:length]), caller):
                for candidate in (f"{stem}/__init__.py", f"{stem}.py"):
                    if self._existing(candidate, old=old):
                        if length == len(parts):
                            return candidate, "", []
                        return candidate, parts[length], parts[length + 1 :]
        return None

    def reexport_chain(self, reference: str, caller: str, *, old: bool, explicit: bool = True) -> tuple[tuple[str, str], ...]:
        chain: dict[tuple[str, str], None] = {}
        while resolved := self._symbol(reference, caller, old=old):
            caller, name, tail = resolved
            if (caller, name) in chain:
                return ()
            chain[caller, name] = None
            if not name or (explicit and (caller not in self.facades or "__all__" not in self.read(caller, old=old))):
                break
            module = self.module(caller, old=old)
            if not (reference := (module.reexports if explicit else module.imports).get(name, "")):
                break
            reference = ".".join([reference, *tail])
        return tuple(chain)

    def reexport_changed(self, reference: str, caller: str) -> bool:
        key = reference, caller.rpartition("/")[0]
        if key not in self._resolved:
            self._resolved[key] = self._reexport_changed(reference, caller)
        return self._resolved[key]

    def _reexport_changed(self, reference: str, caller: str) -> bool:
        after = self.reexport_chain(reference, caller, old=False)
        before = self.reexport_chain(reference, caller, old=True)
        if max(len(after), len(before)) < 2:
            return False
        if before != after:
            return True
        path, name = after[-1]
        return bool(name) and (
            path in self.changed and self.module(path, old=True).fingerprint(name) != self.module(path).fingerprint(name)
        )

    def candidate_facades(self) -> Iterator[str]:
        for path in sorted(self.facades):
            if path in self.changed:
                exports = self.module(path).reexports or self.module(path, old=True).reexports
                if exports:
                    yield path
            else:
                for reference in self.module(path).reexports.values():
                    if any(self._possible_origin(reference, path, old=old) for old in (True, False)):
                        yield path
                        break

    def _possible_origin(self, reference: str, path: str, *, old: bool) -> bool:
        chain = self.reexport_chain(reference, path, old=old)
        if any(name in self.changed or (not symbol and name in self.facades) for name, symbol in chain):
            return True
        prefixes = tuple(f"{stem}/" for stem in _module_stems(reference, path))
        if chain:
            last, symbol = chain[-1]
            if not symbol and last.endswith("/__init__.py"):
                prefixes += (last.removesuffix("__init__.py"),)
        # モジュールや名前空間パッケージは、利用側の属性が指す下位モジュールまで調べる。 pyfltr: allow-comment
        return any(candidate.startswith(prefixes) for candidate in self.facades)


def _registered_paths(value: ast.Dict, imports: dict[str, str]) -> Iterator[tuple[str, str]]:
    for key, node in zip(value.keys, value.values, strict=True):
        if (
            isinstance(key, ast.Constant)
            and isinstance(key.value, str)
            and isinstance(node, ast.Call)
            and _qualified(node.func, imports) == "pathlib.Path"
            and len(node.args) == 1
            and not node.keywords
            and isinstance(arg := node.args[0], ast.Constant)
            and isinstance(arg.value, str)
        ):
            path = pathlib.PurePosixPath(arg.value)
            if path.suffix == ".py" and not path.is_absolute() and ".." not in path.parts and not set("\\:\0") & set(arg.value):
                yield key.value, (_PLUGIN / path).as_posix()


def required_script_tests(
    root: pathlib.Path, test_paths: Iterable[pathlib.Path], changed_paths: Iterable[str], *, base: str
) -> list[dict[str, str]]:
    """削除を含むリポジトリ相対の差分から、静的な利用が確認できる試験だけを返す。  pyfltr: allow-comment"""
    changed = {name for name in changed_paths if name.endswith(".py")}
    if not changed:
        return []
    if re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", base) is None:
        raise ValueError("スクリプト利用関係の基点には完全なcommit OIDを指定する")
    root = root.resolve()
    sources = _Sources(root, base, changed)
    current, previous = sources.registry(), sources.registry(old=True)
    affected = {
        command
        for command in current.keys() | previous.keys()
        if current.get(command) != previous.get(command)
        or (entry := current[command]) in changed
        or any(
            kind == "import" and sources.reexport_changed(reference, entry)
            for kind, reference in _uses(sources.module(entry).body, _package(entry), {})
        )
    }
    facades = set(map(pathlib.PurePosixPath, sources.candidate_facades()))
    packages = {path.parent for path in facades if path.stem == "__init__"}
    module_names = {path.stem for path in facades if path.stem != "__init__"} | {path.name for path in packages}
    if affected:
        module_names.add("script_name")
    if not module_names:
        return []
    hints = re.compile(r"\b(?:" + "|".join(re.escape(name) for name in sorted(module_names)) + r")\b")
    found: set[tuple[str, str]] = set()
    for path in sorted(set(test_paths)):
        name = path.relative_to(root).as_posix()
        # 相対importで使うパッケージの再公開名には、利用側にパッケージ名が現れない。 pyfltr: allow-comment
        if not hints.search(body := sources.read(name)) and not packages.intersection(pathlib.PurePosixPath(name).parents):
            continue
        for kind, reference in set(_uses(ast.parse(body, filename=name).body, _package(name), {})):
            if kind == "dispatch" and reference in affected:
                found.add((name, f"registered-script:{reference}"))
            elif kind == "import" and sources.reexport_changed(reference, name):
                found.add((name, f"static-reexport:{reference}"))
    return [{"test": test, "reason": reason} for test, reason in sorted(found)]


def changed_definitions(root: pathlib.Path, base: str, changed: set[str], definitions: Iterable[tuple[str, str]]) -> bool:
    sources = _Sources(root, base, changed)
    return any(
        path in changed and sources.module(path).fingerprint(name) != sources.module(path, old=True).fingerprint(name)
        for path, name in definitions
    )


def required_behavior_tests(
    root: pathlib.Path,
    test_paths: Iterable[pathlib.Path],
    changed: set[str],
    *,
    base: str,
    behaviors: tuple[SharedBehavior, ...],
) -> list[dict[str, str]]:
    sources = _Sources(root, base, changed)
    affected = tuple(
        behavior
        for behavior in behaviors
        if changed_definitions(root, base, changed, behavior.implementations)
        or any(
            path in changed
            and _delivery_fingerprint(sources.module(path), symbol, names)
            != _delivery_fingerprint(sources.module(path, old=True), symbol, names)
            for path, symbol, names in behavior.delivery_sites
        )
    )
    if not affected:
        return []
    hints = {part for behavior in affected for part in behavior.entry.split(".")[-2:]}
    selected: set[tuple[str, str]] = set()
    for path in test_paths:
        name = path.relative_to(root).as_posix()
        body = sources.read(name)
        if not any(hint in body for hint in hints):
            continue
        module = sources.module(name)
        selected.update(
            (name, f"shared-behavior:{reference}")
            for kind, reference in _uses(module.body, module.package, {}, behaviors=affected)
            if kind == "shared-behavior"
        )
    return [{"test": test, "reason": reason} for test, reason in sorted(selected)]


def registered_module_names(root: pathlib.Path, base: str, changed: set[str], source: str, names: tuple[str, ...]) -> set[str]:
    sources = _Sources(root, base, changed)
    return {
        element.value
        for old in (True, False)
        for name in names
        if isinstance(value := sources.module(source, old=old).assigned_value(name), ast.List | ast.Tuple)
        for element in value.elts
        if isinstance(element, ast.Constant) and isinstance(element.value, str) and element.value.isidentifier()
    }


def _delivery_fingerprint(module: _Module, symbol: str, names: tuple[str, ...]) -> tuple[str, ...]:
    fingerprints: list[str] = []

    def visit(item: ast.AST, conditions: tuple[str, ...]) -> None:
        if isinstance(item, ast.If):
            condition = ast.dump(item.test)
            for child in item.body:
                visit(child, (*conditions, f"if:{condition}"))
            for child in item.orelse:
                visit(child, (*conditions, f"else:{condition}"))
            return
        if isinstance(item, ast.Call) and _qualified(item.func, module.imports) in names:
            fingerprints.append(repr((*conditions, ast.dump(item))))
        for child in ast.iter_child_nodes(item):
            visit(child, conditions)

    if (node := module.definitions.get(symbol)) is not None:
        visit(node, ())
    return tuple(fingerprints)


def _literal_path(value: ast.AST) -> pathlib.Path | None:
    if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
        return None
    return pathlib.Path(value.value)


def _resolved_path(path: pathlib.Path, cwd: pathlib.Path | None) -> pathlib.Path | None:
    if path.is_absolute():
        return path.resolve()
    return (cwd / path).resolve() if cwd is not None else None


def _path_arguments(arguments: list[ast.expr]) -> list[str] | None:
    parts = [arg.value for arg in arguments if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
    return parts if len(parts) == len(arguments) else None


def _static_path(
    node: ast.AST,
    file: pathlib.Path | None,
    bindings: Mapping[str, pathlib.Path],
    imports: dict[str, str],
    cwd: pathlib.Path | None,
) -> pathlib.Path | None:
    if isinstance(node, ast.Name):
        return bindings.get(node.id)
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        return path.parent if (path := _static_path(node.value, file, bindings, imports, cwd)) is not None else None
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "parents"
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, int)
        and not isinstance(node.slice.value, bool)
        and (path := _static_path(node.value.value, file, bindings, imports, cwd)) is not None
    ):
        return path.parents[node.slice.value] if 0 <= node.slice.value < len(path.parents) else None
    if (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Div)
        and isinstance(node.right, ast.Constant)
        and isinstance(node.right.value, str)
        and (path := _static_path(node.left, file, bindings, imports, cwd)) is not None
    ):
        return path / node.right.value
    if not isinstance(node, ast.Call) or node.keywords:
        return None
    if _qualified(node.func, imports) == "pathlib.Path":
        if len(node.args) == 1 and isinstance(node.args[0], ast.Name) and node.args[0].id == "__file__":
            return file
        if (parts := _path_arguments(node.args)) is not None:
            return pathlib.Path(*parts)
    if isinstance(node.func, ast.Attribute):
        base = _static_path(node.func.value, file, bindings, imports, cwd)
        if base is None:
            return None
        if node.func.attr == "resolve" and not node.args:
            return _resolved_path(base, cwd)
        parts = _path_arguments(node.args)
        if parts is not None:
            if node.func.attr == "joinpath":
                return base.joinpath(*parts)
            if len(parts) == 1:
                try:
                    if node.func.attr == "with_name":
                        return base.with_name(parts[0])
                    if node.func.attr == "with_suffix":
                        return base.with_suffix(parts[0])
                    if node.func.attr == "with_stem":
                        return base.with_stem(parts[0])
                except ValueError:
                    return None
    return None


def _paths_read(
    body: Iterable[ast.stmt],
    file: pathlib.Path | None,
    paths: Mapping[str, pathlib.Path],
    imports: Mapping[str, str],
    parameters: set[str],
    *,
    cwd: pathlib.Path | None,
    class_scope: bool = False,
    workflow_scope_readers: set[str] | None = None,
) -> Iterator[pathlib.Path]:
    nodes = list(_scope_nodes(body))
    counts = _binding_counts(nodes)
    local = {name: path for name, path in paths.items() if not counts[name] and name not in parameters}
    qualified = {name: value for name, value in imports.items() if not counts[name] and name not in parameters}
    if not counts["open"] and "open" not in parameters:
        qualified.setdefault("open", "builtins.open")
    qualified.update((name, value) for name, value in _imports(body, "") if counts[name] == 1)
    if counts["__file__"] or "__file__" in parameters:
        file = None
    if any(
        isinstance(node, ast.Call)
        and (getattr(node.func, "attr", None) == "chdir" or _qualified(node.func, qualified) == "os.chdir")
        for node in nodes
    ):
        cwd = None
    for name, _statement, value in _assignments(body):
        if (
            counts[name] == 1
            and name not in parameters
            and (path := _static_path(value, file, local, qualified, cwd)) is not None
        ):
            local[name] = path
    outer_paths = paths if class_scope else local
    outer_imports = imports if class_scope else qualified
    for node in nodes:
        if isinstance(node, _FUNCTIONS):
            args = {arg.arg for arg in ast.iter_child_nodes(node.args) if isinstance(arg, ast.arg)}
            yield from _paths_read(
                node.body,
                file,
                outer_paths,
                outer_imports,
                args,
                cwd=cwd,
                workflow_scope_readers=(workflow_scope_readers or set())
                - args
                - _binding_counts(_scope_nodes(node.body)).keys(),
            )
        elif isinstance(node, ast.ClassDef):
            yield from _paths_read(node.body, file, outer_paths, outer_imports, set(), cwd=cwd, class_scope=True)
        if not isinstance(node, ast.Call):
            continue
        path = _read_path(node, file, local, qualified, cwd)
        if (
            workflow_scope_readers
            and node.args
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "load_scope"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in workflow_scope_readers
        ):
            path = _static_path(node.args[0], file, local, qualified, cwd)
        if path is not None and (resolved := _resolved_path(path, cwd)) is not None:
            yield resolved


def _read_path(
    node: ast.Call,
    file: pathlib.Path | None,
    paths: Mapping[str, pathlib.Path],
    imports: dict[str, str],
    cwd: pathlib.Path | None,
) -> pathlib.Path | None:
    if _qualified(node.func, imports) == "builtins.open" and _read_mode(node, 1):
        target = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "file"), None)
        if target is not None:
            return _literal_path(target) or _static_path(target, file, paths, imports, cwd)
    if isinstance(node.func, ast.Attribute) and (
        node.func.attr in {"read_text", "read_bytes"} or (node.func.attr == "open" and _read_mode(node, 0))
    ):
        return _static_path(node.func.value, file, paths, imports, cwd)
    return None


def _read_mode(call: ast.Call, position: int) -> bool:
    mode = next((keyword.value for keyword in call.keywords if keyword.arg == "mode"), None)
    if mode is None and len(call.args) > position:
        mode = call.args[position]
    return mode is None or (isinstance(mode, ast.Constant) and mode.value in ("r", "rb", "rt"))


def required_read_tests(root: pathlib.Path, test_paths: Iterable[pathlib.Path], changed: Iterable[str]) -> list[dict[str, str]]:
    wanted = {root / name for name in changed}
    if not wanted:
        return []
    names = re.compile("|".join(re.escape(name) for name in sorted({path.name for path in wanted})))
    tests: list[dict[str, str]] = []
    for path in sorted(test_paths):
        body = path.read_text(encoding="utf-8")
        if not names.search(body) or not any(reader in body for reader in ("read_text", "read_bytes", "open")):
            continue
        reads = set(_paths_read(ast.parse(body, filename=str(path)).body, path, {}, {}, set(), cwd=root))
        tests.extend(
            {"test": path.relative_to(root).as_posix(), "reason": f"direct-file-read:{source.relative_to(root).as_posix()}"}
            for source in sorted(reads & wanted)
        )
    return tests


_CI_WORKFLOW = ".github/workflows/ci.yaml"
_CI_OWNER = "scripts/ci_owner.py"
_CI_HELPERS = "_test_helpers.py"
_CI_FIXTURE = "_test_helpers._workflow_fixture"
_CI_LOADER = "_test_helpers.load_workflow"
_CI_STEP = "_test_helpers.workflow_step_source"


def _runs_ci_owner(source: str) -> bool:
    workflow = yaml.load(source, Loader=yaml.BaseLoader)
    job = (workflow or {}).get("jobs", {}).get("common-ci-owner", {})
    for step in job.get("steps", ()):
        words = shlex.shlex(step.get("run", ""), posix=True)
        words.whitespace_split = True
        words.commenters = ""
        command = words.get_token()
        if command and pathlib.PurePosixPath(command).name in {"python", "python3"} and words.get_token() == _CI_OWNER:
            return True
    return False


def _loads_workflow_scope(body: list[ast.stmt], file: pathlib.Path, root: pathlib.Path) -> bool:
    imports = dict(_imports(body, ""))
    specs = {
        name
        for name, _, node in _assignments(body)
        if isinstance(node, ast.Call)
        and _qualified(node.func, imports) == "importlib.util.spec_from_file_location"
        and len(node.args) >= 2
        and _static_path(node.args[1], file, {}, imports, root) == file.with_name("ci_pytest_scope.py")
    }
    readers = {
        name
        for name, _, node in _assignments(body)
        if isinstance(node, ast.Call)
        and _qualified(node.func, imports) == "importlib.util.module_from_spec"
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id in specs
    }
    return (root / _CI_WORKFLOW) in set(_paths_read(body, file, {}, {}, set(), cwd=root, workflow_scope_readers=readers))


def _reads_owner_step(module: _Module) -> bool:
    for node in module.body:
        if not isinstance(node, _FUNCTIONS):
            continue
        uses = {reference for _, reference in _uses([node], module.package, module.imports)}
        for child in ast.walk(node):
            if (
                isinstance(child, ast.Subscript)
                and isinstance(child.slice, ast.Constant)
                and child.slice.value == "common-ci-owner"
                and _CI_STEP in uses
                and "_test_helpers.workflow_jobs" in uses
            ):
                return True
            if (
                isinstance(child, ast.Call)
                and child.args
                and isinstance(child.args[0], ast.Name)
                and child.args[0].id == "workflow_data"
                and _qualified(child.func, module.imports) == "_test_helpers.direct_pytest_targets"
            ):
                return True
    return False


def required_ci_input_tests(
    root: pathlib.Path, test_paths: Iterable[pathlib.Path], changed: set[str], *, base: str
) -> list[dict[str, str]]:
    if not changed.intersection({_CI_WORKFLOW, _CI_OWNER, _CI_HELPERS}):
        return []
    sources = _Sources(root, base, changed)
    helpers, previous = sources.module(_CI_HELPERS), sources.module(_CI_HELPERS, old=True)
    loader = helpers.fingerprint("load_workflow") != previous.fingerprint("load_workflow")
    fixture = helpers.fingerprint("_workflow_fixture") != previous.fingerprint("_workflow_fixture")
    workflow = _CI_WORKFLOW in changed
    owner = _CI_OWNER in changed
    owner_job = owner and (_runs_ci_owner(sources.read(_CI_WORKFLOW)) or _runs_ci_owner(sources.read(_CI_WORKFLOW, old=True)))
    selected = []
    for path in sorted(test_paths):
        name = path.relative_to(root).as_posix()
        text = sources.read(name)
        if not any(hint in text for hint in ("_test_helpers", "ci_owner", "ci_pytest_scope")):
            continue
        module = sources.module(name)
        references = {reference for kind, reference in _uses(module.body, module.package, {}) if kind == "import"}
        uses_fixture = _CI_FIXTURE in module.imports.values() and any(
            isinstance(node, ast.arg) and node.arg == "workflow_data"
            for node in ast.walk(ast.Module(body=module.body, type_ignores=[]))
        )
        uses_loader = _CI_LOADER in references
        uses_owner = any(
            reference.partition(".")[0] == "ci_owner"
            or reference == "scripts.ci_owner"
            or reference.startswith("scripts.ci_owner.")
            for reference in references
        )
        if owner and (uses_owner or (owner_job and _reads_owner_step(module))):
            selected.append({"test": name, "reason": "ci-owner-use"})
        elif (
            ((workflow or fixture or loader) and uses_fixture)
            or ((workflow or loader) and uses_loader)
            or (workflow and "ci_pytest_scope" in text and _loads_workflow_scope(module.body, path, root))
        ):
            selected.append({"test": name, "reason": "ci-workflow-use"})
    return selected


def _methods(node: ast.ClassDef) -> dict[str, tuple[tuple[str, ...], ...]]:
    signatures: dict[str, list[tuple[str, ...]]] = {}
    for method in node.body:
        if isinstance(method, _FUNCTIONS):
            signatures.setdefault(method.name, []).append(
                (
                    type(method).__name__,
                    ast.dump(method.args),
                    ast.dump(method.returns) if method.returns else "",
                    *(ast.dump(parameter) for parameter in method.type_params),
                    *(ast.dump(decorator) for decorator in method.decorator_list),
                )
            )
    return {name: tuple(nodes) for name, nodes in signatures.items()}


def _changed_methods(sources: _Sources) -> dict[tuple[str, str], set[str]]:
    changed = {}
    for path in sorted(sources.changed):
        if "class" not in sources.read(path):
            continue
        for name, node in sources.module(path).definitions.items():
            if not isinstance(node, ast.ClassDef):
                continue
            previous = sources.module(path, old=True).definitions.get(name)
            new_methods = _methods(node)
            if not isinstance(previous, ast.ClassDef):
                continue
            old_methods = _methods(previous)
            names = {name for name in new_methods.keys() | old_methods.keys() if new_methods.get(name) != old_methods.get(name)}
            if names:
                changed[path, name] = names
    return changed


def _base_classes(sources: _Sources, path: str, node: ast.ClassDef) -> Iterator[tuple[str, str]]:
    module = sources.module(path)
    for base in node.bases:
        value = base.value if isinstance(base, ast.Subscript) else base
        reference = _qualified(value, module.imports)
        if reference and (chain := sources.reexport_chain(reference, path, old=False, explicit=False)):
            yield chain[-1]
        elif isinstance(value, ast.Name) and module.bindings[value.id] == 1:
            yield path, value.id


def _ancestor_matches(
    sources: _Sources,
    changed: Mapping[tuple[str, str], set[str]],
    path: str,
    node: ast.ClassDef,
    methods: set[str],
) -> Iterator[tuple[str, str, str]]:
    seen = {(path, node.name)}
    pending = list(_base_classes(sources, path, node))
    while pending:
        base = pending.pop()
        if base not in seen:
            seen.add(base)
            for method in sorted(changed.get(base, set()) & methods):
                yield *base, method
            if isinstance(base_node := sources.module(base[0]).definitions.get(base[1]), ast.ClassDef):
                pending.extend(_base_classes(sources, base[0], base_node))


def required_override_checks(
    root: pathlib.Path, paths: Iterable[pathlib.Path], changed_paths: Iterable[str], *, base: str
) -> list[dict[str, str]]:
    changed = {name for name in changed_paths if name.endswith(".py")}
    if not changed:
        return []
    sources = _Sources(root, base, changed)
    signatures = _changed_methods(sources)
    names = {method for methods in signatures.values() for method in methods}
    if not names:
        return []
    method_def = re.compile(r"\bdef\s+(?:" + "|".join(re.escape(name) for name in sorted(names)) + r")\s*[\[(]")
    rows = set()
    for path in sorted(paths):
        name = path.relative_to(root).as_posix()
        body = sources.read(name)
        if "class" not in body or not method_def.search(body):
            continue
        for node in sources.module(name).definitions.values():
            if isinstance(node, ast.ClassDef) and (methods := _methods(node).keys() & names):
                for source, parent, method in _ancestor_matches(sources, signatures, name, node, methods):
                    rows.add((name, f"override:{source}:{parent}.{method}"))
    return [{"path": path, "reason": reason} for path, reason in sorted(rows)]


def removed_import_users(
    root: pathlib.Path, paths: Iterable[pathlib.Path], changes: Mapping[str, str], *, base: str
) -> set[str]:
    changed = {name for name in changes if name.endswith(".py")}
    sources = _Sources(root, base, changed)
    removed: set[tuple[str, str]] = set()
    for name in changed:
        if changes[name] == "D":
            removed.add((name, ""))
        elif changes[name] != "A":
            previous = sources.module(name, old=True)
            current = sources.module(name)
            removed.update((name, symbol) for symbol in previous.bindings.keys() - current.bindings.keys())
    if not removed:
        return set()
    words = {symbol or pathlib.PurePosixPath(name).stem for name, symbol in removed}
    words.update(
        pathlib.PurePosixPath(name).parent.name for name, symbol in removed if not symbol and name.endswith("/__init__.py")
    )
    shortlist = re.compile(r"\b(?:" + "|".join(re.escape(word) for word in sorted(words) if word) + r")\b")
    result = set()
    for path in paths:
        name = path.relative_to(root).as_posix()
        if not path.is_file():
            continue
        references: set[str] = set()
        for old in (False, True) if name in changed else (False,):
            if shortlist.search(sources.read(name, old=old)):
                references.update(_module_import_references(sources.module(name, old=old)))
        for reference in references:
            chain = sources.reexport_chain(reference, name, old=True, explicit=False)
            if any((source, symbol) in removed or (source, "") in removed for source, symbol in chain):
                result.add(name)
                break
    return result


def _module_import_references(module: _Module) -> Iterator[str]:
    yield from (reference for kind, reference in _uses(module.body, module.package, {}) if kind == "import")
    for statement in ast.walk(ast.Module(body=module.body, type_ignores=[])):
        if isinstance(statement, ast.Import):
            yield from (alias.name for alias in statement.names)
        elif isinstance(statement, ast.ImportFrom):
            yield from (reference for _, reference in _imports([statement], module.package))
