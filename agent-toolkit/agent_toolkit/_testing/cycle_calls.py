"""統括の周期のスレッドから届く外部の呼び出し点を、`_atk/loop/`の源から静的に列挙する。  pyfltr: allow-comment

起点は`runner.run`と`runner._Runner`の全メソッドで、関数の呼び出しを辿る。周期の外で動く仕事は辿らない。
仕事とみなすのは`Jobs.submit`の`work`（2番目の引数）と`effects._guarded`の引数で、どちらも`jobs.Jobs`のスレッドでだけ動く。
関数やlambdaを他の関数へ渡した時は、渡し先が呼ぶものとして辿る（安全側）。
外部の呼び出しは、子プロセス・プロセスの停止・Git・WIキューの同期・agents_serverの部品・通知の呼び出しである。
試験（`cycle_calls_test.py`）は、届いた呼び出し点が許可の一覧（受付だけの起動、短い上限つき、終了時だけ）に収まることを確かめる。
"""

from __future__ import annotations

import ast
import dataclasses
import pathlib
from collections.abc import Iterator

LOOP = pathlib.Path(__file__).resolve().parents[1] / "_atk" / "loop"
# 外部の部品。モジュールの別名（import名）ごとに、外部とみなす関数（Noneは全て）。  # pyfltr: allow-comment
EXTERNAL: dict[str, frozenset[str] | None] = {
    "subprocess": frozenset({"run", "Popen", "check_output", "check_call", "call"}),
    "process_tree": None,
    "git_command": None,
    "windows_job": None,
    "process_loop_observe": None,
    "lease": None,
    "listing": None,
    "background_sync": None,
    "psutil": frozenset({"cpu_percent", "wait_procs"}),
    "time": frozenset({"sleep"}),
    "WebPush": None,
}
# 型を決められない値の待ち（`Popen.wait`など）。`join`は文字列の結合と区別できず数えない。  # pyfltr: allow-comment
WAITS = frozenset({"wait", "communicate"})
# loop/の中で外部とみなす関数（agents_serverの部品、通知）。  # pyfltr: allow-comment
EXTERNAL_LOCAL = frozenset({"children.ensure_service"})
# 引数を周期の外で動かす部品と、その引数の位置・名前。  # pyfltr: allow-comment
OFF_CYCLE: dict[str, tuple[int, str]] = {
    "jobs.Jobs.submit": (1, "work"),
    "effects._guarded": (0, "call"),
    "threading.Thread": (1, "target"),
}
ROOTS = ("runner.run", "runner._Runner")


@dataclasses.dataclass(frozen=True)
class Site:
    """外部の呼び出し点。functionは呼び出しを含む関数、targetは外部の部品の名前。  pyfltr: allow-comment"""

    function: str
    target: str
    line: int
    call: ast.Call = dataclasses.field(compare=False, hash=False, repr=False)


@dataclasses.dataclass
class _Module:
    name: str
    tree: ast.Module
    aliases: dict[str, str]
    constants: dict[str, object]


def _modules(sources: dict[str, str]) -> dict[str, _Module]:
    found = {}
    for name, text in sources.items():
        tree = ast.parse(text)
        aliases: dict[str, str] = {}
        constants: dict[str, object] = {}
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module:
                for item in node.names:
                    local = item.asname or item.name
                    if node.module == "agent_toolkit._atk.loop":
                        aliases[local] = f"loop:{item.name}"
                    elif node.module.startswith("agent_toolkit._atk.loop."):
                        aliases[local] = f"loop:{node.module.rsplit('.', 1)[1]}.{item.name}"
                    else:
                        aliases[local] = f"ext:{local}"
            elif isinstance(node, ast.Import):
                for item in node.names:
                    aliases[item.asname or item.name] = f"ext:{item.asname or item.name}"
            elif (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Constant)
            ):
                constants[node.targets[0].id] = node.value.value
        found[name] = _Module(name, tree, aliases, constants)
    return found


def sources() -> dict[str, str]:
    return {
        path.stem: path.read_text(encoding="utf-8")
        for path in sorted(LOOP.glob("*.py"))
        if not path.name.endswith("_test.py") and path.name != "__init__.py"
    }


