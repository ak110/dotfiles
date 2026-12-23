"""保存先の解決を`agent_toolkit._common.storage_locations`の外で行うコードを検出する。  pyfltr: allow-comment

解決モジュールを通らない直接参照には、試験中と隔離の混在での拒否も、保存先のルートの付け替えも働かない。
"""

import ast
import pathlib
import re
import unicodedata

import pytest
from agent_toolkit._common import storage_locations

from scripts.verification_scan_rules import scan_files

_RESOLUTION_MODULE = pathlib.Path(storage_locations.__file__).resolve()
_RESOLVERS = frozenset(
    {
        "home",
        "home_in",
        "user_directory",
        "local_app_data",
        "known_local_app_data",
        "state_dir",
        "lock_dir",
        "config_dir",
        "data_dir",
        "cache_dir",
        "managed_temp_dir",
        "private_notes_dir",
        "implicit_private_notes_dir",
        "default_private_notes",
        "implicit_private_notes",
        "temp_root_path",
        "state_root_path",
        "claude_config_dir",
        "codex_home",
    }
)

_RESOLVER_MODULES = frozenset(
    {
        "agent_toolkit._common.storage_locations",
        "agent_toolkit._common.state_paths",
        "agent_toolkit._common.private_notes",
        "agent_toolkit._common.host_homes",
    }
)


def _evaluated_nodes(node: ast.AST) -> list[ast.AST]:
    """`node`の評価で即時に実行される部分木を返す。  pyfltr: allow-comment
    lambdaの本体は呼び出されるまで評価されないため除く。
    """
    nodes: list[ast.AST] = []
    pending = [node]
    while pending:
        current = pending.pop()
        nodes.append(current)
        pending.extend(child for child in ast.iter_child_nodes(current) if not isinstance(child, ast.Lambda))
    return nodes


_PATH_CLASSES = frozenset({"Path", "PosixPath", "WindowsPath"})


def _calls_resolver(node: ast.AST, platformdirs_names: frozenset[str]) -> bool:
    for child in _evaluated_nodes(node):
        if not isinstance(child, ast.Call):
            continue
        function = child.func
        name = function.attr if isinstance(function, ast.Attribute) else function.id if isinstance(function, ast.Name) else ""
        if name in _RESOLVERS or (isinstance(function, ast.Attribute) and _is_platformdirs(function.value, platformdirs_names)):
            return True
    return False


def _is_platformdirs(node: ast.AST, platformdirs_names: frozenset[str]) -> bool:
    return isinstance(node, ast.Name) and node.id in platformdirs_names


def _bound_names(nodes: list[ast.AST]) -> tuple[frozenset[str], frozenset[str]]:
    platformdirs_names = {"platformdirs"}
    path_names = set(_PATH_CLASSES)
    for node in nodes:
        if isinstance(node, ast.Import):
            platformdirs_names.update(
                alias.asname for alias in node.names if alias.name == "platformdirs" and alias.asname is not None
            )
        elif isinstance(node, ast.ImportFrom) and node.module == "pathlib":
            path_names.update(alias.asname for alias in node.names if alias.name in _PATH_CLASSES and alias.asname is not None)
    return frozenset(platformdirs_names), frozenset(path_names)


def _is_path_class(node: ast.AST, path_names: frozenset[str]) -> bool:
    return (isinstance(node, ast.Name) and node.id in path_names) or (
        isinstance(node, ast.Attribute) and node.attr in _PATH_CLASSES
    )


