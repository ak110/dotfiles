#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = []
# ///
r"""入口ごとに実際に動く環境で、遅延importが隠す読み込みの失敗を検出する。

agent-toolkitはPython 3.15の`lazy`構文で多くのimportを遅延している。遅延importは外部依存の不足と循環importを、
起動時ではなくその名前を初めて使う操作の時まで隠す。そこで入口ごとに次の2つを調べる。

- 静的な読み込み範囲: 入口から遅延importと関数内のimportまでたどり、入口の環境に無いパッケージのimportを失敗にする。
  型検査専用の`if TYPE_CHECKING:`と、例外で失敗を捕捉するimportは除く。
- 遅延なしの読み込み: 入口の環境のPythonで`sys.set_lazy_imports_filter`により遅延を無効にして入口を読み込み、
  外部依存の不足と循環importを失敗にする。

入口が呼ばない関数だけが遅延か関数内のimportで読み込む辺は`_STDLIB_ALLOWED_EDGES`に根拠とともに置き、どちらの検査も
その辺の先を読まない。入口を足す時は`_STDLIB_ENTRIES`へ加える。

最初の入口は、依存を入れていないPythonで動く起動部分（`agent-toolkit/scripts/launch.py`）と、MCPホストが会話ごとに
起動する転送側（`agents_server_mcp.py`から`service_forward`まで）である。2026-12-04に転送側が`send_message`のたびに
`psutil`を読み込もうとして終了し、ホストのMCP接続が切断されたため。本スクリプト自体も依存の無い環境で動く。
pyfltr: allow-comment
"""

from __future__ import annotations

import ast
import dataclasses
import json
import pathlib
import subprocess
import sys

import check_script_imports

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _display_path(path: pathlib.Path) -> pathlib.Path:
    return path.relative_to(_REPO_ROOT) if path.is_relative_to(_REPO_ROOT) else path


