from __future__ import annotations

import ast
import functools
import importlib.machinery
import json
import pathlib
import re
import subprocess
import sys

import pytest

from scripts.verification_scan_rules import local_import_exists, scan_files

_ROOT = pathlib.Path(__file__).resolve().parent
_SHARDS = 4


@functools.cache
def _installed_search_path() -> tuple[str, ...]:
    result = subprocess.run(
        [sys.executable, "-I", "-c", "import json, sys; print(json.dumps(sys.path))"],
        cwd=_ROOT.anchor,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return tuple(json.loads(result.stdout))


@functools.cache
def _tracked_tests() -> tuple[pathlib.Path, ...]:
    return tuple(scan_files(__file__))


def _shard(tests: tuple[pathlib.Path, ...], shard: int) -> list[pathlib.Path]:
    return list(tests[shard::_SHARDS])


# 文字列の中の行も含めて、importする名前の候補を本文から拾う。行継続は別に扱う。  pyfltr: allow-comment
_IMPORT_LINE = re.compile(
    r"(?:^|[;:])[ \t]*(?:lazy[ \t]+)?(?:from[ \t]+(?P<module>[^\s;#]+)|import[ \t]+(?P<names>[^;#\n]+))",
    re.MULTILINE,
)
_CONTINUED_IMPORT = re.compile(r"\b(?:from|import)\b[^\n]*\\\n")


def _may_have_unresolved_import(source: str, directory: pathlib.Path, search_path: tuple[str, ...]) -> bool:
    """本文のimportらしい行に、解決できない名前がありうるかを返す。

    試験の全件の構文解析は毎回10秒を超えるため、全ての候補が解決するファイルを先に除く。
    候補は実際のimportを必ず含むので、見逃しは増えない。
    pyfltr: allow-comment
    """
    if _CONTINUED_IMPORT.search(source) is not None:
        return True
    names: set[str] = set()
    for match in _IMPORT_LINE.finditer(source):
        if (module := match["module"]) is not None:
            names.add(module.split(".")[0])
        else:
            names.update(part.strip().split(" ")[0].split(".")[0] for part in match["names"].split(","))
    names.discard("")
    return any(not _resolves(name, directory, search_path) for name in names)


def _imports(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    # importは文にだけ現れるため、式の中はたどらない。  pyfltr: allow-comment
    statements: list[ast.AST] = [tree]
    for node in statements:
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
        for field in ("body", "handlers", "orelse", "finalbody", "cases"):
            statements.extend(getattr(node, field, ()))
    return names


def _changes_search_path(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call) and (_adds_sys_path(node.func) or _is_temporary_sys_path(node.func))
        for node in ast.walk(tree)
    )


def _adds_sys_path(func: ast.expr) -> bool:
    return (
        isinstance(func, ast.Attribute)
        and func.attr in {"insert", "append"}
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "path"
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "sys"
    )


def _is_temporary_sys_path(func: ast.expr) -> bool:
    return (isinstance(func, ast.Name) and func.id == "temporary_sys_path") or (
        isinstance(func, ast.Attribute) and func.attr == "temporary_sys_path"
    )


def _unresolved_imports(path: pathlib.Path, search_path: tuple[str, ...]) -> list[str]:
    source = path.read_text(encoding="utf-8")
    if not _may_have_unresolved_import(source, path.parent, search_path):
        return []
    tree = ast.parse(source, filename=str(path))
    unresolved = [name for name in sorted(_imports(tree)) if not _resolves(name, path.parent, search_path)]
    # 探索パスを加える試験は対象外にする。全節をたどる判定のため、解決できない名前がある時だけ確かめる。  pyfltr: allow-comment
    return [] if unresolved and _changes_search_path(tree) else unresolved


def _resolves(name: str, directory: pathlib.Path, search_path: tuple[str, ...]) -> bool:
    return (
        name in sys.stdlib_module_names
        or name in sys.builtin_module_names
        or _installed(name, search_path)
        or local_import_exists(directory, name)
    )


@functools.cache
def _installed(name: str, search_path: tuple[str, ...]) -> bool:
    return importlib.machinery.PathFinder.find_spec(name, list(search_path)) is not None


def _violations(root: pathlib.Path, tests: list[pathlib.Path], search_path: tuple[str, ...]) -> list[str]:
    return [
        f"{test.relative_to(root).as_posix()}: {name}"
        for test in tests
        if test.is_file()
        for name in _unresolved_imports(test, search_path)
    ]


@pytest.mark.cpu_limit(
    2.0,
    reason=(
        "追跡試験の1/4のASTと導入済み検索パスを照合し、実行組合せ依存のimportを検出する全量検査の1片"
        "（分割前の全体でLinux CI CPU4.422秒）"
    ),
)
@pytest.mark.parametrize("shard", range(_SHARDS))
def test_tracked_tests_resolve_imports_without_run_state(shard: int) -> None:
    """追跡試験を分けた1片を検査する。判定はファイルごとに閉じる。  pyfltr: allow-comment

    全量を1つの試験で解析すると単独で6.5〜12秒かかり、負荷下で10秒の上限を超えた。
    """
    violations = _violations(_ROOT, _shard(_tracked_tests(), shard), _installed_search_path())
    assert not violations, (
        "別ディレクトリのモジュールを裸の名前でimportしている。"
        "次の操作: 公開されたCLI（`agent_toolkit._atk.run_script.dispatch`など）経由で呼ぶか、"
        "テスト自身で`sys.path`へ対象ディレクトリを明示的に加える: " + ", ".join(violations)
    )


def test_shards_cover_every_tracked_test() -> None:
    tests = _tracked_tests()
    assigned = [test for shard in range(_SHARDS) for test in _shard(tests, shard)]
    assert sorted(assigned) == sorted(tests), "分割のどのケースにも入らないか、複数のケースに入るファイルがある"


def test_cross_directory_import_is_reported(tmp_path: pathlib.Path) -> None:
    (tmp_path / "scripts_a").mkdir()
    (tmp_path / "scripts_a" / "helper_only_here.py").write_text("VALUE = 1\n", encoding="utf-8")
    test = tmp_path / "scripts_b" / "sample_test.py"
    test.parent.mkdir()
    test.write_text("import helper_only_here\n", encoding="utf-8")

    assert _violations(tmp_path, [test], _installed_search_path()) == ["scripts_b/sample_test.py: helper_only_here"]


def test_same_directory_and_explicit_path_are_accepted(tmp_path: pathlib.Path) -> None:
    (tmp_path / "helper_same.py").write_text("VALUE = 1\n", encoding="utf-8")
    same = tmp_path / "same_test.py"
    same.write_text("import json\nimport pytest\nimport helper_same\n", encoding="utf-8")
    explicit = tmp_path / "explicit_test.py"
    explicit.write_text(
        "import sys\nsys.path.insert(0, 'elsewhere')\nimport helper_elsewhere\n",
        encoding="utf-8",
    )
    scoped = tmp_path / "scoped_test.py"
    scoped.write_text(
        "from agent_toolkit._testing.sys_path import temporary_sys_path\n"
        "with temporary_sys_path('elsewhere'):\n"
        "    import helper_elsewhere\n",
        encoding="utf-8",
    )

    assert not _violations(tmp_path, [same, explicit, scoped], _installed_search_path())
