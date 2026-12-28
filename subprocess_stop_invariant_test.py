import ast
import pathlib
import unicodedata
from collections import deque

import pytest

from scripts.verification_scan_rules import scan_files

_ALLOWED: dict[tuple[str, str], str] = {
    (
        "agent-toolkit/agent_toolkit/_agents_server/service_prune.py",
        "_signal",
    ): "子ではない旧世代の管理サービスを、世代索引のロックの内側でPIDと起動時刻を確かめて止める（子を持つ世代は止めない）",
    (
        "agent-toolkit/agent_toolkit/_agents_server/service_prune.py",
        "_end_acceptor",
    ): "子ではない古い管理サービスへ、PIDと起動時刻を確かめて終了を1回求める（担当の終わりは管理サービス自身が待つ）",
    (
        "agent-toolkit/agent_toolkit/_agents_server/steward.py",
        "replace_older",
    ): "子ではない古いバージョンの常駐だけに終了を求める。それが始めた担当は子孫でも動かし続ける",
    (
        "agent-toolkit/agent_toolkit/_agents_server/mcp_door.py",
        "run",
    ): "標準ライブラリだけの中継が、担当を子に持たないツールのプロセスを止め、Popenの終了待機で回収する",
    (
        "agent-toolkit/agent_toolkit/_agents_server/launch_runtime.py",
        "_stop_server_process",
    ): "stdlibだけのブートストラップで、独立セッションとして起動した子のプロセスグループを有限時間で回収する",
    (
        "agent-toolkit/agent_toolkit/_agents_server/runner_requests.py",
        "_interrupt",
    ): "プロセスでなく担当のターンを中断するmanagerの操作で、CLIの停止はバックエンドが共通関数で行う",
    (
        "agent-toolkit/agent_toolkit/_agents_server/runner_requests.py",
        "_give_way",
    ): "プロセスでなく担当のターンを中断するmanagerの操作で、CLIの停止はバックエンドが共通関数で行う",
    ("agent-toolkit/agent_toolkit/_common/process_tree.py", "reclaim_processes"): "子孫回収の共通実装",
    ("agent-toolkit/agent_toolkit/_common/process_tree.py", "_stop_owned_tree"): "生成を止めてから子孫を回収する共通実装",
    (
        "agent-toolkit/agent_toolkit/_common/process_tree.py",
        "terminate_gracefully",
    ): "生成を止めてから子孫を回収する共通実装",
    ("agent-toolkit/agent_toolkit/_common/process_tree.py", "kill_all"): "生成を止めてから子孫を回収する共通実装",
    (
        "agent-toolkit/agent_toolkit/_common/process_tree.py",
        "stop",
    ): "取消・時間切れの子のプロセスグループ（WindowsはJob）の所属を回収する共通実装",
    ("agent-toolkit/agent_toolkit/_common/process_tree.py", "process_scope"): "停止処理の例外時にも所有Popenを回収する共通実装",
    (
        "agent-toolkit/agent_toolkit/_common/process_tree.py",
        "stop_owned_process",
    ): "ゾンビ表示の所有Popenも強制終了して回収する共通実装",
    (
        "agent-toolkit/agent_toolkit/_common/process_tree.py",
        "_reap_owned_child",
    ): "ゾンビ表示の所有Popenも強制終了して回収する共通実装",
    (
        "agent-toolkit/agent_toolkit/_common/process_tree.py",
        "reclaim_unreaped",
    ): "回収待ちの直接の子をゾンビ表示でも強制終了し、PID世代の消滅を待つ共通実装",
    (
        "agent-toolkit/agent_toolkit/_common/process_tree.py",
        "_killed_in_kernel",
    ): "カーネル内の待ちで残る対象へ、強制終了を送れることを確かめる共通実装",
    (
        "scripts/check_update_dotfiles_upgrade.py",
        "stop_selected_services",
    ): "独立起動した検証用管理サービスを検証ルートとプロセスの世代で特定してから有限時間で停止する",
    (
        "agent-toolkit/agent_toolkit/_agents_server/agent_operations.py",
        "kill",
    ): "要求の会話を所有するManagerの公開停止APIへの委譲",
    (
        "agent-toolkit/agent_toolkit/_agents_server/cli_turn.py",
        "_terminate_process",
    ): "共通の停止処理で子孫を回収した後、asyncioの子の終了状態を上限付きで回収する",
    (
        "agent-toolkit/agent_toolkit/_agents_server/codex_rpc.py",
        "_close",
    ): "共通の停止処理で子孫を回収した後、App Serverの終了状態を上限付きで回収する",
    (
        "agent-toolkit/agent_toolkit/_common/codex_models.py",
        "with_app_server",
    ): "共通の停止処理で子孫を回収した後、asyncioの子の終了状態を上限付きで回収する",
    (
        "agent-toolkit/agent_toolkit/_agents_server/launch_requests_preflight.py",
        "_run_preflight_command",
    ): "固定のuv --version照会",
    (
        "agent-toolkit/agent_toolkit/_atk/agents_exit_session.py",
        "request_termination",
    ): "登録済み所有セッションへの終了要求であり起動した子の打ち切りではない",
    ("agent-toolkit/agent_toolkit/_atk/ssh/remote.py", "_terminate"): "ローカルのsshだけを停止し、リモートはEOFで終了する",
    (
        "agent-toolkit/agent_toolkit/_atk/ssh/remote.py",
        "stop_resident_helper",
    ): "ローカルのsshだけを停止し、リモートはEOFで終了する",
    (
        "agent-toolkit/agent_toolkit/_atk/ssh/ssh_mux.py",
        "communicate",
    ): "OSのプロセスではなく集約したSSH接続の論理チャネルを止める合図で、接続先の多重化サーバーが子孫ごと停止する",
    ("agent-toolkit/agent_toolkit/_common/claude_connection.py", "subscription_available"): "claude auth statusの単発照会",
    ("agent-toolkit/agent_toolkit/_common/wait_schedule.py", "_has_valid_subscription_status"): "claude auth statusの単発照会",
    ("agent-toolkit/agent_toolkit/_common/json_command.py", "run"): "gh・glabのAPI読取",
    ("agent-toolkit/agent_toolkit/_git/command.py", "run"): "ローカルgit操作",
    (
        "agent-toolkit/skills/atk-mode/scripts/multi_turn_trials.py",
        "_grade",
    ): "固定の採点スクリプトで、提出コードが起動する子の残存は許容する",
    (
        "agent-toolkit/skills/atk-mode/fixtures/multi-turn/goal_discovery/private/grade.py",
        "_report",
    ): "隔離Pythonで提出CLIを採点する固定課題で、外側の採点と同じく提出コードの子の残存は許容する",
    ("libexec/update_dotfiles_process.py", "kill_process_tree"): "停止前に列挙して子孫も回収する既存実装",
    (
        "libexec/update_dotfiles_job.py",
        "_stop_tree",
    ): "uv外のstdlib専用ワーカーで、taskkillまたはpsで子孫を列挙・停止し、subreaperの終了状態も回収する",
    (
        "libexec/update_dotfiles.py",
        "_run_codex_daemon_command",
    ): "管理デーモンの起動・停止要求。デーモンは呼出元と独立した寿命を持つ",
    (
        "libexec/sshr_background.py",
        "_terminate_owned",
    ): "stdlib専用のsshrが、自分で起動した監視（TERMでsshも止める）かsshを止め、Popenの終了待機で回収する（ProxyCommandの子は接続の切断で終わる）",
    ("pytools/_internal/setup_media_remote.py", "_stop_running"): "実行ファイルで特定した常駐プロセスの停止",
    ("pytools/_internal/systemd_user_unit.py", "setup"): "固定のsystemd-catへ文字列を送る単一プロセス",
    ("pytools/releaser.py", "_run_gh_json_read"): "ghのAPI読取",
}


