import ast
import os
import pathlib
import re
import subprocess
import symtable
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property
from importlib.util import resolve_name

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


def _namespace_name(node: ast.expr, imports: dict[str, str]) -> ast.expr | None:
    if not isinstance(node, ast.Call) or _qualified(node.func, imports) != "argparse.Namespace":
        return None
    names = [keyword.value for keyword in node.keywords if keyword.arg == "script_name"]
    return names[0] if len(names) == 1 and all(keyword.arg is not None for keyword in node.keywords) else None


def _string(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _namespace_script(node: ast.expr, imports: dict[str, str]) -> str | None:
    return _string(_namespace_name(node, imports))


def _launches_atk(node: ast.expr, caller: str, imports: dict[str, str]) -> bool:
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "str"
        and len(node.args) == 1
        and not node.keywords
        and isinstance(path := node.args[0], ast.BinOp)
        and isinstance(path.op, ast.Div)
        and _string(path.right) == "atk.py"
        and isinstance(parent := path.left, ast.Subscript)
        and isinstance(index := parent.slice, ast.Constant)
        and type(index.value) is int
        and isinstance(parents := parent.value, ast.Attribute)
        and parents.attr == "parents"
        and isinstance(source := parents.value, ast.Call)
        and _qualified(source.func, imports) == "pathlib.Path"
        and len(source.args) == 1
        and not source.keywords
        and isinstance(file := source.args[0], ast.Name)
        and file.id == "__file__"
    ):
        return False
    locations = pathlib.PurePosixPath(caller).parents
    return (
        0 <= index.value < len(locations)
        and (locations[index.value] / "atk.py").as_posix() == f"{_PLUGIN}/agent_toolkit/atk.py"
    )


def _command_slot(
    call: ast.Call, caller: str, imports: dict[str, str], *, builtins_available: bool
) -> tuple[ast.expr, bool] | None:
    if (namespace := _dispatch_argument(call, imports)) is not None:
        name = _namespace_name(namespace, imports)
        return (name, False) if name is not None else None
    if not call.args or not isinstance(argv := call.args[0], ast.List | ast.Tuple):
        return None
    function = _qualified(call.func, imports)
    command_index = 0
    if function == "subprocess.run":
        if (
            len(argv.elts) < 4
            or not builtins_available
            or _qualified(argv.elts[0], imports) != "sys.executable"
            or not _launches_atk(argv.elts[1], caller, imports)
            or any(keyword.arg in {None, "shell", "executable"} for keyword in call.keywords)
        ):
            return None
        command_index = 2
    elif function != "agent_toolkit.atk.main" or len(call.args) != 1 or call.keywords:
        return None
    if len(argv.elts) > command_index + 1 and _string(argv.elts[command_index]) == "run-script":
        name = argv.elts[command_index + 1]
        return (name.value, True) if isinstance(name, ast.Starred) else (name, False)
    return None


@dataclass(frozen=True)
class _ScriptWrapper:
    definition: ast.FunctionDef | ast.AsyncFunctionDef
    slots: tuple[tuple[ast.expr, bool], ...]

    def commands(self, call: ast.Call) -> Iterator[str]:
        arguments = self.definition.args
        if any(isinstance(arg, ast.Starred) for arg in call.args) or any(item.arg is None for item in call.keywords):
            return
        parameters = [*arguments.posonlyargs, *arguments.args]
        if len(call.args) > len(parameters) and arguments.vararg is None:
            return
        values = dict(
            zip((p.arg for p in parameters[len(parameters) - len(arguments.defaults) :]), arguments.defaults, strict=True)
        )
        values.update(
            (p.arg, default)
            for p, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True)
            if default is not None
        )
        positional = dict(zip((p.arg for p in parameters), call.args, strict=False))
        named = {p.arg for p in [*arguments.args, *arguments.kwonlyargs]}
        if any(k.arg in positional or (k.arg not in named and arguments.kwarg is None) for k in call.keywords):
            return
        values.update(positional)
        values.update((k.arg, k.value) for k in call.keywords if k.arg is not None and k.arg in named)
        if any(p.arg not in values for p in [*parameters, *arguments.kwonlyargs]):
            return
        for expression, argv in self.slots:
            value = values.get(expression.id) if isinstance(expression, ast.Name) else expression
            if argv:
                value = value.elts[0] if isinstance(value, ast.List | ast.Tuple) and value.elts else None
            if (name := _string(value)) is not None:
                yield name


def _script_wrappers(
    body: list[ast.stmt], package: str, imports: dict[str, str], bound: Counter[str], caller: str
) -> Iterator[tuple[str, _ScriptWrapper]]:
    for definition in body:
        if not isinstance(definition, _FUNCTIONS) or bound[definition.name] != 1 or definition.decorator_list:
            continue
        nodes = list(_scope_nodes(definition.body))
        local = _binding_counts(nodes)
        parameters = {arg.arg for arg in ast.iter_child_nodes(definition.args) if isinstance(arg, ast.arg)}
        bindings = {name: value for name, value in imports.items() if name not in local and name not in parameters}
        bindings.update(
            (name, value) for name, value in _imports(definition.body, package) if local[name] == 1 and name not in parameters
        )
        builtins_available = all(
            name not in local and name not in parameters and name not in bound for name in ("str", "__file__")
        )
        slots = []
        arguments = []
        for node in nodes:
            if not isinstance(node, ast.Call):
                continue
            if (namespace := _dispatch_argument(node, bindings)) is not None:
                arguments.append(namespace)
            if (slot := _command_slot(node, caller, bindings, builtins_available=builtins_available)) is not None:
                slots.append(slot)
        slots.extend(
            (expression, False) for expression in _local_dispatch_names(definition.body, nodes, bindings, local, arguments)
        )
        nonlocal_names = (
            {name for node in ast.walk(definition) if isinstance(node, ast.Nonlocal) for name in node.names} if slots else set()
        )
        slots = [
            (expression, argv)
            for expression, argv in slots
            if _string(expression) is not None
            or isinstance(expression, ast.Name)
            and expression.id in parameters
            and expression.id not in local
            and expression.id not in nonlocal_names
        ]
        allowed = {expression for expression, argv in slots if argv}
        escaped = (
            {
                node.id
                for statement in definition.body
                for node in ast.walk(statement)
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node not in allowed
            }
            if allowed
            else set()
        )
        slots = [
            (expression, argv)
            for expression, argv in slots
            if not argv or not isinstance(expression, ast.Name) or expression.id not in escaped
        ]
        if slots:
            yield definition.name, _ScriptWrapper(definition, tuple(slots))


