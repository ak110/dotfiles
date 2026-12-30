#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = []
# ///
r"""スクリプトをインポートまたは実行する方式は採らない。
生成処理・ファイル書き込みなどの副作用を 実行し得るうえ、`--help`への対応も保証されていないため。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import ast
import dataclasses
import gc
import pathlib
import re
import sys
import tomllib

import _script_import_syntax as syntax
from check_rejection import Check

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PYPROJECT_PATH = _REPO_ROOT / "pyproject.toml"

_LAYER_ORDER = ("_common", "_git", "_plan", "_review", "_atk", "_agents_server", "_hooks")
# `importlib.import_module`で後の層を読み込んでよい箇所。新しく足す前に、双方が使う処理を前の層へ移せないかを確かめる。
# pyfltr: allow-comment(判断の理由)
_DYNAMIC_LAYER_EDGES: dict[tuple[str, str], str] = {
    ("agent-toolkit/agent_toolkit/_atk/launch_admission_port.py", "agent_toolkit._agents_server.launch_admission"): (
        "起動の可否の判定は起動の層にあり、`atk.py`を通らない定時の仕事からも使う"
    ),
    ("agent-toolkit/agent_toolkit/_atk/runner_records_port.py", "agent_toolkit._agents_server.peer_sessions"): (
        "会話の起動の記録は起動の層が書く"
    ),
    ("agent-toolkit/agent_toolkit/_atk/runner_records_port.py", "agent_toolkit._agents_server.admission"): (
        "担当の枠の空きは起動の層が数える"
    ),
}
_ATK_UPPER = r"(?:lane(?:_\w+)?|loop|serve)"
_ATK_UPPER_MODULE_RE = re.compile(rf"agent_toolkit\._atk\.({_ATK_UPPER})(?:\.|$)")
_ATK_UPPER_NAME_RE = re.compile(rf"\b{_ATK_UPPER}\b", re.ASCII)
_ATK_UPPER_STRING_RE = re.compile(rf"[\"']agent_toolkit\._atk\.({_ATK_UPPER})(?=[.:\"'])")
# 公開スクリプトの集合は`.claude/skills/agent-toolkit-edit/references/implementation.md`
# 「agent_toolkitパッケージの配置と層」が定める。 pyfltr: allow-comment(連動先)
_AGENT_TOOLKIT_ROOT_MODULES = frozenset(
    {"hook.py", "atk.py", "agents_server_mcp.py", "wait_ci.py", "__init__.py", "conftest.py"}
)


@dataclasses.dataclass(frozen=True)
class _ImportBoundary:
    """`importers`から`internals`へのインポート（文字列で指定する読み込みを含む）を、`allowed_edges`の既存の辺を除いて失敗にする境界。

    境界の選び方と解消順は`docs/development/design-packages.md`「境界をまたぐ依存のチェックと段階計画」が示す。
    pyfltr: allow-comment(判断の理由)
    """

    name: str
    importers: tuple[str, ...]
    internals: tuple[str, ...]
    public_entry: str
    allowed_edges: tuple[tuple[str, str], ...]
    exempt: tuple[str, ...] = ()
    outside: tuple[str, ...] = ()


_IMPORT_BOUNDARIES: tuple[_ImportBoundary, ...] = (
    _ImportBoundary(
        name="レビュー表CLIの内部",
        importers=("agent_toolkit._agents_server", "agent_toolkit._hooks"),
        internals=(
            "agent_toolkit._atk.review_table",
            "agent_toolkit._atk.review_table_cli",
            "agent_toolkit._atk.review_table_format",
        ),
        public_entry="レビュー表の入力検査と書式を切り出す`agent_toolkit._review`",
        allowed_edges=(),
    ),
    _ImportBoundary(
        name="atk serveの画面",
        importers=("agent_toolkit",),
        internals=("agent_toolkit._atk.serve",),
        public_entry="画面に依らない集計を置く`agent_toolkit._atk.loop`か`agent_toolkit._atk`",
        allowed_edges=(
            ("agent-toolkit/agent_toolkit/atk.py", "agent_toolkit._atk.serve"),
            ("agent-toolkit/scripts/atk_serve_sessions_remote_helper.py", "agent_toolkit._atk.serve"),
        ),
        exempt=("agent_toolkit._atk.serve", "agent_toolkit._testing"),
        outside=("agent-toolkit/hooks", "agent-toolkit/scripts", "agent-toolkit/skills", "libexec", "pytools", "scripts"),
    ),
)


def _script_directories() -> tuple[pathlib.Path, ...]:
    directories = [
        _REPO_ROOT / "libexec",
        _REPO_ROOT / "scripts",
        _REPO_ROOT / "agent-toolkit/scripts",
    ]
    return tuple(path for path in directories if path.is_dir())


def _display_path(path: pathlib.Path) -> pathlib.Path:
    try:
        return path.relative_to(_REPO_ROOT)
    except ValueError:
        return path


def _problem(entry_path: pathlib.Path, source_path: pathlib.Path, detail: str) -> str:
    entry = _display_path(entry_path)
    if source_path == entry_path:
        return f"{entry}: {detail}"
    return f"{entry}: {_display_path(source_path)}経由で{detail}"


def _check_entry_script(entry_path: pathlib.Path, text: str, scripts_root: pathlib.Path | None = None) -> list[str]:
    dependencies = syntax.read_pep723_dependencies(text)
    search_paths = list(dict.fromkeys((entry_path.parent, scripts_root))) if scripts_root is not None else [entry_path.parent]
    sources = {entry_path: text}
    imports: dict[pathlib.Path, tuple[syntax.ImportReference, ...]] = {}
    queued = [entry_path]
    scheduled = {entry_path}
    problems: list[str] = []

    while queued:
        source_path = queued.pop(0)
        source = sources.pop(source_path, None)
        if source is None:
            source = syntax.read(source_path)
        try:
            references, inserted_paths = syntax.script_imports(source_path, source)
        except SyntaxError as exc:
            problems.append(
                _problem(
                    entry_path,
                    source_path,
                    f"構文解析に失敗: {exc}。表示されたファイルのPython構文を修正し、"
                    "uv run --frozen python scripts/check_script_imports.pyを再実行する。",
                )
            )
            continue
        imports[source_path] = references
        added_paths = [path for path in inserted_paths if path not in search_paths]
        search_paths.extend(added_paths)

        for unresolved_references in imports.values() if added_paths else (references,):
            for reference in unresolved_references:
                top_level = reference.name.partition(".")[0]
                if top_level in sys.stdlib_module_names or top_level in dependencies:
                    continue
                resolved = syntax.resolved_files(reference, search_paths)
                if resolved is None:
                    continue
                for module_path in resolved:
                    if module_path not in scheduled:
                        scheduled.add(module_path)
                        queued.append(module_path)

    unresolved: set[tuple[pathlib.Path, str]] = set()
    for source_path, references in imports.items():
        for reference in references:
            top_level = reference.name.partition(".")[0]
            if top_level in sys.stdlib_module_names or top_level in dependencies:
                continue
            if syntax.resolved_files(reference, search_paths) is None:
                unresolved.add((source_path, top_level))
    problems.extend(
        _problem(
            entry_path,
            source_path,
            f"解決不能なインポート `{top_level}`。外部依存なら起点のPEP 723 dependenciesへ追加し、"
            "内部モジュールならインポート先か探索パスを修正して"
            "uv run --frozen python scripts/check_script_imports.pyを再実行する。",
        )
        for source_path, top_level in sorted(unresolved, key=lambda item: (str(item[0]), item[1]))
    )
    return problems


def _check_script_directories() -> list[str]:
    problems: list[str] = []
    for directory in _script_directories():
        for script_path in syntax.python_files(directory):
            if script_path.name.endswith("_test.py"):
                continue
            text = syntax.read(script_path)
            if syntax.is_pep723_script(text):
                problems.extend(_check_entry_script(script_path, text, directory))
    return problems


def _check_agent_toolkit_layers() -> list[str]:
    scripts_root = _REPO_ROOT / "agent-toolkit/agent_toolkit"
    order = {name: index for index, name in enumerate(_LAYER_ORDER)}
    packages = {path.name for path in scripts_root.glob("_*") if path.name != "__pycache__" and syntax.python_files(path)}
    problems = [
        f"{_display_path(scripts_root / name)}: 層の順序に登録されていない内部サブパッケージ。"
        "次の操作: 依存の順の位置を決めて、`scripts/check_script_imports.py`の`_LAYER_ORDER`と"
        "`.claude/skills/agent-toolkit-edit/references/implementation.md`「agent_toolkitパッケージの配置と層」へ加える"
        for name in sorted(packages - {*_LAYER_ORDER, "_testing"})
    ]
    dynamic_edges: set[tuple[str, str]] = set()
    for layer in (*_LAYER_ORDER, "_testing"):
        layer_root = scripts_root / layer
        if not layer_root.is_dir():
            continue
        higher = _LAYER_ORDER[order[layer] + 1 :] if layer in order else ()
        for source_path in syntax.python_files(layer_root):
            text = syntax.read(source_path)
            names = higher if _is_test_support_module(source_path, scripts_root) else (*higher, "_testing")
            if syntax.RELATIVE_IMPORT_RE.search(text) is None and not syntax.may_import(text, names):
                continue
            tree = syntax.parse(source_path, text)
            for node in syntax.statements(tree):
                if isinstance(node, ast.ImportFrom) and node.level:
                    problems.append(
                        f"{_display_path(source_path)}:{node.lineno}: 相対インポートを使っている。"
                        "次の操作: agent_toolkitから始まる絶対インポートに置き換える。",
                    )
            for reference in syntax.extract_imports(tree, include_optional=True):
                components = reference.name.split(".")
                imported_layer = components[1] if components[0] == "agent_toolkit" and len(components) > 1 else components[0]
                if imported_layer == "_testing" and not _is_test_support_module(source_path, scripts_root):
                    problems.append(
                        f"{_display_path(source_path)}: 非テストモジュールから`_testing`をインポートしている。"
                        "本番でも使う部品を責務に合う本番のサブパッケージへ移し、その移動先からインポートする。",
                    )
                elif imported_layer in order and layer in order and order[imported_layer] > order[layer]:
                    problems.append(
                        f"{_display_path(source_path)}: 層の順序に反して`{imported_layer}`をインポートしている。"
                        "双方が使う部品を前の層へ移し、呼出側のインポートを移動先へそろえる。",
                    )
            for name in syntax.dynamic_import_names(tree, text):
                if syntax.within(name, tuple(f"agent_toolkit.{later}" for later in higher)) is not None:
                    dynamic_edges.add((_display_path(source_path).as_posix(), name))
    problems.extend(
        f"{path}: 層の順序に反して`{name}`を`import_module`で読み込んでいる。"
        "次の操作: 双方が使う部品を前の層へ移す。移せない時は、`scripts/check_script_imports.py`の"
        "`_DYNAMIC_LAYER_EDGES`へ理由と一緒に加える"
        for path, name in sorted(dynamic_edges - _DYNAMIC_LAYER_EDGES.keys())
    )
    problems.extend(
        f"scripts/check_script_imports.py: 許容した読み込み`{path}` -> `{name}`が現物に無い。"
        "次の操作: `_DYNAMIC_LAYER_EDGES`から除く"
        for path, name in sorted(_DYNAMIC_LAYER_EDGES.keys() - dynamic_edges)
    )
    return problems


def _check_atk_foundation() -> list[str]:
    atk_root = _REPO_ROOT / "agent-toolkit/agent_toolkit/_atk"
    problems: list[str] = []
    for path in syntax.python_files(atk_root):
        if path.name.endswith("_test.py") or path.name == "conftest.py":
            continue
        module = syntax.module_of(path, atk_root.parent)
        if _ATK_UPPER_MODULE_RE.match(module):
            continue
        text = syntax.read(path)
        found: set[tuple[int, str]] = set()
        if _ATK_UPPER_NAME_RE.search(syntax.import_text(text)) is not None:
            found |= {
                (reference.lineno, match.group(1))
                for reference in syntax.extract_imports(syntax.parse(path, text), include_optional=True)
                if (match := _ATK_UPPER_MODULE_RE.match(reference.name))
            }
        found |= {
            (lineno, match.group(1))
            for lineno, line in enumerate(text.splitlines(), start=1)
            for match in _ATK_UPPER_STRING_RE.finditer(line)
        }
        problems.extend(
            f"{_display_path(path)}:{lineno}: `_atk`の下層から、上層の`{upper}`を呼んでいる。"
            "次の操作: 両方が使う処理を下層へ移すか、呼ぶ側の処理を上層へ移す"
            "（関数の中のインポートや遅延読み込みに変えても向きは残る）"
            for lineno, upper in sorted(found)
        )
    return problems


def _is_test_support_module(source_path: pathlib.Path, scripts_root: pathlib.Path) -> bool:
    if source_path.name.endswith("_test.py") or source_path.name == "conftest.py":
        return True
    return source_path.relative_to(scripts_root).parts[0] == "_testing"


_RUFF_FILE_NOQA_RE = re.compile(r"^\s*#\s*ruff\s*:\s*noqa(?:\s*:\s*(?P<codes>[^#]*))?\s*$")
_GIT_LITERAL_RE = re.compile(r"[\"']git[\"']")
_NAMESPACE_NAMES = ("vars", "globals", "__class__")


@dataclasses.dataclass(frozen=True)
class _AgentToolkitSource:
    path: pathlib.Path
    text: str
    tree: ast.Module | None


def _may_run_git(text: str) -> bool:
    return "subprocess" in text and _GIT_LITERAL_RE.search(text) is not None


def _may_break_source_rules(path: pathlib.Path, text: str, unavailable: frozenset[str]) -> bool:
    return _is_entry_source(path) or _may_run_git(text) or syntax.names_word(text, (*_NAMESPACE_NAMES, *unavailable))


def _agent_toolkit_sources(unavailable: frozenset[str]) -> tuple[list[_AgentToolkitSource], list[str]]:
    roots = (
        _REPO_ROOT / "agent-toolkit/agent_toolkit",
        *sorted((_REPO_ROOT / "agent-toolkit/skills").glob("*/scripts")),
    )
    sources: list[_AgentToolkitSource] = []
    problems: list[str] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in syntax.python_files(root):
            if path.name.endswith("_test.py") or path.name == "conftest.py":
                continue
            text = syntax.read(path)
            try:
                if _may_break_source_rules(path, text, unavailable):
                    tree = syntax.parse(path, text)
                else:
                    syntax.check_syntax(path, text)
                    tree = None
            except SyntaxError as exc:
                problems.append(
                    f"{_display_path(path)}: 構文解析に失敗: {exc}。Python構文を修正し、"
                    "uv run --frozen python scripts/check_script_imports.pyを再実行する。"
                )
                continue
            sources.append(_AgentToolkitSource(path, text, tree))
    return sources, problems


def _file_level_f821_noqa_problems(source: _AgentToolkitSource) -> list[str]:
    if "noqa" not in source.text or "ruff" not in source.text:
        return []
    problems: list[str] = []
    for lineno, line in enumerate(source.text.splitlines(), start=1):
        match = _RUFF_FILE_NOQA_RE.match(line)
        if match is None:
            continue
        codes = match.group("codes")
        if codes is None or "F821" in {code.strip() for code in codes.split(",")}:
            problems.append(
                f"{_display_path(source.path)}:{lineno}: ファイル単位の`# ruff: noqa`が`F821`（未定義名）の検出を抑止している。"
                "次の操作: 使う名前を定義元から明示的にインポートし、ファイル単位の抑止から`F821`を除く"
            )
    return problems


def _namespace_write_problems(source: _AgentToolkitSource, tree: ast.Module) -> list[str]:
    if not syntax.names_word(source.text, _NAMESPACE_NAMES):
        return []
    problems: list[str] = []
    for statement in syntax.top_level_statements(tree.body):
        description = syntax.namespace_write_description(statement)
        if description is not None:
            problems.append(
                f"{_display_path(source.path)}:{statement.lineno}: "
                f"モジュールのトップレベルで名前空間へ書き込んでいる（{description}）。"
                "次の操作: 名前を注入せず、名前を使うモジュールが定義元から明示的にインポートする"
            )
    return problems


def _is_entry_source(path: pathlib.Path) -> bool:
    if path.parent == _REPO_ROOT / "agent-toolkit/agent_toolkit":
        return path.name in _AGENT_TOOLKIT_ROOT_MODULES
    return path.is_relative_to(_REPO_ROOT / "agent-toolkit/skills")


def _entry_layer_problems(source: _AgentToolkitSource, tree: ast.Module) -> list[str]:
    if not _is_entry_source(source.path):
        return []
    problems: list[str] = []
    for reference in syntax.extract_imports(tree, include_optional=True):
        components = reference.name.split(".")
        if components[0] != "agent_toolkit" or len(components) < 2:
            continue
        if components[1] == "_hooks" and source.path.name != "hook.py":
            problems.append(
                f"{_display_path(source.path)}: "
                "`_hooks`をインポートしている（`_hooks`をインポートできる起動スクリプトは`hook.py`だけ）。"
                "次の操作: フック以外からも使う部品を前の層（`_common`など）へ移し、移動先からインポートする"
            )
        elif components[1] == "_testing":
            problems.append(
                f"{_display_path(source.path)}: 非テストモジュールから`_testing`をインポートしている。"
                "本番でも使う部品を責務に合う本番のサブパッケージへ移し、その移動先からインポートする。"
            )
    return sorted(set(problems))


def _git_subprocess_problems(source: _AgentToolkitSource, tree: ast.Module) -> list[str]:
    relative = source.path.relative_to(_REPO_ROOT / "agent-toolkit").parts
    if relative[:2] in {("agent_toolkit", "_git"), ("agent_toolkit", "_testing")}:
        return []
    if not _may_run_git(source.text):
        return []
    return [
        f"{_display_path(source.path)}:{lineno}: `git`を`subprocess`で直接起動している。"
        "次の操作: `agent_toolkit._git.command`の共通関数（`run`など）で起動する"
        for lineno in syntax.git_subprocess_lines(tree)
    ]


def _agent_toolkit_unavailable_imports() -> frozenset[str]:
    data = tomllib.loads(_PYPROJECT_PATH.read_text(encoding="utf-8"))
    declared = {
        syntax.dependency_import_name(dep)
        for dep in [
            *data.get("project", {}).get("dependencies", []),
            *(dep for group in data.get("dependency-groups", {}).values() for dep in group),
        ]
        if isinstance(dep, str)
    }
    lock_path = _REPO_ROOT / "agent-toolkit/scripts/launch.py.lock"
    if not lock_path.is_file():
        return frozenset()
    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    runtime = {syntax.dependency_import_name(package["name"]) for package in lock.get("package", [])}
    return frozenset(declared - runtime)


def _dev_dependency_import_problems(source: _AgentToolkitSource, tree: ast.Module, unavailable: frozenset[str]) -> list[str]:
    if source.path.is_relative_to(_REPO_ROOT / "agent-toolkit/agent_toolkit/_testing"):
        return []
    problems: list[str] = []
    for reference in syntax.extract_imports(tree):
        top_level = reference.name.partition(".")[0]
        if top_level in unavailable and reference.fallback is None:
            problems.append(
                f"{_display_path(source.path)}:{reference.lineno}: "
                f"agent-toolkitの実行依存に無い`{top_level}`をインポートしている（配布先の環境には導入されない）。"
                "次の操作: テストだけが使うコードなら`agent-toolkit/agent_toolkit/_testing/`へ移す。"
                "本番のコードが使う場合は`agent-toolkit/scripts/launch.py`のインラインメタデータの`dependencies`と"
                "直下の`pyproject.toml`の`[project] dependencies`へ同じ表記で加え、両方のロックファイルを更新する"
            )
    return problems


def _check_agent_toolkit_sources() -> list[str]:
    unavailable = _agent_toolkit_unavailable_imports()
    sources, problems = _agent_toolkit_sources(unavailable)
    for source in sources:
        problems.extend(_file_level_f821_noqa_problems(source))
        if source.tree is None:
            continue
        problems.extend(_namespace_write_problems(source, source.tree))
        problems.extend(_entry_layer_problems(source, source.tree))
        problems.extend(_git_subprocess_problems(source, source.tree))
        problems.extend(_dev_dependency_import_problems(source, source.tree, unavailable))
    return problems


def _check_agent_toolkit_root_modules() -> list[str]:
    scripts_root = _REPO_ROOT / "agent-toolkit/agent_toolkit"
    return [
        f"{_display_path(path)}: 公開スクリプト以外のモジュールが直下にある（責務別サブパッケージへ置く）"
        for path in sorted(scripts_root.glob("*.py"))
        if not path.name.endswith("_test.py") and path.name not in _AGENT_TOOLKIT_ROOT_MODULES
    ]


def _check_project_modules_have_no_pep723() -> list[str]:
    roots = (
        _REPO_ROOT / "agent-toolkit/agent_toolkit",
        *sorted((_REPO_ROOT / "agent-toolkit/skills").glob("*/scripts")),
    )
    problems: list[str] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in syntax.python_files(root):
            text = syntax.read(path)
            if "# /// script" in text:
                problems.append(
                    f"{_display_path(path)}: uvプロジェクト配下にPEP 723宣言が残っている。"
                    "`# /// script`から閉じる`# ///`までの宣言を削除し、"
                    "uv run --frozen python scripts/check_script_imports.pyを再実行する。"
                )
    return problems


def _resolve_module_file(module: str) -> pathlib.Path | None:
    base = _REPO_ROOT / pathlib.Path(*module.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _check_project_scripts() -> list[str]:
    problems: list[str] = []
    if not _PYPROJECT_PATH.is_file():
        return problems
    data = tomllib.loads(_PYPROJECT_PATH.read_text(encoding="utf-8"))
    scripts = data.get("project", {}).get("scripts", {})
    for name, target in sorted(scripts.items()):
        if not isinstance(target, str) or ":" not in target:
            problems.append(f"[project.scripts] {name}: `module:function`形式でない: {target}")
            continue
        module, _sep, function = target.partition(":")
        module_file = _resolve_module_file(module)
        if module_file is None:
            problems.append(
                f"[project.scripts] {name}: モジュールファイルが実在しない: {module}。"
                "pyproject.tomlの[project.scripts]で参照するモジュールを実在するモジュールへ修正して再検査する。"
            )
            continue
        try:
            tree = ast.parse(module_file.read_text(encoding="utf-8"), filename=str(module_file))
        except SyntaxError as exc:
            problems.append(
                f"[project.scripts] {name}: {module_file}の構文解析に失敗: {exc}。Python構文を修正し、"
                "uv run --frozen python scripts/check_script_imports.pyを再実行する。"
            )
            continue
        if function not in syntax.top_level_bound_names(tree):
            problems.append(
                f"[project.scripts] {name}: {module_file}に`{function}`の定義が見当たらない。"
                "pyproject.tomlの[project.scripts]で参照するfunctionを、定義または再exportされた関数へ修正して再検査する。"
            )
    return problems


def _check_import_boundaries(boundaries: tuple[_ImportBoundary, ...] | None = None) -> list[str]:
    package_root = _REPO_ROOT / "agent-toolkit/agent_toolkit"
    problems: list[str] = []
    for boundary in _IMPORT_BOUNDARIES if boundaries is None else boundaries:
        observed: set[tuple[str, str]] = set()
        named = tuple(name.rpartition(".")[2] for name in boundary.internals)
        inside = [
            path
            for path in syntax.python_files(package_root)
            if syntax.within(module := syntax.module_of(path, package_root), boundary.importers) is not None
            and syntax.within(module, boundary.exempt) is None
        ]
        for path in sorted([*inside, *(path for root in boundary.outside for path in syntax.python_files(_REPO_ROOT / root))]):
            if path.name.endswith("_test.py") or path.name == "conftest.py":
                continue
            text = syntax.read(path)
            if not syntax.may_import(text, named):
                continue
            tree = syntax.parse(path, text)
            for name in (*syntax.static_import_names(tree), *syntax.dynamic_import_names(tree, text)):
                internal = syntax.within(name, boundary.internals)
                if internal is not None:
                    observed.add((_display_path(path).as_posix(), internal))
        allowed = set(boundary.allowed_edges)
        problems.extend(
            f"{importer}: 境界「{boundary.name}」の内部`{internal}`を新たにインポートしている。"
            f"次の操作: 正式な呼び出し先（{boundary.public_entry}）を使う。"
            "公開入口に無い処理が要るなら公開入口へ移してから使う"
            for importer, internal in sorted(observed - allowed)
        )
        problems.extend(
            f"scripts/check_script_imports.py: 境界「{boundary.name}」の許容辺`{importer}` -> `{internal}`が現物に無い。"
            "次の操作: 解消した辺を`_IMPORT_BOUNDARIES`の`allowed_edges`から除く"
            for importer, internal in sorted(allowed - observed)
        )
    return problems


def main() -> int:
    syntax.python_files.cache_clear()
    syntax.read.cache_clear()
    problems = (
        _check_script_directories()
        + _check_project_scripts()
        + _check_agent_toolkit_layers()
        + _check_atk_foundation()
        + _check_agent_toolkit_root_modules()
        + _check_agent_toolkit_sources()
        + _check_project_modules_have_no_pep723()
        + _check_import_boundaries()
    )
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    if problems:
        print(Check.MISTAKE, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    gc.disable()
    sys.exit(main())