_WINDOWS_JOB_SOURCE = pathlib.Path("agent-toolkit/agent_toolkit/_common/windows_job.py")

_WINDOWS_OWNED_START_STOPS = frozenset({"job.terminate", "process.kill"})


def _is_owned_start_cleanup(node: ast.Call, owner: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    if not isinstance(owner, ast.FunctionDef) or not isinstance(parents[owner], ast.Module):
        return False

    stores = [child.id for child in ast.walk(owner) if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)]
    if "job" in stores or stores.count("process") != 1:
        return False
    if not any(
        isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and ast.unparse(statement.targets[0]) == "process"
        and isinstance(statement.value, ast.Call)
        and ast.unparse(statement.value.func) == "subprocess.Popen"
        for statement in owner.body
    ):
        return False
    ancestor = parents[node]
    while ancestor is not owner:
        if isinstance(ancestor, ast.ExceptHandler):
            attempt = parents[ancestor]
            if isinstance(attempt, ast.Try) and any(
                isinstance(child, ast.Call)
                and ast.unparse(child.func) == "job.assign_suspended"
                and len(child.args) == 2
                and ast.unparse(child.args[1]) == "process.pid"
                for statement in attempt.body
                for child in ast.walk(statement)
            ):
                return True
        ancestor = parents[ancestor]
    return False