class _RuntimeImportVisitor(check_script_imports._ImportVisitor):  # pylint: disable=protected-access
    """実行時に読み込みうるimportを集める。`if TYPE_CHECKING:`と、例外で失敗を捕捉するimportを除く。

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

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:  # noqa: N802
        self._depth += 1
        self.generic_visit(node)
        self._depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815
    visit_Lambda = visit_FunctionDef  # noqa: N815

    def visit_If(self, node: ast.If) -> None:  # noqa: N802
        if "TYPE_CHECKING" in ast.unparse(node.test):
            for statement in node.orelse:
                self.visit(statement)
            return
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try) -> None:  # noqa: N802
        broad = any(
            handler.type is None or (isinstance(handler.type, ast.Name) and handler.type.id in {"Exception", "BaseException"})
            for handler in node.handlers
        )
        if not broad:
            super().visit_Try(node)
            return
        for statement in (*node.handlers, *node.orelse, *node.finalbody):
            self.visit(statement)


@dataclasses.dataclass(frozen=True)
class _StdlibEntry:
    """依存を入れていないPythonで動く入口。入口を足す時は`_STDLIB_ENTRIES`へ加える。  pyfltr: allow-comment

    scriptsは起動されるファイル（リポジトリ相対）で、遅延・関数内のimportまで静的にたどる起点と、遅延なしに読み込む対象を兼ねる。
    modulesは入口が起動時に読み込むモジュールのうち、scriptsの関数内からだけ読み込まれるもの。
    """

    name: str
    scripts: tuple[str, ...]
    modules: tuple[str, ...] = ()


_STDLIB_ENTRIES: tuple[_StdlibEntry, ...] = (
    _StdlibEntry(
        "起動部分と転送側",
        scripts=("agent-toolkit/scripts/launch.py", "agent-toolkit/agent_toolkit/agents_server_mcp.py"),
        modules=("agent_toolkit._agents_server.service_forward",),
    ),
)
# pyfltr: allow-comment 許容一覧。値は辺の先を読み込む関数と、起動部分・転送側がそれを呼ばない根拠。
_STDLIB_ALLOWED_EDGES: dict[tuple[str, str], str] = {
    ("agent_toolkit.agents_server_mcp", "agent_toolkit._agents_server.mcp_tools"): (
        "`--check-dependencies`の時だけ読み込む。launch.pyは引数付きの起動を転送せず、共有依存環境のPythonで実行する"
    ),
    ("launch", "agent_toolkit._agents_server.plugin_root"): (
        "`--agents-service`の分岐だけが読み込む。この起動はservice_forward.ensure_serviceが共有依存環境のPythonで行う"
    ),
    ("agent_toolkit._common.agents_generation_index", "psutil"): (
        "generation_process_livenessだけが使う。呼ぶのは管理サービス側（service_generationsの書込み・公開・退役、"
        "service_coordinator）とatkのCLIで、転送側のGenerationRegistry.reserve・currentは呼ばない"
    ),
    ("agent_toolkit._common.agents_generation_index", "agent_toolkit._common.process_identity"): (
        "generation_process_livenessだけが使う（psutilの辺と同じ根拠）"
    ),
    ("agent_toolkit._common.plugin_root_leases", "psutil"): (
        "使用記録の生存判定と回収だけが使う。転送側のreserve_startと、起動部分のleased_areas・completed_plugin_copyは使わない"
    ),
    ("agent_toolkit._common.plugin_root_leases", "agent_toolkit._common.process_identity"): (
        "使用記録の生存判定だけが使う（psutilの辺と同じ根拠）"
    ),
    ("agent_toolkit._common.commit_hook_environment", "tomlkit"): (
        "merge_codex_configだけが使い、呼ぶのはscripts/install_git_hooks.py。起動部分のatk_environmentは使わない"
    ),
    ("agent_toolkit._common.private_notes", "platformdirs"): (
        "implicit_private_notesだけが使う。転送側のmcp_environmentは環境変数名の定数だけを参照する"
    ),
    ("agent_toolkit._common.state_paths", "platformdirs"): (
        "state_dirが呼出元の文脈も環境変数も無い時だけ使う。転送側はservice_distribution.normal_namespaceで"
        "呼出元の文脈を束縛してから呼ぶ"
    ),
    ("agent_toolkit._common.windows_powershell", "agent_toolkit._common.process_tree"): (
        "can_run_scriptだけが使う。呼ぶのはcli_instructions経由のhookと管理サービスで、起動部分・転送側は呼ばない"
    ),
    ("agent_toolkit._common.connection_limit", "agent_toolkit._common.session_registry"): (
        "会話ごとの記録を読み書きする関数だけが使う。転送側のmcp_environmentは環境変数名の定数ENVだけを参照する"
    ),
    ("agent_toolkit._agents_server.service_generations", "agent_toolkit._common.service_load"): (
        "退役と終了済み世代の記録の回収（retire・forget_exited）だけが使い、どちらも管理サービス側から呼ぶ"
    ),
    ("agent_toolkit._common.session_state", "agent_toolkit._common.session_activity"): (
        "sweep_stale_statesだけが使う。起動部分のprocess_loop_published_rootが使うread_stateは使わない"
    ),
}


def _stdlib_module_name(root: pathlib.Path, path: pathlib.Path) -> str:
    relative = path.relative_to(root).with_suffix("")
    parts = relative.parts[:-1] if relative.name == "__init__" else relative.parts
    return ".".join(parts[1:] if parts[0] == "scripts" else parts)


def _check_stdlib_entry_points() -> list[str]:
    """依存を入れていないPythonで動く入口の読み込み範囲に、標準ライブラリ外のimportが無いことを静的に検査する。

    遅延import（`lazy`）と関数内のimportもたどる。実行される関数が使わない辺は`_STDLIB_ALLOWED_EDGES`に理由とともに置き、
    その辺の先はたどらない。許容できるのは遅延か関数内の辺だけで、起動時に読み込む辺は許容しても読み込みで失敗する。
    使われなくなった許容の辺も失敗とし、一覧を実態に合わせる。  pyfltr: allow-comment
    """
    allowed = _STDLIB_ALLOWED_EDGES
    root = _REPO_ROOT / "agent-toolkit"
    search_paths = [root]
    starts = [_REPO_ROOT / script for entry in _STDLIB_ENTRIES for script in entry.scripts]
    missing = [
        f"{_display_path(path)}: 依存を入れていないPythonで動く入口が無い。次の操作: scripts/check_entry_imports.pyの"
        "`_STDLIB_ENTRIES`を現在の入口のパスへ直す"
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
            resolved = check_script_imports._resolved_files(reference, search_paths)  # pylint: disable=protected-access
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
import importlib, importlib.util, json, sys, traceback
root, allowed, modules, scripts = json.loads(sys.argv[1])
sys.path.insert(0, root)
allowed = {tuple(edge) for edge in allowed}
def keep_lazy(importer, name, fromlist):
    names = (name, name.partition(".")[0], *(name + "." + item for item in fromlist or ()))
    return any((importer, candidate) in allowed for candidate in names)
sys.set_lazy_imports_filter(keep_lazy)
failures = []
def load(target, action):
    try:
        action()
    except BaseException as error:
        frames = [f"{frame.filename}:{frame.lineno}" for frame in traceback.extract_tb(error.__traceback__)]
        failures.append([target, f"{type(error).__name__}: {error}", [frame for frame in frames if frame.startswith(root)]])
def run_script(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
for name, path in scripts:
    if name.startswith("agent_toolkit."):
        load(path, lambda name=name: importlib.import_module(name))
    else:
        load(path, lambda name=name, path=path: run_script(name, path))
for name in modules:
    load(name, lambda name=name: importlib.import_module(name))
print(json.dumps(failures, ensure_ascii=False))
"""


