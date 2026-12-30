import ast
import pathlib
import re
import unicodedata

import pytest
from agent_toolkit._agents_server import tool_call_metrics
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
            found.extend(f"{label}:{line}: platformdirsの{alias.name}の名前でのインポート" for alias in node.names)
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
                f"{label}:{line}: 解決関数{alias.name}の名前でのインポート" for alias in node.names if alias.name in _RESOLVERS
            )
    found.extend(
        f"{label}:{getattr(value, 'lineno', 0)}: インポート時に固まる保存先"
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
        ("from agent_toolkit._common.state_paths import state_dir\n", "解決関数state_dirの名前でのインポート"),
        ("from agent_toolkit._common import state_paths\nROOT = state_paths.state_dir() / 'x'\n", "インポート時に固まる保存先"),
        ("def f(root=storage_locations.home()):\n    return root\n", "インポート時に固まる保存先"),
        ("from platformdirs import user_state_dir\n", "platformdirsのuser_state_dirの名前でのインポート"),
        ("from platformdirs.unix import Unix\n", "platformdirsのUnixの名前でのインポート"),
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


_RETENTION = {
    "ci-candidate": "ci_expiry: 7日、再開・保留中は解決まで",
    "ci-first-failures": "ci_expiry: 30日、保留中は解決まで",
    "release-verification": "ci_expiry: 30日、保留中は解決まで",
    "plan-checkouts": "plans_checkout: 7日、作業中と取得先不明は保存または明示解放まで",
    "locks/review-table": "expiry_sweep: 最終使用から7日",
    "locks/ci-cache.sqlite3": "CIの同時使用を調停する固定の1ファイル",
    "locks/review-audit": "監査記録の排他を保つ固定ロック",
    "locks/run-skill": "同名の起動を防ぐためスキル単位のロックを再利用",
    "locks/payg-issue.lock": "発行の排他を保つ固定ロック",
    "locks/gemini-payg.lock": "課金の排他を保つ固定ロック",
    "locks": "git_sync_lock: 最終使用から7日",
    "locks/f'{digest}.lock'": "git_sync_lock: 最終使用から7日",
    "creation-times": "保存済み計画の日付を再利用する索引1件",
    "agents-server": "shared_sweep: 7日、未受領は受領まで",
    "agents-server-instances": "shared_sweep: 7日、結果からの参照は受領まで",
    "agents-runner": "agents_db: 30日、未処理は完了まで",
    "agents-server.log": "logging_configのサイズ制限で世代交代",
    "agents-server-tool-calls.jsonl": "tool_call_metricsのサイズ制限で世代交代",
    "permissionrequest.log": "permissionrequestのサイズ制限で世代交代",
    "delegate-debug": "claude_diagnostics: 64MiB、使用中を除く",
    "config-confirmations": "config_confirmations.discard: 24時間",
    "session-activity": "session_activity.sweep_exited_records: プロセスの終了まで",
    "hook-sessions": "session_state: 14日、使用・再開中を除く",
    "nested-agent-launches": "expiry_sweep: 14日",
    "sweeps": "中断の再試行に使う最新1回",
    "model-catalog": "エンジンごとに最新の一覧1件",
    "managed-temp": "managed_temp: 所有終了と利用終了まで",
    "plugin-root-leases": "プラグインの使用を示すため所有者の終了まで",
    "recorded-process-reclaim": "reclaim_records.delete: 子プロセスの回収まで",
    "services": "配布世代と稼働中の参照は停止・更新処理が管理",
    "session-review": "振り返りの再開と過去の費用集計の根拠",
    "lanes": "lane_records.sweep: 割当解放まで",
    "lane-targets": "ブランチ別の排他を保つため再利用",
    "lane-workers": "lane_worker_locks: 最終使用から7日、登録・起動中・旧バージョンの稼働中は保持",
    "retired-lane-metrics": "retired_lane_metrics: 24時間",
    "run-skill": "run_skill: 30日、未処理は完了まで",
    "process-loop": "再開と実行状況の照合",
    "allocation-review": "配分の担当の作業ディレクトリとして使い続ける空の1か所",
    "serve": "画面の認証・購読・参照用索引を再起動後も使用",
    "payg-budget": "課金の重複防止と予算の照合",
    "public-posts": "同じ投稿の再通知を防ぐためリポジトリ単位で上書き",
    "wi-policies-v6": "巻き戻し検出のため保存元別に最新1件",
    "wi-sync": "保存元別の同期状況を再起動後も照合",
    **{
        name: "再起動後も使う固定名の状態を上書き"
        for name in (
            "config-shared-migration.json",
            "review-audit.json",
            "usage-settings.json",
            "codex-fast-start.json",
            "codex-fast-success.json",
            "codex-fast-success.lock",
            "mcp-answers.json",
            "payg-peers.json",
            "improvement-intake.json",
            "wi-closed-headers.json",
            "sync-report.json",
            "allocation-reset-check.json",
            "codex-global-resets.json",
            "operations.lock",
            "usage-observations.lock",
        )
    },
}


def _storage_keys(source: str) -> set[str]:
    if not re.search(r"\b(?:state|lock|cache)_dir\b", source):
        return set()
    nodes = list(ast.walk(ast.parse(source)))
    names = {
        node.targets[0].id: node.value.value
        for node in nodes
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    }
    roots = {"state_dir": "", "lock_dir": "locks/", "cache_dir": ""}

    def resolver(node: ast.expr) -> str | None:
        if isinstance(node, ast.IfExp):
            return resolver(node.body) if resolver(node.body) is not None else resolver(node.orelse)
        if isinstance(node, ast.Call):
            fn = node.func
            return roots.get(fn.attr if isinstance(fn, ast.Attribute) else fn.id if isinstance(fn, ast.Name) else "")
        return None

    names["tool_call_metrics.FILE_NAME"] = tool_call_metrics.FILE_NAME
    result = set()
    aliases: dict[tuple[ast.AST, str], str] = {}
    pending: list[tuple[ast.AST, ast.AST]] = [(nodes[0], nodes[0])]
    while pending:
        node, scope = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = node
        pending.extend((child, scope) for child in reversed(list(ast.iter_child_nodes(node))))
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.targets[0], ast.Name)
            and (prefix := resolver(node.value)) is not None
        ):
            aliases[scope, node.targets[0].id] = prefix
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parent, child = node.left, node.right
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath" and node.args:
            parent, child = node.func.value, node.args[0]
        else:
            continue
        prefix = aliases.get((scope, parent.id)) if isinstance(parent, ast.Name) else resolver(parent)
        if prefix is None:
            continue
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            name = child.value
        else:
            name = names.get(ast.unparse(child), ast.unparse(child))
        result.add(prefix + name.split("/", 1)[0])
    return result


@pytest.mark.cpu_limit(5.0, reason="製品とスクリプトの保存先をASTで列挙する")
def test_storage_retention() -> None:
    actual = set()
    for path in scan_files(__file__, "retention"):
        actual.update(_storage_keys(path.read_text(encoding="utf-8")))
    assert actual == _RETENTION.keys(), "保存先には保持上限と回収主体か恒久保持の根拠を登録し、廃止時には既存分の処置も確認する"
    assert all(_RETENTION.values())


@pytest.mark.parametrize("expression", ["state_dir() / 'new'", "p.state_dir().joinpath('new')", "p.lock_dir() / 'new'"])
def test_unregistered_storage_is_detected(expression: str) -> None:
    assert _storage_keys(expression) - _RETENTION.keys()
