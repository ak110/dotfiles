import ast
import pathlib

import pytest

from scripts.verification_scan_rules import scan_files

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_ATTRIBUTES = frozenset({"st_mtime", "st_mtime_ns", "st_ctime", "st_ctime_ns"})
_PASSING_CALLS = frozenset(
    {"max", "min", "int", "float", "round", "floor", "fromtimestamp", "astimezone", "timestamp", "tuple", "list", "sorted"}
)
_ORDERINGS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
_A = "agent-toolkit/agent_toolkit"
_RETENTION = "数十秒以上の保持・待機の期限で、1秒の差が結果を変えない"
_ALLOWED = (
    (f"{_A}/_agents_server/service_prune.py", "_ISOLATED_QUIET_SECONDS", _RETENTION),
    (f"{_A}/_agents_server/service_prune.py", "_START_REQUEST_KEEP_SECONDS", _RETENTION),
    (f"{_A}/_agents_server/session_listing.py", "st_mtime < recent", _RETENTION),
    (f"{_A}/_atk/agents_exit_session.py", "st_mtime < threshold", _RETENTION),
    (f"{_A}/_atk/loop/merge_queue_worker.py", "_STALL_SECONDS", _RETENTION),
    (f"{_A}/_atk/loop/retired_lane_metrics.py", "RETENTION_SECONDS", _RETENTION),
    (f"{_A}/_atk/loop/snapshot_lanes.py", "_EVENT_SCAN_SECONDS", _RETENTION),
    (f"{_A}/_atk/run_skill.py", "LOG_RETENTION_SECONDS", _RETENTION),
    (f"{_A}/_atk/wi/sync.py", "PULL_MIN_INTERVAL_SECONDS", _RETENTION),
    (f"{_A}/_common/config_confirmations.py", "VALID_SECONDS", _RETENTION),
    (f"{_A}/_common/payg_ledgers.py", "st_mtime < unused", _RETENTION),
    (f"{_A}/_common/plugin_root_leases.py", "START_RESERVATION_SECONDS", _RETENTION),
    (f"{_A}/_common/session_review.py", "interval", _RETENTION),
    (f"{_A}/_common/session_review.py", "30 * 24 * 60 * 60", _RETENTION),
    (f"{_A}/_common/session_review.py", "st_mtime < expired_before", _RETENTION),
    (f"{_A}/_common/session_state.py", "st_mtime < threshold", _RETENTION),
    (f"{_A}/_hooks/background_tasks_entries.py", "max_age_seconds", _RETENTION),
    ("pytools/_internal/local_plugin_release.py", "datetime.timedelta(days=1)", _RETENTION),
    (f"{_A}/_atk/run_skill_batch_lines.py", "_SINCE.timestamp()", "固定の日付との比較"),
    (f"{_A}/_common/session_review.py", "st_mtime > before", "`before`も別のファイルの更新時刻"),
    (f"{_A}/_plan/locations.py", "candidate <= modified", "日付との比較"),
    (f"{_A}/_atk/managed_temp/cleanup_times.py", "st_mtime_ns <= now_ns", "未来の時刻の補正"),
)


def _called(node: ast.Call) -> str:
    function = node.func
    if isinstance(function, ast.Attribute):
        return function.attr
    return function.id if isinstance(function, ast.Name) else ""


