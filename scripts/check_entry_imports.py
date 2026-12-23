#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = []
# ///
r"""入口ごとに実際に動く環境で、遅延importが隠す読み込みの失敗を検出する。

agent-toolkitとpytoolsはPython 3.15の`lazy`構文で多くのimportを遅延している。遅延importは外部依存の不足と循環importを、
起動時ではなくその名前を初めて使う操作のときまで隠す。そこで入口の環境ごとに、`sys.set_lazy_imports_filter`で遅延を無効にして
読み込み、外部依存の不足と循環importを失敗にする。

入口と環境は`_ENTRIES`が持つ。

- 依存を入れていないPythonで動く入口: 起動部分（`agent-toolkit/scripts/launch.py`）と、MCPホストが会話ごとに起動する中継
  （`mcp_door`）。site-packagesを外したPythonで読み込み、静的にも遅延・関数内のimportまで
  たどって標準ライブラリ外のimportを失敗にする。入口が呼ばない関数だけが遅延か関数内のimportで読み込む辺は
  `_STDLIB_ALLOWED_EDGES`に根拠とともに置き、その辺の先は読まない。
- 依存を伴う入口: SSH先で動く`atk serve`のリモートヘルパー、hook・`atk`のCLI・管理サービスが動くagent-toolkitの共有依存環境、
  pytoolsのCLI、pre-commitの静的検査。開発環境の仮想環境のPythonで、入口の環境にない配布物のimportを拒否して読み込む。
  hookとCLIは処理するモジュールを実行時に選ぶため、パッケージは全モジュールを入口とみなして1つのプロセスで読み込む。
  循環importの失敗は最初に読み込んだモジュールで決まるため、循環の一部をなすモジュールはそれぞれ読み込み直して調べる。
- 全importを遅延させるhookと`atk`のすぐ終わる操作では、遅延が外部パッケージの内部にも及ぶ。
  agent-toolkitが使う外部パッケージを、全importの遅延の下で初期化して使い、壊れるものと`_DEFERRED_PROBES`にないものを失敗にする。
- `lazy`構文を使うファイルが上のどの入口にも属さなければ失敗にし、入口の追加を求める。

2026-12-04に当時の転送側が`send_message`のたびに`psutil`を読み込もうとして終了し、ホストのMCP接続が切断された。
循環importの修正も2026-11-20以降に5件あり、うち1件は遅延を無効にした実行で初めて見えた。本スクリプト自体は依存のない環境で動く。
pyfltr: allow-comment
"""

from __future__ import annotations

import ast
import concurrent.futures
import dataclasses
import gc
import json
import os
import pathlib
import re
import subprocess
import sys
import tomllib

import check_script_imports
from check_rejection import Check

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _display_path(path: pathlib.Path) -> pathlib.Path:
    return path.relative_to(_REPO_ROOT) if path.is_relative_to(_REPO_ROOT) else path


class _RuntimeImportVisitor(check_script_imports._ImportVisitor):
    """実行時に読み込みうるimportを集める。`if TYPE_CHECKING:`だけを除く。

    例外の捕捉で囲んだimportも集める。捕捉した後に再送出して処理を止める場合があるため、依存がなくても続けられると
    確かめた辺だけを`_STDLIB_ALLOWED_EDGES`へ置く。

    遅延（`lazy`）か関数内のimportは、referencesでの位置を`deferred`に持つ。  pyfltr: allow-comment
    """

    def __init__(self) -> None:
        super().__init__()
        self._depth = 0
        self.deferred: set[int] = set()

    def _mark_deferred(self, start: int, node: ast.Import | ast.ImportFrom) -> None:
        if self._depth or getattr(node, "is_lazy", False):
            self.deferred.update(range(start, len(self.references)))

    def visit_Import(self, node: ast.Import) -> None:  # noqa: N802
        start = len(self.references)
        super().visit_Import(node)
        self._mark_deferred(start, node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:  # noqa: N802
        start = len(self.references)
        super().visit_ImportFrom(node)
        self._mark_deferred(start, node)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:  # noqa: N802
        self._depth += 1
        self.generic_visit(node)
        self._depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815

    def visit_If(self, node: ast.If) -> None:  # noqa: N802
        if "TYPE_CHECKING" in ast.unparse(node.test):
            for statement in node.orelse:
                self.visit(statement)
            return
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try) -> None:  # noqa: N802
        for statement in (*node.body, *node.handlers, *node.orelse, *node.finalbody):
            self.visit(statement)