class Graph:
    """関数（`<モジュール>.<関数>`など）の呼び出しの辺と外部の呼び出し点。  pyfltr: allow-comment"""

    def __init__(self, texts: dict[str, str]) -> None:
        self.modules = _modules(texts)
        self.bodies: dict[str, tuple[_Module, str | None, ast.AST]] = {}
        self.attributes: dict[str, dict[str, str]] = {}
        for module in self.modules.values():
            for node in module.tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self._define(f"{module.name}.{node.name}", module, None, node)
                elif isinstance(node, ast.ClassDef):
                    self.bodies[f"{module.name}.{node.name}"] = (module, node.name, node)
                    for item in node.body:
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            self._define(f"{module.name}.{node.name}.{item.name}", module, node.name, item)
                    self.attributes[f"{module.name}.{node.name}"] = self._self_types(module, node)
            for node in module.tree.body:
                # `ci_state = github_ci_state`のような関数の別名は、その関数として辿る。  # pyfltr: allow-comment
                value = node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
                )
                if isinstance(value, ast.Name) and f"{module.name}.{value.id}" in self.bodies:
                    for target in targets:
                        if isinstance(target, ast.Name):
                            self.bodies[f"{module.name}.{target.id}"] = self.bodies[f"{module.name}.{value.id}"]
        self.edges: dict[str, set[str]] = {}
        self.sites: dict[str, list[Site]] = {}
        for name in list(self.bodies):
            self._scan(name)

    def _define(self, name: str, module: _Module, owner: str | None, node: ast.AST) -> None:
        self.bodies[name] = (module, owner, node)
        for child in ast.walk(node):
            if child is not node and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.bodies[f"{name}.{child.name}"] = (module, owner, child)

    def _self_types(self, module: _Module, node: ast.ClassDef) -> dict[str, str]:
        """`self.<属性> = <loopのクラス>(...)`から属性の型を決める。  pyfltr: allow-comment"""
        types: dict[str, str] = {}
        for child in ast.walk(node):
            if isinstance(child, ast.Assign) and isinstance(child.value, ast.Call):
                for target in child.targets:
                    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                        resolved = self._resolve(module, None, child.value.func, {})
                        if resolved and resolved.startswith("loop:"):
                            types[target.attr] = resolved.removeprefix("loop:")
        return types

    def _resolve(self, module: _Module, owner: str | None, func: ast.expr, local: dict[str, str]) -> str | None:
        """呼び出し先を`loop:<関数>`か`ext:<モジュール>.<関数>`にする。決まらなければNone。  pyfltr: allow-comment"""
        if isinstance(func, ast.Name):
            if func.id in local:
                return f"loop:{local[func.id]}" if local[func.id] else None
            if f"{module.name}.{func.id}" in self.bodies:
                return f"loop:{module.name}.{func.id}"
            alias = module.aliases.get(func.id)
            return alias
        if not isinstance(func, ast.Attribute):
            return None
        base = func.value
        if isinstance(base, ast.Name):
            if base.id == "self" and owner:
                return f"loop:{module.name}.{owner}.{func.attr}"
            alias = module.aliases.get(base.id)
            if alias and alias.startswith("loop:"):
                return f"loop:{alias.removeprefix('loop:')}.{func.attr}"
            if alias:
                return f"ext:{alias.removeprefix('ext:')}.{func.attr}"
            return None
        if isinstance(base, ast.Attribute) and isinstance(base.value, ast.Name) and base.value.id == "self" and owner:
            kind = self.attributes.get(f"{module.name}.{owner}", {}).get(base.attr)
            return f"loop:{kind}.{func.attr}" if kind else None
        return None

    def _scan(self, name: str) -> None:
        module, owner, node = self.bodies[name]
        local = {
            key.rsplit(".", 1)[1]: key
            for key in self.bodies
            if key.startswith(f"{name}.") and key.count(".") == name.count(".") + 1
        }
        edges = self.edges.setdefault(name, set())
        sites = self.sites.setdefault(name, [])
        # 引数と代入した名前は関数ではない（同名の関数へ辿らない）。  # pyfltr: allow-comment
        shadowed = _bound(node)
        local = {key: value for key, value in local.items() if key not in shadowed} | dict.fromkeys(shadowed - local.keys(), "")
        skipped: set[int] = set()
        for child in _walk(node):
            if id(child) in skipped:
                continue
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child is not node:
                for inner in ast.walk(child):
                    skipped.add(id(inner))
                continue
            if not isinstance(child, ast.Call):
                if isinstance(child, ast.Name) and (callee := self._named(module, child.id, local)):
                    # 関数を値として渡した。渡し先が呼ぶものとして辿る（安全側）。  # pyfltr: allow-comment
                    edges.add(callee)
                continue
            target = self._resolve(module, owner, child.func, local)
            if target is None:
                if isinstance(child.func, ast.Attribute) and child.func.attr in WAITS:
                    sites.append(Site(name, f"*.{child.func.attr}", child.lineno, child))
                continue
            plain = target.split(":", 1)[1]
            callee = self._callee(plain)
            if (deferring := callee or plain) in OFF_CYCLE:
                index, keyword = OFF_CYCLE[deferring]
                deferred = [*child.args[index : index + 1], *(k.value for k in child.keywords if k.arg == keyword)]
                for item in deferred:
                    skipped.update(id(inner) for inner in _deferred(module, item))
            if target.startswith("ext:"):
                module_name, _, function = plain.partition(".")
                allowed = EXTERNAL.get(module_name, frozenset())
                if module_name in EXTERNAL and (allowed is None or function in allowed):
                    sites.append(Site(name, plain, child.lineno, child))
                continue
            if plain in EXTERNAL_LOCAL:
                sites.append(Site(name, plain, child.lineno, child))
                continue
            if callee is not None:
                edges.add(callee)
            # functools.partialなどへ渡した関数の参照も、渡し先が呼ぶものとして辿る。  # pyfltr: allow-comment
        for child in _walk(node):
            if id(child) in skipped or not isinstance(child, ast.Attribute):
                continue
            target = self._resolve(module, owner, child, local)
            if target and target.startswith("loop:") and (callee := self._callee(target.removeprefix("loop:"))):
                edges.add(callee)

    def _named(self, module: _Module, name: str, local: dict[str, str]) -> str | None:
        if name in local:
            return local[name] or None
        return self._callee(f"{module.name}.{name}")

    def _callee(self, plain: str) -> str | None:
        if plain in self.bodies:
            body = self.bodies[plain][2]
            if isinstance(body, ast.ClassDef):
                init = f"{plain}.__init__"
                return init if init in self.bodies else None
            return plain
        return None

    def reachable(self, roots: tuple[str, ...] = ROOTS) -> set[str]:
        return set(self.paths(roots))

    def paths(self, roots: tuple[str, ...] = ROOTS) -> dict[str, tuple[str, ...]]:
        """起点から届く関数と、そこへの呼び出しの経路。入れ子の関数は呼ばれた時だけ届く。  pyfltr: allow-comment"""
        start = [
            name
            for name in self.bodies
            if any(name == root or (name.startswith(f"{root}.") and "." not in name[len(root) + 1 :]) for root in roots)
        ]
        seen: dict[str, tuple[str, ...]] = {name: (name,) for name in start}
        stack = list(start)
        while stack:
            current = stack.pop()
            for callee in self.edges.get(current, ()):
                if callee not in seen:
                    seen[callee] = (*seen[current], callee)
                    stack.append(callee)
        return seen

    def cycle_sites(self) -> list[Site]:
        """周期のスレッドから届く外部の呼び出し点。  pyfltr: allow-comment"""
        reached = self.reachable()
        return sorted((site for name in reached for site in self.sites.get(name, ())), key=lambda s: (s.function, s.line))

    def all_sites(self) -> list[Site]:
        return sorted((site for found in self.sites.values() for site in found), key=lambda s: (s.function, s.line))

    def bound(self, site: Site) -> object:
        """呼び出しの上限（`timeout`か、待ちの最初の引数）の値。  pyfltr: allow-comment"""
        found = [k.value for k in site.call.keywords if k.arg in ("timeout", "interval")] or site.call.args[:1]
        return self.constant(site.function, found[0]) if found else None

    def constant(self, function: str, expr: ast.expr) -> object:
        """上限の式の値。数値か、同じモジュールか`jobs`の定数だけを読む。  pyfltr: allow-comment"""
        module = self.bodies[function][0]
        if isinstance(expr, ast.Constant):
            return expr.value
        if isinstance(expr, ast.Name):
            return module.constants.get(expr.id)
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            alias = module.aliases.get(expr.value.id, "")
            if alias.startswith("loop:"):
                return self.modules[alias.removeprefix("loop:")].constants.get(expr.attr)
        return None