def _home_literal(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("~")


def _expands_home_literal(node: ast.Call, path_names: frozenset[str]) -> bool:
    function = node.func
    name = function.attr if isinstance(function, ast.Attribute) else function.id if isinstance(function, ast.Name) else ""
    if name != "expanduser":
        return False
    if node.args:
        return _home_literal(node.args[0])
    receiver = function.value if isinstance(function, ast.Attribute) else None
    return (
        isinstance(receiver, ast.Call)
        and _is_path_class(receiver.func, path_names)
        and bool(receiver.args)
        and _home_literal(receiver.args[0])
    )


def _import_time_values(tree: ast.Module) -> list[ast.AST]:
    values: list[ast.AST] = []
    bodies: list[list[ast.stmt]] = [tree.body]
    while bodies:
        for statement in bodies.pop():
            if isinstance(statement, (ast.Assign, ast.AnnAssign)) and statement.value is not None:
                values.append(statement.value)
            elif isinstance(statement, ast.ClassDef):
                bodies.append(statement.body)
            elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                values.extend(statement.args.defaults)
                values.extend(default for default in statement.args.kw_defaults if default is not None)
            elif isinstance(statement, (ast.If, ast.Try)):
                bodies.append(statement.body)
    return values


# 違反は必ずこのいずれかの名前を本文に持つ。どれも無いファイルは構文解析を省く。  pyfltr: allow-comment
_CANDIDATE = re.compile(
    "|".join(
        [
            r"\b(?:" + "|".join(sorted(map(re.escape, _RESOLVERS))) + r")\b",
            "expanduser|platformdirs",
            *map(re.escape, storage_locations.DIRECTORY_ENVIRONMENT_NAMES),
        ]
    )
)


_VIOLATING_NODES = frozenset({ast.Call, ast.Attribute, ast.ImportFrom, ast.Subscript})


def violations(source: str, label: str) -> list[str]:
    if _CANDIDATE.search(unicodedata.normalize("NFKC", source)) is None:
        return []
    tree = ast.parse(source, filename=label)
    found: list[str] = []
    names = set(storage_locations.DIRECTORY_ENVIRONMENT_NAMES)
    nodes = list(ast.walk(tree))
    platformdirs_names, path_names = _bound_names(nodes)
    for node in nodes:
        if type(node) not in _VIOLATING_NODES:
            continue
        line = getattr(node, "lineno", 0)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "home"
            and _is_path_class(node.func.value, path_names)
        ):
            found.append(f"{label}:{line}: Path.home()")
        elif isinstance(node, ast.Call) and _expands_home_literal(node, path_names):
            found.append(f"{label}:{line}: `~`の展開")
        elif isinstance(node, ast.Attribute) and _is_platformdirs(node.value, platformdirs_names):
            found.append(f"{label}:{line}: platformdirs.{node.attr}")
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "platformdirs":
            found.extend(f"{label}:{line}: platformdirsの{alias.name}の名前でのimport" for alias in node.names)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"get", "getenv"}
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value in names
        ):
            found.append(f"{label}:{line}: 環境変数{node.args[0].value}の読み取り")
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and isinstance(node.slice, ast.Constant)
            and node.slice.value in names
        ):
            found.append(f"{label}:{line}: 環境変数{node.slice.value}の読み取り")
        elif isinstance(node, ast.ImportFrom) and node.module in _RESOLVER_MODULES:
            found.extend(
                f"{label}:{line}: 解決関数{alias.name}の名前でのimport" for alias in node.names if alias.name in _RESOLVERS
            )
    found.extend(
        f"{label}:{getattr(value, 'lineno', 0)}: import時に固まる保存先"
        for value in _import_time_values(tree)
        if _calls_resolver(value, platformdirs_names)
    )
    return found


@pytest.mark.cpu_limit(
    5.0,
    reason="製品Python全量のASTから保存先の直接参照を探す不変条件（他の全量AST検査と同程度の所要）。",
)
def test_storage_locations_are_resolved_in_one_module() -> None:
    found = [
        item
        for path in scan_files(__file__)
        if path.resolve() != _RESOLUTION_MODULE
        for item in violations(path.read_text(encoding="utf-8"), path.relative_to(_RESOLUTION_MODULE.parents[1]).as_posix())
    ]
    assert not found, "保存先は`agent_toolkit._common.storage_locations`の関数で解決する:\n" + "\n".join(found)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import pathlib\nx = 1\ndef f():\n    return pathlib.Path.home()\n", "Path.home()"),
        ("def f():\n    return platformdirs.user_state_dir('x')\n", "platformdirs.user_state_dir"),
        ("import os\ndef f():\n    return os.environ.get('XDG_STATE_HOME')\n", "環境変数XDG_STATE_HOMEの読み取り"),
        ("def f(env):\n    return env['LOCALAPPDATA']\n", "環境変数LOCALAPPDATAの読み取り"),
        ("from agent_toolkit._common.state_paths import state_dir\n", "解決関数state_dirの名前でのimport"),
        ("from agent_toolkit._common import state_paths\nROOT = state_paths.state_dir() / 'x'\n", "import時に固まる保存先"),
        ("def f(root=storage_locations.home()):\n    return root\n", "import時に固まる保存先"),
        ("from platformdirs import user_state_dir\n", "platformdirsのuser_state_dirの名前でのimport"),
        ("from platformdirs.unix import Unix\n", "platformdirsのUnixの名前でのimport"),
        ("import platformdirs as pd\ndef f():\n    return pd.user_state_dir('x')\n", "platformdirs.user_state_dir"),
        ("from pathlib import Path as P\ndef f():\n    return P.home()\n", "Path.home()"),
        ("import os\ndef f():\n    return os.path.expanduser('~/.config')\n", "`~`の展開"),
        ("import pathlib\ndef f():\n    return pathlib.Path('~').expanduser()\n", "`~`の展開"),
    ],
)
def test_violations_detect_direct_references(source: str, expected: str) -> None:
    assert [item.split(": ", 1)[1] for item in violations(source, "probe.py")] == [expected]


def test_violations_allow_names_and_user_paths() -> None:
    source = (
        "import pathlib\n"
        "NAMES = ('HOME', 'XDG_STATE_HOME')\n"
        "import platformdirs as pd\n"
        "def f(env, value):\n"
        "    env['HOME'] = '/x'\n"
        "    return pathlib.Path(value).expanduser(), storage_locations.state_dir()\n"
    )
    assert violations(source, "probe.py") == []