def _violations(path: pathlib.Path, source: str) -> list[str]:
    normalized_source = unicodedata.normalize("NFKC", source)
    if not (
        ("subprocess" in normalized_source and "timeout" in normalized_source)
        or ".kill" in normalized_source
        or ".terminate" in normalized_source
    ):
        return []
    tree = ast.parse(source, filename=str(path))
    parents: dict[ast.AST, ast.AST] = {}
    modules = {"subprocess"}
    imports: set[str] = set()
    calls = []
    pending: deque[ast.AST] = deque([tree])
    while pending:
        node = pending.popleft()
        for child in ast.iter_child_nodes(node):
            parents[child] = node
            pending.append(child)
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == "subprocess")
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            imports.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.Call):
            calls.append(node)
    failures = []
    for node in calls:
        function = node.func
        subprocess_call = (
            isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name) and function.value.id in modules
        ) or (isinstance(function, ast.Name) and function.id in imports)
        timeout = subprocess_call and any(keyword.arg == "timeout" for keyword in node.keywords)
        stop = (
            isinstance(function, ast.Attribute)
            and function.attr in {"kill", "terminate"}
            and ast.unparse(function.value) not in {"os", "_MANAGER"}
        )
        if not (timeout or stop):
            continue
        owner = parents.get(node)
        while owner is not None and not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = parents.get(owner)
        name = owner.name if owner is not None else "<module>"
        call = ast.unparse(function)
        if (path.as_posix(), name) in _ALLOWED:
            continue
        if (
            path == _WINDOWS_JOB_SOURCE
            and name == "start_owned_process"
            and call in _WINDOWS_OWNED_START_STOPS
            and owner is not None
            and _is_owned_start_cleanup(node, owner, parents)
        ):
            continue
        failures.append(f"{path}:{node.lineno}: {name}: {call}")
    return failures


@pytest.mark.cpu_limit(
    8.0, reason="全追跡製品PythonのASTで子孫回収を迂回する停止処理を検出する全量走査が必要（Linux CI CPU3.606秒）"
)
def test_timeouts_and_kills_use_process_tree_helpers():
    root = pathlib.Path(__file__).resolve().parent
    paths = scan_files(__file__)
    assert paths
    failures = [
        violation for path in paths for violation in _violations(path.relative_to(root), path.read_text(encoding="utf-8"))
    ]
    assert not failures, "共通関数を経由しない停止・時間上限:\n" + "\n".join(failures)


def test_bootstrap_stop_exception_is_limited_to_its_owned_helper():
    source = "def _stop_server_process(process):\n    process.kill()\n"
    assert not _violations(pathlib.Path("agent-toolkit/agent_toolkit/_agents_server/launch_runtime.py"), source)
    assert _violations(pathlib.Path("agent-toolkit/agent_toolkit/atk.py"), source)
    assert _violations(
        pathlib.Path("agent-toolkit/agent_toolkit/_agents_server/launch_runtime.py"),
        source.replace("_stop_server_process", "main"),
    )


def test_native_update_stop_exception_is_limited_to_tree_owner():
    source = "def _stop_tree(process):\n    process.kill()\n"
    assert not _violations(pathlib.Path("libexec/update_dotfiles_job.py"), source)
    assert _violations(pathlib.Path("libexec/update_dotfiles.py"), source)
    assert _violations(pathlib.Path("libexec/update_dotfiles_job.py"), source.replace("_stop_tree", "_run_command"))


def test_goal_grader_exception_is_limited_to_report():
    path = pathlib.Path("agent-toolkit/skills/atk-mode/fixtures/multi-turn/goal_discovery/private/grade.py")
    source = "def _report(task):\n    subprocess.run([task], timeout=3)\n"
    assert not _violations(path, source)
    assert _violations(path, source.replace("_report", "main"))
    assert _violations(path.with_name("other.py"), source)
    assert _violations(pathlib.Path("agent-toolkit/skills/atk-mode/scripts/multi_turn_trials.py"), source)