def _deferred(module: _Module, item: ast.expr) -> Iterator[ast.AST]:
    """仕事として渡した式のうち周期の外で動く部分（関数の参照、lambda、`functools.partial`の関数）。  pyfltr: allow-comment

    それ以外の式（`f(x)`を渡すなど）は受け付けの時点で周期のスレッドで評価されるので、辿る対象に残す。
    """
    if isinstance(item, (ast.Lambda, ast.Name, ast.Attribute)):
        yield from ast.walk(item)
    elif (
        isinstance(item, ast.Call)
        and isinstance(item.func, ast.Attribute)
        and isinstance(item.func.value, ast.Name)
        and module.aliases.get(item.func.value.id) == "ext:functools"
        and item.func.attr == "partial"
        and item.args
    ):
        yield from ast.walk(item.args[0])


def _bound(node: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        arguments = node.args
        names.update(a.arg for a in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs])
        names.update(a.arg for a in (arguments.vararg, arguments.kwarg) if a is not None)
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
            names.add(child.id)
    return names


def _walk(node: ast.AST) -> Iterator[ast.AST]:
    """前順で子を辿る（`ast.walk`は幅優先で、引数を除く判定より先に中を返しうる）。  pyfltr: allow-comment"""
    yield node
    for child in ast.iter_child_nodes(node):
        yield from _walk(child)