def _is_cutoff(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "cutoff"


def _is_file_time(node: ast.AST | None, names: set[str], functions: set[str], local: set[str]) -> bool:
    def check(child: ast.AST | None) -> bool:
        return _is_file_time(child, names, functions, local)

    match node:
        case ast.Attribute():
            return node.attr in _ATTRIBUTES
        case ast.Name():
            return node.id in names
        case ast.BinOp():
            return check(node.left) or check(node.right)
        case ast.BoolOp():
            return any(map(check, node.values))
        case ast.IfExp():
            return check(node.body) or check(node.orelse)
        case ast.Tuple() | ast.List():
            return any(map(check, node.elts))
        case ast.GeneratorExp() | ast.ListComp() | ast.SetComp():
            return check(node.elt)
        case ast.Subscript() | ast.Starred() | ast.NamedExpr():
            return check(node.value)
        case ast.Call():
            called = _called(node)
            if called in functions or called in {"getmtime", "getctime"}:
                return True
            receiver = node.func.value if isinstance(node.func, ast.Attribute) else None
            return (called in _PASSING_CALLS or called in local) and (check(receiver) or any(map(check, node.args)))
    return False


def _own_nodes(scope: ast.AST) -> list[ast.AST]:
    found: list[ast.AST] = []
    pending = list(ast.iter_child_nodes(scope))
    while pending:
        node = pending.pop()
        found.append(node)
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            pending.extend(ast.iter_child_nodes(node))
    return found


def _violations(source: str) -> list[int]:
    tree = ast.parse(source)
    scopes = [node for node in ast.walk(tree) if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef))]
    nodes = [(scope, _own_nodes(scope)) for scope in scopes]
    local = {scope.name for scope in scopes if not isinstance(scope, ast.Module)}
    names: dict[ast.AST, set[str]] = {scope: set() for scope in scopes}
    functions: set[str] = set()
    changed = True
    while changed:
        changed = False
        for scope, own in nodes:
            for node in own:
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    assigned = {target.id for target in targets if isinstance(target, ast.Name)}
                    if assigned - names[scope] and _is_file_time(node.value, names[scope], functions, local):
                        names[scope] |= assigned
                        changed = True
                elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                    looped = {child.id for child in ast.walk(node.target) if isinstance(child, ast.Name)}
                    if (
                        isinstance(node.target, ast.Name)
                        and looped - names[scope]
                        and _is_file_time(node.iter, names[scope], functions, local)
                    ):
                        names[scope] |= looped
                        changed = True
                elif (
                    isinstance(node, ast.Return)
                    and not isinstance(scope, ast.Module)
                    and scope.name not in functions
                    and _is_file_time(node.value, names[scope], functions, local)
                ):
                    functions.add(scope.name)
                    changed = True
    found: set[int] = set()
    for scope, own in nodes:
        for node in own:
            if not isinstance(node, ast.Compare):
                continue
            sides = [node.left, *node.comparators]
            for left, operator, right in zip(sides, node.ops, sides[1:], strict=False):
                times = [_is_file_time(side, names[scope], functions, local) for side in (left, right)]
                if isinstance(operator, _ORDERINGS) and times[0] != times[1] and not (_is_cutoff(left) or _is_cutoff(right)):
                    found.add(node.lineno)
    return sorted(found)


def _unlisted(relative: str, source: str) -> list[str]:
    lines = source.splitlines()
    return [
        f"{relative}:{number}: {lines[number - 1].strip()}"
        for number in _violations(source)
        if not any(path == relative and word in lines[number - 1] for path, word, _reason in _ALLOWED)
    ]


@pytest.mark.cpu_limit(6.0, reason="追跡本体Python全量から、更新時刻を扱うファイルを選んで構文を解析する")
def test_file_times_are_compared_through_the_shared_judgment() -> None:
    violations = []
    for path in scan_files(__file__):
        source = path.read_text(encoding="utf-8-sig")
        if any(name in source for name in ("st_mtime", "st_ctime", "getmtime", "getctime")):
            violations.extend(_unlisted(path.relative_to(_ROOT).as_posix(), source))
    assert not violations, (
        "更新時刻が1秒刻みの場所で同じ秒の変更を見落とすため、実時刻や開始時刻との比較は`_common/file_times.py`を通す"
        "（1秒の差が結果を変えない保持期限は、期限の変数を`cutoff`とするか、理由を付けて`_ALLOWED`へ足す）:\n"
        + "\n".join(violations)
    )


@pytest.mark.parametrize(
    "source",
    [
        "if stat.st_mtime <= previous['at']:\n    pass",
        "found = stat.st_mtime < math.floor(written_since)",
        "trusted = started_ns - st.st_mtime_ns >= 2_000_000_000",
        "stamp = path.stat().st_mtime\nif stamp > started:\n    pass",
        "fresh = os.path.getmtime(path) > process.create_time()",
        "def latest(root):\n"
        "    value = 0\n"
        "    for path in root:\n"
        "        value = max(value, path.stat().st_mtime_ns, path.stat().st_ctime_ns)\n"
        "    return value\n"
        "def reusable(root, started):\n"
        "    changed = latest(root)\n"
        "    return started > changed",
        "def stamps(files):\n"
        "    return tuple((file.stat().st_mtime_ns, file.stat().st_size) for file in files)\n"
        "def settled(files, read_at):\n"
        "    stamp = stamps(files)\n"
        "    return all(read_at - file[0] > 50_000_000 for file in stamp)",
    ],
)
def test_direct_comparisons_are_detected(source: str) -> None:
    assert _violations(source)


@pytest.mark.parametrize(
    "source",
    [
        "same = saved == (stat.st_mtime_ns, stat.st_size)",
        "newer = source.stat().st_mtime > target.stat().st_mtime",
        "expired = path.stat().st_mtime < cutoff",
        "changed = file_times.maybe_written_after(path.stat(), started)",
    ],
)
def test_other_uses_are_accepted(source: str) -> None:
    assert not _violations(source)