@dataclasses.dataclass(frozen=True)
class _Entry:
    """入口と、その入口が動く環境。パスはリポジトリ相対。入口を足すときは`_ENTRIES`へ加える。  pyfltr: allow-comment

    scriptsは起動されるファイル、modulesは起動時に読み込むモジュールのうちscriptsの関数内からだけ読み込まれるもの、
    packageは全モジュールを入口とみなすパッケージ（hookとCLIは処理するモジュールを実行時に選ぶため）。
    環境は、lockの配布物（projectを指定したときはuv.lockのそのプロジェクトから開発用の依存を除いてたどれるもの）と
    distributionsだけを読み込める。どちらもない入口は依存を入れていないPythonで動き、静的な読み込み範囲も調べる。
    """

    name: str
    paths: tuple[str, ...] = ("agent-toolkit",)
    scripts: tuple[str, ...] = ()
    modules: tuple[str, ...] = ()
    package: str | None = None
    lock: str | None = None
    project: str | None = None
    distributions: tuple[str, ...] = ()

    @property
    def stdlib_only(self) -> bool:
        return self.lock is None and not self.distributions


_ENTRIES: tuple[_Entry, ...] = (
    _Entry(
        "起動部分とMCPの中継",
        scripts=("agent-toolkit/scripts/launch.py",),
        modules=("agent_toolkit._agents_server.mcp_door",),
    ),
    _Entry(
        "atk serveのリモートヘルパー",
        scripts=(
            "agent-toolkit/scripts/atk_serve_plans_remote_helper.py",
            "agent-toolkit/scripts/atk_serve_sessions_remote_helper.py",
        ),
        distributions=("platformdirs", "psutil", "watchdog"),
    ),
    _Entry(
        "agent-toolkitの共有依存環境（hook・atkのCLI・管理サービス）",
        package="agent-toolkit/agent_toolkit",
        lock="agent-toolkit/scripts/launch.py.lock",
    ),
    _Entry(
        "atk run-script session-review-evidenceと集計処理",
        paths=("agent-toolkit/skills/atk-mode/scripts", "agent-toolkit"),
        scripts=(
            "agent-toolkit/skills/atk-mode/scripts/session_review_evidence.py",
            "agent-toolkit/skills/atk-mode/scripts/session_evidence_bundle.py",
        ),
        lock="agent-toolkit/scripts/launch.py.lock",
    ),
    _Entry("pytoolsのCLI", paths=(".", "agent-toolkit"), package="pytools", lock="uv.lock", project="pytools"),
    _Entry(
        "pre-commitとレーン統合の静的検査",
        paths=("scripts", ".", "agent-toolkit"),
        scripts=("scripts/pyfltr_precommit.py",),
        lock="uv.lock",
    ),
)


# pyfltr: allow-comment 許容一覧。値は辺の先を読み込む関数と、起動部分・中継がそれを呼ばない根拠。
_STDLIB_ALLOWED_EDGES: dict[tuple[str, str], str] = {
    ("agent_toolkit._agents_server.launch_runtime", "agent_toolkit._agents_server.plugin_root"): (
        "`--agents-service`の分岐だけが読み込む。この版は管理サービスを起動しない"
    ),
    ("agent_toolkit._agents_server.logging_config", "psutil"): (
        "_process_create_timeだけが関数内で読み込み、失敗を捕捉してNoneを返す。起動時刻が無くても終了診断の記録は続く"
    ),
    ("agent_toolkit._common.commit_hook_environment", "tomlkit"): (
        "merge_codex_configだけが使い、呼ぶのはscripts/install_git_hooks.py。起動部分のatk_environmentは使わない"
    ),
    ("agent_toolkit._common.storage_locations", "platformdirs"): (
        "保存先の解決が呼出元の文脈も環境変数も無い時と、隔離の混在の判定だけが使う。判定は読み込めない保存先を数えない"
    ),
    ("agent_toolkit._common.windows_job", "agent_toolkit._common.process_identity"): (
        "IndependentProcessだけが使う。launchはWindowsJobとstart_owned_processだけを使う"
    ),
    ("agent_toolkit._common.windows_job", "psutil"): (
        "IndependentProcessだけが使う。launchはWindowsJobとstart_owned_processだけを使う"
    ),
    ("agent_toolkit._common.windows_powershell", "agent_toolkit._common.process_tree"): (
        "can_run_scriptだけが使う。呼ぶのはcli_instructions経由のhookと管理サービスで、起動部分・中継は呼ばない"
    ),
}


