"""基点からHEADまでに撤去・改名した定義名への、残った参照を探す。  pyfltr: allow-comment

撤去した名前を文字列や属性で参照する箇所（`monkeypatch.setattr`の対象名、`getattr`の名前、`mock.patch`の対象パス）は
型検査で見つからないため、`--review-static`から呼んで、レビューへ渡す前に見つける。
変わった`.py`と削除した`.py`の構文木を前後で比べ、消えた最上位の定義（関数、クラス、代入、import）、
クラスの属性、fixtureを集め、追跡ファイル全体から語の単位で引く。
参照先が撤去した定義だと分かる一致（元のモジュールを経由する参照、元のモジュールから名前をimportする文とその利用）
が残るときだけ終了コード1とし、他の同名の一致は調査候補として出すだけにする。
実行時に名前を組み立てる参照（文字列の連結で作る属性名や対象パス）は静的に解決できず、候補にも出ないことがある。
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import dataclasses
import functools
import gc
import os
import pathlib
import re
import subprocess
import sys
from collections.abc import Generator

from agent_toolkit._atk import outcome
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command

_QUERY_TIMEOUT_SECONDS = 60
_ATTRIBUTE_CALLS = frozenset({"setattr", "getattr", "hasattr", "delattr", "object"})
_FIXTURE_STRING_CALLS = frozenset({"getfixturevalue", "usefixtures"})
_MAX_CANDIDATES_PER_NAME = 5
_MAX_CANDIDATE_NAMES = 20
_WORD = re.compile(rb"[A-Za-z0-9_]+")
_BINARY_PROBE_BYTES = 8000
_PLUGIN_OPTION = re.compile(r'"-p",\s*"([\w.]+)"')


@dataclasses.dataclass(frozen=True)
class Removed:
    path: str
    module: str
    name: str
    kind: str
    owner: str | None = None

    @property
    def label(self) -> str:
        qualified = f"{self.owner}.{self.name}" if self.owner else self.name
        return f"{self.module}.{qualified}"


@dataclasses.dataclass
class Report:
    blocking: dict[Removed, list[str]] = dataclasses.field(default_factory=dict)
    candidates: dict[Removed, list[str]] = dataclasses.field(default_factory=dict)
    notices: list[str] = dataclasses.field(default_factory=list)


def _git(root: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return git_command.run(list(args), root, capture_output=True, check=check, timeout=_QUERY_TIMEOUT_SECONDS)


def module_name(root: pathlib.Path, relative: str, packages: frozenset[str] | None = None) -> str:
    """`packages`を渡すと、その`__init__.py`の一覧でパッケージを判定する（削除済みのファイル用）。  pyfltr: allow-comment"""
    path = pathlib.PurePosixPath(relative)
    parts = [] if path.name == "__init__.py" else [path.stem]
    directory = path.parent
    for name in reversed(path.parent.parts):
        init = directory / "__init__.py"
        if not (str(init) in packages if packages is not None else (root / init).is_file()):
            break
        parts.insert(0, name)
        directory = directory.parent
    return ".".join(parts)


def _is_fixture(decorator: ast.expr) -> tuple[bool, str | None]:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    name = target.attr if isinstance(target, ast.Attribute) else target.id if isinstance(target, ast.Name) else None
    if name != "fixture":
        return False, None
    if isinstance(decorator, ast.Call):
        for keyword in decorator.keywords:
            if keyword.arg == "name" and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
                return True, keyword.value.value
    return True, None


def _top_level_statements(body: list[ast.stmt]) -> list[ast.stmt]:
    statements: list[ast.stmt] = []
    for node in body:
        statements.append(node)
        if isinstance(node, ast.If):
            statements.extend(_top_level_statements(node.body + node.orelse))
        elif isinstance(node, ast.Try):
            handlers = [statement for handler in node.handlers for statement in handler.body]
            statements.extend(_top_level_statements(node.body + handlers + node.orelse + node.finalbody))
        elif isinstance(node, ast.With):
            statements.extend(_top_level_statements(node.body))
    return statements


def _target_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for element in target.elts for name in _target_names(element)]
    return []


def definitions(tree: ast.Module) -> tuple[dict[str, str], dict[tuple[str, str], str], bool]:
    """最上位の名前と種類、クラスの属性、`import *`の有無を返す。  pyfltr: allow-comment"""
    names: dict[str, str] = {}
    attributes: dict[tuple[str, str], str] = {}
    star = False
    for node in _top_level_statements(tree.body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names[node.name] = "定義"
            for decorator in node.decorator_list:
                fixture, alias = _is_fixture(decorator)
                if fixture:
                    names[alias or node.name] = "fixture"
        elif isinstance(node, ast.ClassDef):
            names[node.name] = "クラス"
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    attributes[(node.name, member.name)] = "属性"
                elif isinstance(member, ast.Assign):
                    for target in member.targets:
                        attributes.update({(node.name, name): "属性" for name in _target_names(target)})
                elif isinstance(member, ast.AnnAssign) and isinstance(member.target, ast.Name):
                    attributes[(node.name, member.target.id)] = "属性"
        elif isinstance(node, ast.TypeAlias):
            names[node.name.id] = "型別名"
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                names.update({name: "定義" for name in _target_names(target)})
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and isinstance(node.target, ast.Name):
            names.setdefault(node.target.id, "定義")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.setdefault(alias.asname or alias.name.split(".")[0], "import")
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    star = True
                elif node.module != "__future__":
                    names.setdefault(alias.asname or alias.name, "import")
    return names, attributes, star


def _parse(source: bytes, label: str, report: Report) -> ast.Module | None:
    try:
        return ast.parse(source.decode("utf-8", errors="replace"))
    except SyntaxError as error:
        report.notices.append(f"{label}を構文解析できないため撤去した名前を集めない: {error}")
        return None


def _module_index(root: pathlib.Path, modules: dict[str, str]) -> dict[str, str]:
    if not modules:
        tracked = _git(root, "ls-files", "-z", "--", "*.py").stdout.split(b"\0")
        modules.update({module_name(root, os.fsdecode(name)): os.fsdecode(name) for name in tracked if name})
    return modules


def _fixture_alias(tree: ast.Module | None, function: str) -> str | None:
    for node in _top_level_statements(tree.body) if tree else []:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function:
            for decorator in node.decorator_list:
                fixture, alias = _is_fixture(decorator)
                if fixture:
                    return alias or function
    return None


def _fixture_still_provided(root: pathlib.Path, relative: str, after: ast.Module, name: str, modules: dict[str, str]) -> bool:
    """HEADで同じ名前のfixtureを、importした関数、上位の`conftest.py`、`addopts`の`-p`のプラグインが提供するかを返す。

    プラグインは別のモジュールのfixtureを代入で公開するため、最上位の名前があれば提供しているとみなす。
    pyfltr: allow-comment
    """
    module = module_name(root, relative)
    for node in _top_level_statements(after.body):
        if isinstance(node, ast.ImportFrom) and (source := _module_index(root, modules).get(_resolve_from(module, node))):
            tree = _parse_file(root / source)
            if any(_fixture_alias(tree, alias.name) == name for alias in node.names):
                return True
    directory = pathlib.PurePosixPath(relative).parent
    for parent in (directory, *directory.parents):
        conftest = root / parent / "conftest.py"
        if str(parent / "conftest.py") != relative and conftest.is_file():
            tree = _parse_file(conftest)
            if tree and definitions(tree)[0].get(name) == "fixture":
                return True
    settings = root / "pyproject.toml"
    for plugin in _PLUGIN_OPTION.findall(settings.read_text(encoding="utf-8")) if settings.is_file() else []:
        source = _module_index(root, modules).get(plugin)
        if source and (tree := _parse_file(root / source)) and name in definitions(tree)[0]:
            return True
    return False


def _blobs(root: pathlib.Path, specs: list[str]) -> dict[str, bytes]:
    """`<commit>:<パス>`ごとの内容を、1回の`git cat-file`で読む。  pyfltr: allow-comment"""
    output = git_command.run(
        ["cat-file", "--batch", "-z"],
        root,
        capture_output=True,
        check=True,
        input=b"".join(os.fsencode(spec) + b"\0" for spec in specs),
        timeout=_QUERY_TIMEOUT_SECONDS,
    ).stdout
    blobs: dict[str, bytes] = {}
    position = 0
    for spec in specs:
        header_end = output.index(b"\n", position)
        size = int(output[position:header_end].rsplit(b" ", 1)[1])
        blobs[spec] = output[header_end + 1 : header_end + 1 + size]
        position = header_end + size + 2
    return blobs


def removed_names(root: pathlib.Path, base: str, report: Report) -> list[Removed]:
    changes = _git(
        root, "diff", "--no-ext-diff", "--no-renames", "--name-status", "-z", "--diff-filter=DMT", base, "HEAD", "--", "*.py"
    ).stdout.split(b"\0")
    removed: list[Removed] = []
    modules: dict[str, str] = {}
    listing = _git(root, "ls-tree", "-r", "-z", "--name-only", base).stdout.split(b"\0")
    base_packages = frozenset(os.fsdecode(name) for name in listing if name.endswith(b"__init__.py"))
    changed = [(status, os.fsdecode(name)) for status, name in zip(changes[::2], changes[1::2], strict=False)]
    blobs = _blobs(
        root,
        [f"{base}:{relative}" for _, relative in changed]
        + [f"HEAD:{relative}" for status, relative in changed if status != b"D"],
    )
    for status, relative in changed:
        before = _parse(blobs[f"{base}:{relative}"], f"{base}:{relative}", report)
        if before is None:
            continue
        after: ast.Module | None = ast.Module(body=[], type_ignores=[])
        if status != b"D":
            after = _parse(blobs[f"HEAD:{relative}"], f"HEAD:{relative}", report)
        if after is None:
            continue
        old_names, old_attributes, _ = definitions(before)
        new_names, new_attributes, star = definitions(after)
        if star:
            continue
        module = module_name(root, relative, base_packages)
        for removed_name, kind in old_names.items():
            if removed_name.startswith("__"):
                continue
            if kind == "クラス" and new_names.get(removed_name) == "型別名":
                removed.append(Removed(relative, module, removed_name, "型別名へ置換"))
                continue
            if removed_name in new_names:
                continue
            if kind == "fixture" and _fixture_still_provided(root, relative, after, removed_name, modules):
                continue
            removed.append(Removed(relative, module, removed_name, kind))
        classes = {node.name for node in _top_level_statements(after.body) if isinstance(node, ast.ClassDef)}
        for (owner, attribute), kind in old_attributes.items():
            if owner in classes and (owner, attribute) not in new_attributes and not attribute.startswith("__"):
                removed.append(Removed(relative, module, attribute, kind, owner))
    return removed


def _resolve_from(module: str, node: ast.ImportFrom) -> str:
    if not node.level:
        return node.module or ""
    package = module.split(".")[: -node.level] if node.level <= module.count(".") + 1 else []
    return ".".join([*package, *([node.module] if node.module else [])])


@dataclasses.dataclass
class _Bindings:
    module_aliases: set[str] = dataclasses.field(default_factory=set)
    owner_aliases: set[str] = dataclasses.field(default_factory=set)
    imported_lines: set[int] = dataclasses.field(default_factory=set)
    imported_names: set[str] = dataclasses.field(default_factory=set)
    other_names: set[str] = dataclasses.field(default_factory=set)
    matching: set[tuple[int, str]] = dataclasses.field(default_factory=set)


@dataclasses.dataclass
class _File:
    """1つのファイルの構文木と、撤去した名前ごとに作り直さず使い回す中間結果。  pyfltr: allow-comment"""

    tree: ast.Module
    walks: dict[frozenset[tuple[int, str]], list[tuple[ast.AST, frozenset[str]]]] = dataclasses.field(default_factory=dict)

    @functools.cached_property
    def imports(self) -> list[ast.Import | ast.ImportFrom]:
        return [node for node in ast.walk(self.tree) if isinstance(node, (ast.Import, ast.ImportFrom))]

    def walk(self, matching: set[tuple[int, str]]) -> list[tuple[ast.AST, frozenset[str]]]:
        key = frozenset(matching)
        if key not in self.walks:
            self.walks[key] = _walk_with_shadows(self.tree, matching)
        return self.walks[key]


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)


def _local_names(function: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda, matching: set[tuple[int, str]]) -> set[str]:
    """関数の中で束縛する名前を返す。撤去した定義を指すimportの束縛は除く。  pyfltr: allow-comment"""
    arguments = function.args
    names = {
        argument.arg
        for argument in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg]
        if argument
    }
    declared: set[str] = set()
    stack: list[ast.AST] = list(function.body) if isinstance(function.body, list) else [function.body]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            continue
        if isinstance(node, (ast.Lambda, *_COMPREHENSIONS)):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                if (alias.lineno, local) not in matching:
                    names.add(local)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            declared.update(node.names)
        stack.extend(ast.iter_child_nodes(node))
    return names - declared


def _scoped_children(
    node: ast.AST, shadowed: frozenset[str], matching: set[tuple[int, str]]
) -> list[tuple[ast.AST, frozenset[str]]]:
    """子ノードと、その子を評価するスコープで隠れる名前の組を返す。  pyfltr: allow-comment

    関数の本体と内包表記は自身のスコープで評価し、デコレーター・既定値・注釈・最初の`for`の反復対象は
    定義の外側で評価する（Pythonの名前解決と同じ）。クラスの本体の束縛はメソッドを隠さないため数えない。
    """
    if isinstance(node, _SCOPES):
        inner = shadowed | _local_names(node, matching)
        body = node.body if isinstance(node.body, list) else [node.body]
        outer = [child for child in ast.iter_child_nodes(node) if child not in body]
        return [(child, shadowed) for child in outer] + [(child, inner) for child in body]
    if isinstance(node, _COMPREHENSIONS):
        targets = frozenset(name for generator in node.generators for name in _target_names(generator.target))
        first = node.generators[0].iter
        return [(child, shadowed if child is first else shadowed | targets) for child in _comprehension_parts(node)]
    return [(child, shadowed) for child in ast.iter_child_nodes(node)]


def _comprehension_parts(node: ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp) -> list[ast.AST]:
    parts = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
    elements: list[ast.AST] = [part for part in parts if part is not None]
    for generator in node.generators:
        elements.extend([generator.target, generator.iter, *generator.ifs])
    return elements


def _walk_with_shadows(tree: ast.Module, matching: set[tuple[int, str]]) -> list[tuple[ast.AST, frozenset[str]]]:
    """各ノードと、そのノードを評価するスコープで束縛し直されて外側の名前を隠す名前の組を返す。  pyfltr: allow-comment"""
    result: list[tuple[ast.AST, frozenset[str]]] = []
    stack: list[tuple[ast.AST, frozenset[str]]] = [(tree, frozenset())]
    while stack:
        node, shadowed = stack.pop()
        result.append((node, shadowed))
        stack.extend(_scoped_children(node, shadowed, matching))
    return result


def _bindings(file: _File, file_module: str, target: Removed) -> _Bindings:
    bindings = _Bindings()
    parent, _, leaf = target.module.rpartition(".")
    for node in file.imports:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == target.module and alias.asname:
                    bindings.module_aliases.add(alias.asname)
                    bindings.matching.add((alias.lineno, alias.asname))
        else:
            source = _resolve_from(file_module, node)
            for alias in node.names:
                local = alias.asname or alias.name
                if source == parent and alias.name == leaf:
                    bindings.module_aliases.add(local)
                    bindings.matching.add((alias.lineno, local))
                elif source == target.module and alias.name == (target.owner or target.name):
                    bindings.matching.add((alias.lineno, local))
                    if target.owner:
                        bindings.owner_aliases.add(local)
                    else:
                        bindings.imported_lines.add(alias.lineno)
                        bindings.imported_names.add(local)
                elif local == target.name:
                    bindings.other_names.add(local)
    if file_module == target.module and target.owner:
        bindings.owner_aliases.add(target.owner)
    return bindings


def _string_value(node: ast.expr) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _call_name(node: ast.Call) -> str | None:
    function = node.func
    return function.attr if isinstance(function, ast.Attribute) else function.id if isinstance(function, ast.Name) else None


def _blocking_lines(file: _File, file_module: str, target: Removed, *, fixture_scope: bool) -> set[int]:
    bindings = _bindings(file, file_module, target)
    holders = bindings.owner_aliases if target.owner else bindings.module_aliases
    usable = bindings.imported_names - bindings.other_names
    if target.kind == "型別名へ置換":
        lines: set[int] = set()
        if file_module == target.module and target.name not in bindings.other_names:
            usable = usable | {target.name}
        for node, shadowed in file.walk(bindings.matching):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            visible = holders - shadowed
            if isinstance(func, ast.Name) and func.id in usable - shadowed:
                lines.add(func.lineno)
            elif (
                isinstance(func, ast.Attribute)
                and func.attr == target.name
                and isinstance(func.value, ast.Name)
                and func.value.id in visible
            ):
                lines.add(func.end_lineno or func.lineno)
        return lines
    lines = set(bindings.imported_lines)
    if not (holders or usable or bindings.module_aliases or fixture_scope):
        return lines
    for node, shadowed in file.walk(bindings.matching):
        visible = holders - shadowed
        if isinstance(node, ast.Attribute) and node.attr == target.name:
            value = node.value
            if (isinstance(value, ast.Name) and value.id in visible) or (
                target.owner
                and isinstance(value, ast.Attribute)
                and value.attr == target.owner
                and isinstance(value.value, ast.Name)
                and value.value.id in bindings.module_aliases - shadowed
            ):
                lines.add(node.end_lineno or node.lineno)
        elif isinstance(node, ast.Name) and node.id in usable - shadowed:
            lines.add(node.lineno)
        elif isinstance(node, ast.Call) and len(node.args) >= 2 and _call_name(node) in _ATTRIBUTE_CALLS:
            holder, attribute = node.args[0], node.args[1]
            if isinstance(holder, ast.Name) and holder.id in visible and _string_value(attribute) == target.name:
                lines.add(attribute.lineno)
        if fixture_scope and target.kind == "fixture":
            if isinstance(node, ast.arg) and node.arg == target.name:
                lines.add(node.lineno)
            elif isinstance(node, ast.Call) and _call_name(node) in _FIXTURE_STRING_CALLS:
                lines.update(arg.lineno for arg in node.args if _string_value(arg) == target.name)
    return lines


def _defines_fixture(tree: ast.Module, name: str) -> bool:
    names, _, _ = definitions(tree)
    return names.get(name) == "fixture"


def _in_fixture_scope(root: pathlib.Path, target: Removed, relative: str, tree: ast.Module) -> bool:
    if relative == target.path:
        return True
    origin = pathlib.PurePosixPath(target.path)
    if origin.name != "conftest.py":
        return False
    path = pathlib.PurePosixPath(relative)
    if not path.is_relative_to(origin.parent) or _defines_fixture(tree, target.name):
        return False
    for directory in path.parents:
        if directory == origin.parent or not directory.is_relative_to(origin.parent):
            break
        conftest = root / directory / "conftest.py"
        if conftest.is_file():
            closer = ast.parse(conftest.read_text(encoding="utf-8", errors="replace"))
            if _defines_fixture(closer, target.name):
                return False
    return True


def _occurrences(root: pathlib.Path, names: set[str]) -> dict[str, dict[str, list[tuple[int, str]]]]:
    """名前ごとに、`git grep -w -F -I`と同じ一致のファイルと行を返す。

    改名の多い変更では名前が1000件を超え、1件ずつ検索すると約10分、まとめて検索しても1分を超える。
    追跡ファイルを1回だけ読み、語に分けて名前と照合する。
    pyfltr: allow-comment
    """
    hits: dict[str, dict[str, list[tuple[int, str]]]] = {name: {} for name in names}
    if not names:
        return hits
    wanted = {name.encode(): name for name in names}
    for raw in _git(root, "ls-files", "-z").stdout.split(b"\0"):
        relative = os.fsdecode(raw)
        path = root / relative
        if not raw or path.is_symlink() or not path.is_file():
            continue
        content = path.read_bytes()
        if b"\0" in content[:_BINARY_PROBE_BYTES] or wanted.keys().isdisjoint(_WORD.findall(content)):
            continue
        for number, line in enumerate(content.split(b"\n"), 1):
            for word in wanted.keys() & set(_WORD.findall(line)):
                hits[wanted[word]].setdefault(relative, []).append((number, line.decode("utf-8", errors="replace").strip()))
    return hits


def _parse_file(path: pathlib.Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return None


def _may_bind(root: pathlib.Path, relative: str, target: Removed, sources: dict[str, str]) -> bool:
    if relative == target.path or target.kind == "fixture":
        return True
    if relative not in sources:
        sources[relative] = (root / relative).read_text(encoding="utf-8", errors="replace")
    return target.module.rpartition(".")[2] in sources[relative]


@contextlib.contextmanager
def _collector_paused() -> Generator[None]:
    """大量の構文木を保持する間、循環GCを止める。GCが何度も走査し、所要が2倍近くになるため。  pyfltr: allow-comment"""
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


@_collector_paused()
def check(root: pathlib.Path, base: str) -> Report:
    report = Report()
    files: dict[str, _File | None] = {}
    sources: dict[str, str] = {}
    targets = removed_names(root, base, report)
    found = _occurrences(root, {target.name for target in targets})
    for target in targets:
        dotted = re.compile(rf"(?<![\w./]){re.escape(target.label)}(?!\w)")
        blocking: list[str] = []
        candidates: list[str] = []
        for relative, hits in sorted(found[target.name].items()):
            lines: set[int] = set()
            if relative.endswith(".py") and _may_bind(root, relative, target, sources):
                if relative not in files:
                    tree = _parse_file(root / relative)
                    files[relative] = _File(tree) if tree is not None else None
                if (file := files[relative]) is not None:
                    file_module = module_name(root, relative)
                    scope = target.kind == "fixture" and _in_fixture_scope(root, target, relative, file.tree)
                    lines = _blocking_lines(file, file_module, target, fixture_scope=scope)
            if target.kind == "型別名へ置換":
                hit_map = dict(hits)
                if lines and relative not in sources:
                    sources[relative] = (root / relative).read_text(encoding="utf-8", errors="replace")
                source_lines = sources[relative].splitlines() if lines else []
                for number in sorted(lines):
                    text = hit_map.get(number)
                    if text is None and 1 <= number <= len(source_lines):
                        text = source_lines[number - 1].strip()
                    if text is not None:
                        blocking.append(f"{relative}:{number}: {text}")
            else:
                for number, text in hits:
                    blocks = number in lines or dotted.search(text)
                    if blocks or target.kind != "import":
                        (blocking if blocks else candidates).append(f"{relative}:{number}: {text}")
        if blocking:
            report.blocking[target] = blocking
        if candidates:
            report.candidates[target] = candidates
    return report


def render(report: Report, *, all_candidates: bool = False) -> str:
    out: list[str] = [f"注記: {notice}" for notice in report.notices]
    if report.blocking:
        out.append("撤去・改名した定義への参照が残っている。レビューへ渡す前に、参照を新しい名前へ直すか削除する:")
        for target, entries in report.blocking.items():
            out.append(f"  {target.label}（撤去元: {target.path}）")
            out.extend(f"    {entry}" for entry in entries)
    if report.candidates:
        out.append("調査候補（撤去した名前と同じ名前の一致。別の定義を指すなら対応不要）:")
        shown = list(report.candidates.items())
        if not all_candidates:
            shown = shown[:_MAX_CANDIDATE_NAMES]
        for target, entries in shown:
            out.append(f"  {target.label}（撤去元: {target.path}）")
            out.extend(f"    {entry}" for entry in entries[:_MAX_CANDIDATES_PER_NAME])
            if len(entries) > _MAX_CANDIDATES_PER_NAME:
                rest = len(entries) - _MAX_CANDIDATES_PER_NAME
                out.append(f"    ほか{rest}件（`git grep -n -w -F {target.name}`で全件を読む）")
        if len(shown) < len(report.candidates):
            out.append(
                f"  ほか{len(report.candidates) - len(shown)}名"
                "（`uv run --frozen python scripts/removed_names_check.py --all <基点>`で全件を読む）"
            )
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    outcome.force_utf8_stdio()
    parser = argparse.ArgumentParser(
        description=(
            "基点からHEADまでに撤去・改名した定義名への、残った参照を探す。"
            "元の定義を指すと静的に解決できた参照で終了1とし、同名の一致は候補として出す。"
            "実行時に組み立てる名前は解決できない。"
        )
    )
    parser.add_argument("base", help="基点のコミット")
    parser.add_argument("--all", action="store_true", help="調査候補を名前の数を限らずに全て出す")
    args = parser.parse_args(argv)
    report = check(pathlib.Path.cwd(), args.base)
    if text := render(report, all_candidates=args.all):
        print(text)
    if report.blocking:
        print(Check.MISTAKE, file=sys.stderr)
    return 1 if report.blocking else 0


if __name__ == "__main__":
    sys.exit(main())