def _local_dispatch_names(
    body: list[ast.stmt], nodes: list[ast.AST], imports: dict[str, str], bound: Counter[str], arguments: list[ast.expr]
) -> Iterator[ast.expr]:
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
            and (script := _namespace_name(statement.value, imports)) is not None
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
    caller: str = "",
    outer_wrappers: dict[str, _ScriptWrapper] | None = None,
) -> Iterator[tuple[str, str]]:
    nodes = list(_scope_nodes(body))
    bound = _binding_counts(nodes)
    inherited = {name: value for name, value in outer.items() if name not in bound and name not in parameters}
    imports = inherited | {
        name: value for name, value in _imports(body, package) if bound[name] == 1 and name not in parameters
    }
    inherited_wrappers = {
        name: wrap for name, wrap in (outer_wrappers or {}).items() if name not in bound and name not in parameters
    }
    local_wrappers = dict(_script_wrappers(body, package, imports, bound, caller)) if caller and not class_scope else {}
    wrappers = inherited_wrappers | local_wrappers
    if wrappers:
        for statement in body:
            for child in ast.walk(statement):
                if isinstance(child, ast.Global | ast.Nonlocal):
                    for name in child.names:
                        wrappers.pop(name, None)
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
            if (
                isinstance(node.func, ast.Name)
                and (wrapper := wrappers.get(node.func.id))
                and (node.func.id not in local_wrappers or node.lineno > wrapper.definition.lineno)
            ):
                yield from (("dispatch", name) for name in wrapper.commands(node))
        elif isinstance(node, _FUNCTIONS):
            yield from _uses(
                node.body,
                package,
                outer if class_scope else imports,
                parameters=frozenset(child.arg for child in ast.iter_child_nodes(node.args) if isinstance(child, ast.arg)),
                function_scope=True,
                behaviors=behaviors,
                caller=caller,
                outer_wrappers=outer_wrappers if class_scope else wrappers,
            )
        elif isinstance(node, ast.ClassDef):
            yield from _uses(
                node.body,
                package,
                outer if class_scope else imports,
                class_scope=True,
                behaviors=behaviors,
                caller=caller,
                outer_wrappers=outer_wrappers if class_scope else wrappers,
            )
    if function_scope:
        yield from (
            ("dispatch", name)
            for expression in _local_dispatch_names(body, nodes, imports, bound, arguments)
            if (name := _string(expression)) is not None
        )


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
        module_names.update(("script_name", "run-script"))
    if not module_names:
        return []
    hints = re.compile(r"\b(?:" + "|".join(re.escape(name) for name in sorted(module_names)) + r")\b")
    found: set[tuple[str, str]] = set()
    for path in sorted(set(test_paths)):
        name = path.relative_to(root).as_posix()
        # 相対importで使うパッケージの再公開名には、利用側にパッケージ名が現れない。 pyfltr: allow-comment
        if not hints.search(body := sources.read(name)) and not packages.intersection(pathlib.PurePosixPath(name).parents):
            continue
        for kind, reference in set(
            _uses(ast.parse(body, filename=name).body, _package(name), {}, caller=name if affected else "")
        ):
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
    observed: list[tuple[ast.AST, tuple[tuple[str, ast.expr], ...], set[str]]] = []

    def visit(item: ast.AST, conditions: tuple[tuple[str, ast.expr], ...]) -> None:
        if isinstance(item, ast.If):
            for child in item.body:
                visit(child, (*conditions, ("if", item.test)))
            for child in item.orelse:
                visit(child, (*conditions, ("else", item.test)))
            return
        if isinstance(item, ast.Call) and _qualified(item.func, module.imports) in names:
            observed.append((item, conditions, set()))
        if isinstance(item, ast.Assign | ast.AnnAssign | ast.AugAssign | ast.NamedExpr):
            targets = item.targets if isinstance(item, ast.Assign) else [item.target]
            if written := {name for target in targets for name in _names(target)}:
                observed.append((item, conditions, written))
        if not isinstance(item, (*_FUNCTIONS, ast.ClassDef, ast.Lambda)):
            for child in ast.iter_child_nodes(item):
                visit(child, conditions)

    if isinstance(node := module.definitions.get(symbol), _FUNCTIONS):
        for statement in node.body:
            visit(statement, ())
    needed: set[str] = set()
    fingerprints = []
    for item, conditions, written in reversed(observed):
        if written and not written & needed:
            continue
        needed.update(
            name.id
            for expression in (item, *(guard for _arm, guard in conditions))
            for name in ast.walk(expression)
            if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Load)
        )
        fingerprints.append(repr((tuple((arm, ast.dump(guard)) for arm, guard in conditions), ast.dump(item))))
    return tuple(reversed(fingerprints))
