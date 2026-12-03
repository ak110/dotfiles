import ast
import pathlib
import re
import shlex
from collections.abc import Iterable, Iterator, Mapping

import yaml

from scripts.verification_script_uses import (
    _FUNCTIONS,
    _assignments,
    _binding_counts,
    _imports,
    _Module,
    _qualified,
    _scope_nodes,
    _Sources,
    _uses,
)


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