def test_windows_owned_start_stop_exception_is_limited_to_its_resources():
    source = (
        "def start_owned_process(job):\n"
        "    process = subprocess.Popen(['child'])\n"
        "    try:\n"
        "        job.assign_suspended(process.handle, process.pid)\n"
        "    except BaseException:\n"
        "        job.terminate()\n"
        "        process.kill()\n"
    )
    assert not _violations(_WINDOWS_JOB_SOURCE, source)
    assert _violations(_WINDOWS_JOB_SOURCE.with_name("other.py"), source)
    assert _violations(_WINDOWS_JOB_SOURCE, source.replace("start_owned_process", "start_independent_process"))
    assert _violations(_WINDOWS_JOB_SOURCE, source.replace("job.terminate", "other_job.terminate"))
    assert _violations(_WINDOWS_JOB_SOURCE, source.replace("process.kill", "other_process.kill"))
    assert _violations(_WINDOWS_JOB_SOURCE, source.replace("job.assign_suspended", "other_job.assign_suspended"))
    assert _violations(_WINDOWS_JOB_SOURCE, source + "    process.kill()\n")
    assert _violations(_WINDOWS_JOB_SOURCE, source.replace("    try:", "    job = other_job\n    try:"))
    assert _violations(_WINDOWS_JOB_SOURCE, source.replace("    try:", "    process = other_process\n    try:"))
    assert _violations(_WINDOWS_JOB_SOURCE, source.replace("subprocess.Popen(['child'])", "other_process"))
    assert _violations(_WINDOWS_JOB_SOURCE, source.replace("process.pid", "other.pid"))
    nested = "def unrelated():\n" + "".join(f"    {line}\n" for line in source.splitlines())
    assert _violations(_WINDOWS_JOB_SOURCE, nested)


_TIMEOUT_HANDLERS = frozenset({"TimeoutExpired", "SubprocessError", "Exception", "BaseException"})


def _handled(handlers: list[ast.ExceptHandler]) -> set[str]:
    names: set[str] = set()
    for handler in handlers:
        if handler.type is None:
            return {"BaseException"}
        kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        names.update(ast.unparse(kind).rpartition(".")[2] for kind in kinds)
    return names


def _uncaught_timeouts(path: pathlib.Path, source: str) -> list[str]:
    """名前の定数で受ける節は、中身を読めないため対象にしない。 pyfltr: allow-comment(判断の理由)"""
    if "subprocess" not in source or "timeout" not in source:
        return []
    failures: list[str] = []

    def visit(node: ast.AST, *, os_error_only: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            os_error_only = False
        if isinstance(node, ast.Try):
            names = _handled(node.handlers)
            inner = os_error_only or "OSError" in names
            if names & _TIMEOUT_HANDLERS or any(name.strip("_*").isupper() for name in names):
                inner = False
            for child in node.body:
                visit(child, os_error_only=inner)
            for child in [*node.handlers, *node.orelse, *node.finalbody]:
                visit(child, os_error_only=os_error_only)
            return
        if os_error_only and isinstance(node, ast.Call) and any(keyword.arg == "timeout" for keyword in node.keywords):
            call = ast.unparse(node.func)
            if call.startswith("subprocess.") or call.endswith(".communicate"):
                failures.append(f"{path}:{node.lineno}: {call}")
        for child in ast.iter_child_nodes(node):
            visit(child, os_error_only=os_error_only)

    visit(ast.parse(source, filename=str(path)), os_error_only=False)
    return failures


@pytest.mark.cpu_limit(8.0, reason="全追跡製品Pythonの構文木から時間切れの受け漏れを調べる全量走査が必要")
def test_direct_subprocess_timeouts_are_not_left_to_os_error_handlers() -> None:
    root = pathlib.Path(__file__).resolve().parent
    failures = [
        item for path in scan_files(__file__) for item in _uncaught_timeouts(path.relative_to(root), path.read_text("utf-8"))
    ]
    assert not failures, (
        "`subprocess.TimeoutExpired`は`OSError`ではないため、`except OSError`から抜ける。"
        "`process_tree.run_with_timeout`か`_git.command.run`を使うか、`subprocess.TimeoutExpired`も受ける:\n"
        + "\n".join(failures)
    )


def test_uncaught_timeout_check_reads_the_enclosing_handlers() -> None:
    path = pathlib.Path("tool.py")
    source = "import subprocess\ntry:\n    subprocess.run(['a'], timeout=1)\nexcept OSError:\n    pass\n"
    assert _uncaught_timeouts(path, source)
    assert _uncaught_timeouts(path, source.replace("OSError", "(OSError, ValueError)"))
    assert not _uncaught_timeouts(path, source.replace("OSError", "(OSError, subprocess.TimeoutExpired)"))
    assert not _uncaught_timeouts(path, source.replace("OSError", "ValueError"))
    assert not _uncaught_timeouts(path, source.replace("subprocess.run", "process_tree.run_with_timeout"))