def _stdlib_module_name(root: pathlib.Path, path: pathlib.Path) -> str:
    relative = path.relative_to(root).with_suffix("")
    parts = relative.parts[:-1] if relative.name == "__init__" else relative.parts
    return ".".join(parts[1:] if parts[0] == "scripts" else parts)


def _check_stdlib_entry_points() -> list[str]:
    """依存を入れていないPythonで動く入口の読み込み範囲に、標準ライブラリ外のimportがないことを静的に検査する。

    遅延import（`lazy`）と関数内のimportもたどる。実行される関数が使わない辺は`_STDLIB_ALLOWED_EDGES`に理由とともに置き、
    その辺の先はたどらない。許容できるのは遅延か関数内の辺だけで、起動時に読み込む辺は許容しても読み込みで失敗する。
    使われなくなった許容の辺も失敗とし、一覧を実態に合わせる。  pyfltr: allow-comment
    """
    allowed = _STDLIB_ALLOWED_EDGES
    root = _REPO_ROOT / "agent-toolkit"
    search_paths = [root]
    starts = [_REPO_ROOT / script for entry in _ENTRIES if entry.stdlib_only for script in entry.scripts]
    missing = [
        f"{_display_path(path)}: 依存を入れていないPythonで動く入口が無い。次の操作: scripts/check_entry_imports.pyの"
        "`_ENTRIES`を現在の入口のパスへ直す"
        for path in starts
        if not path.is_file()
    ]
    if missing:
        return missing
    parents: dict[pathlib.Path, pathlib.Path | None] = dict.fromkeys(starts)
    queued = list(starts)
    used: set[tuple[str, str]] = set()
    eager_allowed: set[tuple[str, str]] = set()
    found: dict[tuple[str, str], pathlib.Path] = {}
    while queued:
        source_path = queued.pop(0)
        importer = _stdlib_module_name(root, source_path)
        visitor = _RuntimeImportVisitor()
        visitor.visit(ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path)))
        for index, reference in enumerate(visitor.references):
            top_level = reference.name.partition(".")[0]
            if top_level == "__future__" or top_level in sys.stdlib_module_names:
                continue
            resolved = check_script_imports._resolved_files(reference, search_paths)
            targets = [top_level] if resolved is None else [_stdlib_module_name(root, path) for path in resolved]
            for target, module_path in zip(targets, resolved or [None], strict=True):
                if module_path == source_path:
                    continue
                if (importer, target) in allowed:
                    used.add((importer, target))
                    if index not in visitor.deferred:
                        eager_allowed.add((importer, target))
                elif module_path is None:
                    found.setdefault((importer, top_level), source_path)
                elif module_path not in parents:
                    parents[module_path] = source_path
                    queued.append(module_path)

    def chain(path: pathlib.Path) -> str:
        names = []
        current: pathlib.Path | None = path
        while current is not None:
            names.append(_stdlib_module_name(root, current))
            current = parents[current]
        return " <- ".join(names)

    problems = [
        f"{_display_path(path)}: 依存を入れていないPythonで動く入口から`{top_level}`を読み込みうる"
        f"（経路: {chain(path)}）。次の操作: 標準ライブラリだけで書き直すか、読み込む処理を入口が呼ばない場所へ移す。"
        "入口が呼ばない関数だけが遅延か関数内のimportで読み込むと確かめた場合は、scripts/check_entry_imports.pyの"
        "`_STDLIB_ALLOWED_EDGES`へ辺と根拠を加える"
        for (_importer, top_level), path in sorted(found.items(), key=lambda item: (str(item[1]), item[0][1]))
    ]
    problems.extend(
        f"scripts/check_entry_imports.py: `_STDLIB_ALLOWED_EDGES`の辺{edge}は起動時に読み込む辺のため許容できない。"
        "次の操作: 辺の先で遅延か関数内に置かれた外部依存の辺を許容一覧へ置く"
        for edge in sorted(eager_allowed)
    )
    problems.extend(
        f"scripts/check_entry_imports.py: `_STDLIB_ALLOWED_EDGES`の辺{edge}は読み込み範囲に無い。次の操作: 一覧から削除する"
        for edge in sorted(set(allowed) - used)
    )
    return problems