def _check_stdlib_eager_load() -> list[str]:
    """依存を入れていないPythonで、入口を遅延なしに読み込み、外部依存の不足と循環importを検出する。

    遅延importは名前を初めて使う操作の時まで失敗を隠すため、許容一覧の辺だけを遅延のまま残して起動時と同じ読み込みを行う。
    site-packagesを外して起動するため、開発環境の依存の有無によらず同じ結果になる。  pyfltr: allow-comment
    """
    root = _REPO_ROOT / "agent-toolkit"
    problems: list[str] = []
    for entry in _STDLIB_ENTRIES:
        scripts = [[_stdlib_module_name(root, _REPO_ROOT / script), str(_REPO_ROOT / script)] for script in entry.scripts]
        if not all(pathlib.Path(path).is_file() for _name, path in scripts):
            continue
        payload = json.dumps([str(root), list(_STDLIB_ALLOWED_EDGES), list(entry.modules), scripts])
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-I", "-S", "-c", _EAGER_LOADER, payload],
            capture_output=True,
            text=True,
            check=False,
            cwd=root,
            timeout=120,
        )
        if result.returncode != 0:
            problems.append(f"{entry.name}: 遅延なしの読み込みを実行できない: {result.stderr.strip()[-2000:]}")
            continue
        for target, error, frames in json.loads(result.stdout):
            route = " -> ".join(_display_path(pathlib.Path(frame)).as_posix() for frame in frames)
            problems.append(
                f"{entry.name}: 依存を入れていないPythonで{target}を遅延なしに読み込むと失敗する（{error}。経路: {route}）。"
                "次の操作: 外部依存なら標準ライブラリだけで書き直すか、使う関数だけが遅延か関数内で読み込む形にして"
                "scripts/check_entry_imports.pyの`_STDLIB_ALLOWED_EDGES`へ辺と根拠を加える。循環importなら読み込みの向きを直す"
            )
    return problems


def main() -> int:
    problems = _check_stdlib_entry_points() + _check_stdlib_eager_load()
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