_EAGER_LOADER = """
import importlib, importlib.metadata, importlib.util, json, re, sys, traceback
payload = json.loads(sys.stdin.read())
roots = payload["paths"]
sys.path[:0] = roots
allowed = {tuple(edge) for edge in payload["allowed_edges"]}
def keep_lazy(importer, name, fromlist):
    names = (name, name.partition(".")[0], *(name + "." + item for item in fromlist or ()))
    return any((importer, candidate) in allowed for candidate in names)
sys.set_lazy_imports_filter(keep_lazy)
def normalized(name):
    return re.sub(r"[-_.]+", "-", name).lower()
if payload["distributions"] is not None:
    permitted = {normalized(name) for name in payload["distributions"]}
    owners = importlib.metadata.packages_distributions()
    class LockedDistributions:
        def find_spec(self, name, path=None, target=None):
            found = {normalized(owner) for owner in owners.get(name, ())}
            if "." not in name and found and not found & permitted:
                message = f"No module named '{name}'（入口の固定内容に無い配布物: {', '.join(sorted(found))}）"
                raise ModuleNotFoundError(message, name=name)
            return None
    sys.meta_path.insert(0, LockedDistributions())
failures = []
local = tuple(payload["local"])
for kind, name, path in payload["targets"]:
    if payload["fresh"]:
        for loaded in [loaded for loaded in sys.modules if loaded.partition(".")[0] in local]:
            del sys.modules[loaded]
    try:
        if kind == "module":
            importlib.import_module(name)
        else:
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
    except BaseException as error:
        frames = [f"{frame.filename}:{frame.lineno}" for frame in traceback.extract_tb(error.__traceback__)]
        inside = [frame for frame in frames if any(frame.startswith(root) for root in roots)]
        failures.append([path or name, f"{type(error).__name__}: {error}", inside])
print(json.dumps(failures, ensure_ascii=False))
"""


def _load_eagerly(
    entry: _Entry, python: list[str], payload: dict[str, object], targets: list[list[str]], *, separately: bool
) -> list[str]:
    """targetsを遅延なしに読み込み、失敗を返す。

    separatelyなら、対象ごとにリポジトリのモジュールを読み込み直す。外部の配布物は読み込んだまま使い回して時間を抑える。
    pyfltr: allow-comment
    """
    roots = [_REPO_ROOT / path for path in entry.paths]
    local = sorted({marker.parent.name for root in roots for marker in root.glob("*/__init__.py")})

    def run(batch: list[list[str]]) -> list[str]:
        result = subprocess.run(  # noqa: S603
            [*python, "-c", _EAGER_LOADER],
            input=json.dumps({**payload, "targets": batch, "local": local, "fresh": separately}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            cwd=_REPO_ROOT,
        )
        if result.returncode != 0:
            return [f"{entry.name}: 遅延なしの読み込みを実行できない: {result.stderr.strip()[-2000:]}"]
        return [
            f"{entry.name}: {_display_name(target)}を遅延なしに読み込むと失敗する（{error}。経路: "
            f"{' -> '.join(_display_name(frame) for frame in frames)}）。次の操作: 外部依存なら入口の固定内容へ加えるか、"
            "使う関数だけが読み込む形にする（依存の無い入口ではscripts/check_entry_imports.pyの`_STDLIB_ALLOWED_EDGES`へ"
            "辺と根拠を加える）。循環importなら、起動時に読み込む辺を減らして読み込みの向きを一方にする"
            for target, error, frames in json.loads(result.stdout)
        ]

    workers = min(4, os.cpu_count() or 1, len(targets)) if separately else min(1, len(targets))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        return [
            problem for problems in pool.map(run, [targets[index::workers] for index in range(workers)]) for problem in problems
        ]


def _display_name(value: str) -> str:
    path = pathlib.Path(value.rsplit(":", 1)[0] if re.search(r":\d+$", value) else value)
    if not path.is_absolute() or not path.is_relative_to(_REPO_ROOT):
        return value
    return path.relative_to(_REPO_ROOT).as_posix() + value[len(str(path)) :]


def _project_python() -> pathlib.Path:
    venv = _REPO_ROOT / ".venv"
    return venv / "Scripts" / "python.exe" if os.name == "nt" else venv / "bin" / "python"


def _lock_distributions(lock: pathlib.Path, project: str | None) -> list[str]:
    """ロックファイルから入口の環境に入る配布物を返す。projectなら開発用の依存を除いてたどる。  pyfltr: allow-comment"""
    packages = {package["name"]: package for package in tomllib.loads(lock.read_text(encoding="utf-8")).get("package", [])}
    if project is None:
        return sorted(packages)
    found: set[str] = set()
    found_extras: set[tuple[str, str]] = set()
    queued: list[dict] = list(packages[project].get("dependencies", []))
    while queued:
        dependency = queued.pop()
        name = dependency["name"]
        extras = [extra for extra in dependency.get("extra", []) if (name, extra) not in found_extras]
        if name in found and not extras:
            continue
        package = packages.get(name, {})
        if name not in found:
            found.add(name)
            queued += package.get("dependencies", [])
        found_extras.update((name, extra) for extra in extras)
        for extra in extras:
            queued += package.get("optional-dependencies", {}).get(extra, [])
    return sorted(found)


def _package_modules(package: str) -> dict[str, pathlib.Path]:
    base = _REPO_ROOT / package
    modules: dict[str, pathlib.Path] = {}
    for path in sorted(base.rglob("*.py")):
        if path.name == "conftest.py" or path.stem.endswith(("_test", "_test_helpers")) or "_testing" in path.parts:
            continue
        relative = path.relative_to(base.parent).with_suffix("")
        parts = relative.parts[:-1] if relative.name == "__init__" else relative.parts
        modules[".".join(parts)] = path
    return modules


class _ModuleLevelImports(check_script_imports._StatementVisitor):
    """起動時に実行されるimport（遅延を含み、関数内と`if TYPE_CHECKING:`を除く）の先を集める。  pyfltr: allow-comment"""

    def __init__(self, name: str, is_package: bool) -> None:
        self.package = name if is_package else name.rpartition(".")[0]
        self.names: list[str] = []

    def visit_FunctionDef(self, node: ast.AST) -> None:  # noqa: N802
        del node

    visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815

    def visit_If(self, node: ast.If) -> None:  # noqa: N802
        if "TYPE_CHECKING" in ast.unparse(node.test):
            for statement in node.orelse:
                self.visit(statement)
            return
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:  # noqa: N802
        self.names += [alias.name for alias in node.names]

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:  # noqa: N802
        module = node.module or ""
        if node.level:
            base = self.package.split(".")[: len(self.package.split(".")) - node.level + 1]
            module = ".".join([*base, *([module] if module else [])])
        self.names += [module, *(f"{module}.{alias.name}" for alias in node.names)]


def _cyclic_modules(modules: dict[str, pathlib.Path]) -> list[str]:
    """起動時のimportがなす循環（強連結成分）に属するモジュールを返す。  pyfltr: allow-comment"""
    edges: dict[str, set[str]] = {}
    for name, path in modules.items():
        visitor = _ModuleLevelImports(name, path.name == "__init__.py")
        visitor.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        targets = set()
        for imported in visitor.names:
            parts = imported.split(".")
            targets.update(".".join(parts[:index]) for index in range(1, len(parts) + 1))
        edges[name] = {target for target in targets if target in modules and target != name}
    order: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    cyclic: list[str] = []

    def visit(name: str) -> None:
        order[name] = low[name] = len(order)
        stack.append(name)
        for target in edges[name]:
            if target not in order:
                visit(target)
                low[name] = min(low[name], low[target])
            elif target in stack:
                low[name] = min(low[name], order[target])
        if low[name] == order[name]:
            component = stack[stack.index(name) :]
            del stack[stack.index(name) :]
            if len(component) > 1:
                cyclic.extend(component)

    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(max(limit, len(modules) * 4 + 100))
    try:
        for name in modules:
            if name not in order:
                visit(name)
    finally:
        sys.setrecursionlimit(limit)
    return sorted(cyclic)


def _check_eager_load() -> list[str]:
    """入口ごとの環境で、遅延を無効にして入口を読み込み、外部依存の不足と循環importを検出する。

    依存を入れていない入口は、site-packagesを外したPythonで、許容一覧の辺だけを遅延のまま残して読み込む。
    他の入口は開発環境の仮想環境のPythonで、入口の環境にない配布物のimportを拒否して読み込む。
    パッケージは全モジュールを1つのプロセスで読み込み、循環importの一部をなすモジュールはそれぞれ新しいプロセスで読み込む。
    循環importの失敗は最初に読み込んだモジュールで決まるため。  pyfltr: allow-comment
    """
    python = _project_python()
    problems: list[str] = []
    for entry in _ENTRIES:
        scripts = [_REPO_ROOT / script for script in entry.scripts]
        if not all(path.is_file() for path in scripts):
            continue
        payload: dict[str, object] = {
            "paths": [str(_REPO_ROOT / path) for path in entry.paths],
            "allowed_edges": list(_STDLIB_ALLOWED_EDGES) if entry.stdlib_only else [],
            "distributions": None,
        }
        if entry.stdlib_only:
            command = [sys.executable, "-I", "-S"]
        elif not python.is_file():
            problems.append(f"{_display_path(python)}: 開発環境の仮想環境が無い。次の操作: `make sync`で同期してから再実行する")
            continue
        else:
            command = [str(python), "-I"]
            locked = _lock_distributions(_REPO_ROOT / entry.lock, entry.project) if entry.lock else []
            payload["distributions"] = [*locked, *entry.distributions]
        targets = [["script", path.stem, str(path)] for path in scripts]
        targets += [["module", module, ""] for module in entry.modules]
        problems += _load_eagerly(entry, command, payload, targets, separately=True)
        if entry.package is not None:
            modules = _package_modules(entry.package)
            problems += _load_eagerly(entry, command, payload, [["module", name, ""] for name in modules], separately=False)
            cyclic = [["module", name, ""] for name in _cyclic_modules(modules)]
            problems += _load_eagerly(entry, command, payload, cyclic, separately=True)
    return list(dict.fromkeys(problems))


_DEFERRED_PACKAGE = "agent-toolkit/agent_toolkit"
_DEFERRED_PROBES = {
    "anyio": "import anyio\nasync def f(): await anyio.sleep(0)\nanyio.run(f)",
    "argcomplete": "import argcomplete\nargcomplete.CompletionFinder()",
    "claude_agent_sdk": "import claude_agent_sdk\nclaude_agent_sdk.ClaudeAgentOptions()",
    "cryptography": (
        "from cryptography.hazmat.primitives.asymmetric import ec\nec.generate_private_key(ec.SECP256R1()).public_key()"
    ),
    "fido2": (
        "import fido2.server, fido2.webauthn\n"
        "fido2.server.Fido2Server(fido2.webauthn.PublicKeyCredentialRpEntity(name='x', id='example.com'))"
    ),
    "filelock": (
        "import filelock, os, tempfile\nwith tempfile.TemporaryDirectory() as directory:\n"
        "    with filelock.FileLock(os.path.join(directory, 'lock')): pass"
    ),
    "hypercorn": "import hypercorn.asyncio, hypercorn.config\nhypercorn.config.Config()\nhypercorn.asyncio.serve",
    "markdown_it": "import markdown_it\nmarkdown_it.MarkdownIt('gfm-like').render('https://example.com/')",
    "mcp": "import mcp.server, mcp.types\nmcp.types.TextContent(type='text', text='x')\nmcp.server.Server('x')",
    "mdit_py_plugins": (
        "import markdown_it\nfrom mdit_py_plugins.front_matter import front_matter_plugin\n"
        "markdown_it.MarkdownIt().use(front_matter_plugin).render('---\\na: 1\\n---\\n')"
    ),
    "platformdirs": "import platformdirs\nplatformdirs.user_cache_path('x')",
    "psutil": "import psutil\npsutil.Process().create_time()",
    "pydantic": "import pydantic\nclass Model(pydantic.BaseModel):\n    a: int\nModel.model_validate({'a': 1})",
    "pyfltr": "from pyfltr.command import execution_slot\nfrom pyfltr.colloquial import check\nexecution_slot, check",
    "pygments": (
        "import pygments, pygments.formatters, pygments.lexers\n"
        "pygments.highlight('a = 1', pygments.lexers.PythonLexer(), pygments.formatters.HtmlFormatter())"
    ),
    "pytilpack": (
        "import pytilpack.jsonc, pytilpack.quart, pytilpack.secrets, pytilpack.sse\nfrom pytilpack import functools, http\n"
        "pytilpack.jsonc.loads('{}')\npytilpack.quart, pytilpack.secrets, pytilpack.sse, functools, http"
    ),
    "pywebpush": "import pywebpush\npywebpush.webpush",
    "quart": "import quart\nquart.Quart('x')",
    "requests": "import requests\nrequests.Session().close()",
    "tomlkit": "import tomlkit\ntomlkit.parse('a = 1')",
    "watchdog": (
        "from watchdog.observers import Observer\nobserver = Observer()\nobserver.start()\nobserver.stop()\nobserver.join()"
    ),
    "werkzeug": "import werkzeug.exceptions\nwerkzeug.exceptions.NotFound('x').get_response()",
    "yaml": "import yaml\nyaml.safe_load(yaml.safe_dump({'a': 1}))",
}
_NEVER_DEFERRED = {
    "httpx": ("agent_toolkit._atk.glatasks",),
}


def _external_packages() -> dict[str, set[str]]:
    users: dict[str, set[str]] = {}
    for module, path in _package_modules(_DEFERRED_PACKAGE).items():
        if module.endswith("_test_support"):
            continue
        visitor = _RuntimeImportVisitor()
        visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
        for reference in visitor.references:
            package = reference.name.partition(".")[0]
            if package != "agent_toolkit" and package not in sys.stdlib_module_names:
                users.setdefault(package, set()).add(module)
    return users


def _check_deferred_use() -> list[str]:
    problems = []
    for package, modules in sorted(_external_packages().items()):
        if package in _NEVER_DEFERRED:
            if extra := sorted(modules - set(_NEVER_DEFERRED[package])):
                problems.append(
                    f"{'、'.join(extra)}: {package}は全importの遅延の下で壊れる。次の操作: 使う操作を"
                    "`_atk/short_operations.py`に登録していないことを確かめ、`_NEVER_DEFERRED`へ加える"
                )
        elif package not in _DEFERRED_PROBES:
            problems.append(
                f"{'、'.join(sorted(modules))}: {package}が全importの遅延の下で動くかを確かめていない。"
                "次の操作: 代表的な使い方を`_DEFERRED_PROBES`へ加える"
            )
        else:
            result = subprocess.run(  # noqa: S603
                [
                    str(_project_python()),
                    "-I",
                    "-c",
                    f"import sys\nsys.set_lazy_imports('all')\n{_DEFERRED_PROBES[package]}",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            if result.returncode:
                problems.append(
                    f"{package}: 全importの遅延の下で失敗する（{result.stderr.strip()[-500:]}）。次の操作: 使う操作を"
                    "`_atk/short_operations.py`の登録から外し、`_NEVER_DEFERRED`へ移す"
                )
    return problems


_LAZY_SYNTAX = re.compile(r"^\s*lazy\s+(?:import|from)\s", re.MULTILINE)


def _tracked_python_files() -> list[pathlib.Path]:
    """Git管理下のPythonファイルを返し、生成物と仮想環境を除く。Gitの作業ツリーでなければ全ファイルを返す。

    pyfltr: allow-comment
    """
    result = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py"],  # noqa: S607
        capture_output=True,
        check=False,
        cwd=_REPO_ROOT,
    )
    if result.returncode != 0:
        return sorted(path for path in _REPO_ROOT.rglob("*.py") if ".venv" not in path.parts)
    return sorted(_REPO_ROOT / name for name in result.stdout.decode("utf-8").split("\0") if name)


def _check_lazy_files_have_entry() -> list[str]:
    """`lazy`構文を使うファイルが、いずれかの入口の検査対象であることを確かめる。  pyfltr: allow-comment"""
    covered = {(_REPO_ROOT / script).resolve() for entry in _ENTRIES for script in entry.scripts}
    packages = [(_REPO_ROOT / entry.package).resolve() for entry in _ENTRIES if entry.package is not None]
    problems = []
    for path in _tracked_python_files():
        if path.stem.endswith(("_test", "_test_helpers")):
            continue
        resolved = path.resolve()
        if resolved in covered or any(resolved.is_relative_to(package) for package in packages):
            continue
        if _LAZY_SYNTAX.search(path.read_text(encoding="utf-8", errors="replace")):
            problems.append(
                f"{_display_path(path)}: `lazy`構文を使うが、遅延なしの読み込みを調べる入口に属さない。次の操作: "
                "scripts/check_entry_imports.pyの`_ENTRIES`へ、このファイルが動く環境の入口を加える"
            )
    return problems


def main() -> int:
    problems = _check_stdlib_entry_points() + _check_eager_load() + _check_deferred_use() + _check_lazy_files_have_entry()
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    if problems:
        print(Check.MISTAKE, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    # 大量の構文木とモジュールを保つ短命な処理のため、生きている値を何度もたどる自動の回収を止める。  pyfltr: allow-comment
    gc.disable()
    sys.exit(main())
