import ast
import collections
import dataclasses
import itertools
import pathlib
import unicodedata
from collections import deque
from collections.abc import Iterable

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
        "scripts/check_plugin_version.py",
        "_stop_process_group",
    ): "stdlibだけで動くCIスクリプトで、独立セッションとして起動したgit fetchのプロセスグループを子孫ごと有限時間で回収する",
    (
        "scripts/check_plugin_version.py",
        "_run_git_fetch",
    ): "stdlibだけで動くCIスクリプトで、独立セッションのgit fetchを時間上限付きで実行し、超過時は_stop_process_groupで子孫ごと回収する",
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


_GIT_RUN = "agent_toolkit._git.command.run"
_GIT_FAILURES = _TIMEOUT_HANDLERS | {"CommandTimeoutError", "OSError"}
_EMPTY_ON_GIT_FAILURE: dict[tuple[str, str], str] = {
    (
        "agent-toolkit/agent_toolkit/_agents_server/codex_start.py",
        "recovered_quota",
    ): "利用枠の回復を確かめられない間は、待ちを続ける",
    (
        "agent-toolkit/agent_toolkit/_agents_server/configured_model.py",
        "has_other_pass1_candidate",
    ): "候補を確かめられない間は、動いている会話を続ける",
    (
        "agent-toolkit/agent_toolkit/_agents_server/handoff_next_action.py",
        "_writing_exhausted",
    ): "案内の文だけに使い、候補が尽きたと断定しない",
    (
        "agent-toolkit/agent_toolkit/_agents_server/progress_evidence_lifecycle.py",
        "publication_common",
    ): "進み具合の表示だけに使う",
    (
        "agent-toolkit/agent_toolkit/_atk/config_approvals.py",
        "approved_by",
    ): "承認を確かめられない操作を許可しない",
    (
        "agent-toolkit/agent_toolkit/_atk/config_approvals.py",
        "consume",
    ): "承認を消費できない操作を許可しない",
    (
        "agent-toolkit/agent_toolkit/_atk/config_local_migration.py",
        "migrate",
    ): "設定の移行を見送り、次のコマンドでやり直す",
    (
        "agent-toolkit/agent_toolkit/_atk/config_resolution.py",
        "_legacy_stage_candidates",
    ): "旧形式の値を使わず、今の設定の読み取りが失敗を伝える",
    (
        "agent-toolkit/agent_toolkit/_atk/config_screen.py",
        "_payg_display",
    ): "鍵の有無の表示だけに使う",
    (
        "agent-toolkit/agent_toolkit/_atk/config_screen.py",
        "_shared_settings_identity",
    ): "ホスト間の共有設定をまとめず、別々に示す",
    (
        "agent-toolkit/agent_toolkit/_atk/config_settings.py",
        "repository_choices",
    ): "選択肢の表示だけに使う",
    (
        "agent-toolkit/agent_toolkit/_atk/config_settings.py",
        "saved_private_terms",
    ): "語を読めない時は、公開の検査が未検査として伝える",
    (
        "agent-toolkit/agent_toolkit/_atk/config_shared_migration.py",
        "_sync",
    ): "オフラインを許す移行だけが、共有先へ未達と記録して続ける",
    (
        "agent-toolkit/agent_toolkit/_atk/git_sync_diagnostics.py",
        "_joins_unrelated_histories",
    ): "リベース中の案内の選択だけに使う",
    (
        "agent-toolkit/agent_toolkit/_atk/lane_create.py",
        "_placed_without_worktree",
    ): "レーンの番号を戻さず、登録を残して回復を案内する",
    (
        "agent-toolkit/agent_toolkit/_atk/lane_merge_queue.py",
        "_shown_commit",
    ): "失敗の文に添えるコミットの表示だけに使う",
    (
        "agent-toolkit/agent_toolkit/_atk/loop/message_box.py",
        "post",
    ): "保存した伝言を未送信と示し、送り直しによる重複を防ぐ",
    (
        "agent-toolkit/agent_toolkit/_atk/loop/periodic_commands.py",
        "_published_elsewhere",
    ): "公開担当を決められない時は、更新を見送らずに行う",
    (
        "agent-toolkit/agent_toolkit/_atk/loop/release_items.py",
        "collect",
    ): "None（確認不能）と空の一覧を、表示する側が分ける",
    (
        "agent-toolkit/agent_toolkit/_atk/loop/replied_wis.py",
        "find",
    ): "返事がないものとして、答えのない発話を残さない",
    (
        "agent-toolkit/agent_toolkit/_atk/loop/repository_counts.py",
        "repositories",
    ): "失敗をログへ残し、None（確認不能）として示す",
    (
        "agent-toolkit/agent_toolkit/_atk/loop/snapshot.py",
        "scan_queue",
    ): "None（確認不能）として示す",
    (
        "agent-toolkit/agent_toolkit/_atk/loop/snapshot_lanes.py",
        "_stage",
    ): "1件のレーンの段階を不明とし、ほかのレーンを示す",
    (
        "agent-toolkit/agent_toolkit/_atk/loop/scheduled_release.py",
        "last_cutoff",
    ): "締切を伝えた記録を進めないため、スーパーバイザーが次の周回で聞き直す",
    (
        "agent-toolkit/agent_toolkit/_atk/loop/supervisor_payg.py",
        "available",
    ): "確かめられない従量課金を使わない",
    (
        "agent-toolkit/agent_toolkit/_atk/loop/supervisor_wakes.py",
        "_cutoff_line",
    ): "対象を分けられない時は、分けない案内で全リポジトリの判断を求める",
    (
        "agent-toolkit/agent_toolkit/_atk/loop/throughput.py",
        "_git_read",
    ): "None（確認不能）として、処理量の表示を見送る",
    (
        "agent-toolkit/agent_toolkit/_atk/loop/throughput.py",
        "read_history",
    ): "None（確認不能）として、処理量の表示を見送る",
    (
        "agent-toolkit/agent_toolkit/_atk/loop_state/drain.py",
        "published_here",
    ): "公開担当の案内の表示だけに使う",
    (
        "agent-toolkit/agent_toolkit/_atk/loop_state/publication_scope.py",
        "release_due_here",
    ): "便の判定を見送り、次の点検で確かめ直す",
    (
        "agent-toolkit/agent_toolkit/_atk/review_quality_sources.py",
        "candidates",
    ): "取得できなかったことを欠けの一覧へ書き、確認済みの位置を進めない",
    (
        "agent-toolkit/agent_toolkit/_atk/run_command.py",
        "capture",
    ): "作業ツリーの状態を取得できないと警告する",
    (
        "agent-toolkit/agent_toolkit/_atk/run_skill_batch_evidence.py",
        "plugin_source",
    ): "診断に添える配布元を、特定できないと示す",
    (
        "agent-toolkit/agent_toolkit/_atk/run_skill_batch_failures.py",
        "save_failure_report",
    ): "失敗をログへ残し、次回の起動で保存し直す",
    (
        "agent-toolkit/agent_toolkit/_atk/run_skill_weekly_result.py",
        "_committed",
    ): "結果を保存済みとみなさず、やり直しを案内する",
    (
        "agent-toolkit/agent_toolkit/_atk/serve/usage_routes.py",
        "_gemini_key_configured",
    ): "鍵の有無の表示だけに使う",
    (
        "agent-toolkit/agent_toolkit/_atk/serve/usage_routes.py",
        "_payg_remote_hosts",
    ): "None（確認不能）として示す",
    (
        "agent-toolkit/agent_toolkit/_atk/service_versions.py",
        "startup_revision",
    ): "起動したコミットを不明とし、一致とは示さない",
    (
        "agent-toolkit/agent_toolkit/_atk/service_versions.py",
        "_origin_tracking_ref",
    ): "公開先を不明とし、一致とは示さない",
    (
        "agent-toolkit/agent_toolkit/_atk/service_versions.py",
        "latest_publication",
    ): "公開先を不明とし、一致とは示さない",
    (
        "agent-toolkit/agent_toolkit/_atk/service_versions.py",
        "revision_version",
    ): "バージョンを不明と示す",
    (
        "agent-toolkit/agent_toolkit/_atk/service_versions.py",
        "_unfetched",
    ): "未取得と断定せず、比較の結果を不明のままにする",
    (
        "agent-toolkit/agent_toolkit/_atk/service_versions.py",
        "comparison_checkout",
    ): "比較する作業ツリーがないとして、比較の表示を見送る",
    (
        "agent-toolkit/agent_toolkit/_atk/service_versions.py",
        "_checkout_status",
    ): "None（確認不能）として、一致とは示さない",
    (
        "agent-toolkit/agent_toolkit/_atk/wait_ci_forge.py",
        "matches_local_push_target",
    ): "一致を確認できないとして、記録の作成を断る",
    (
        "agent-toolkit/agent_toolkit/_atk/wait_ci_forge.py",
        "resolve_sha",
    ): "コミットを解決できないとして、待機を始めずに失敗する",
    (
        "agent-toolkit/agent_toolkit/_atk/wi/background_sync.py",
        "schedule_if_stale",
    ): "裏の取得を見送り、次の表示でやり直す",
    (
        "agent-toolkit/agent_toolkit/_atk/wi/background_sync.py",
        "warn_if_unhealthy",
    ): "警告に添える直し方の選択だけに使う",
    (
        "agent-toolkit/agent_toolkit/_atk/wi/merge_verification.py",
        "_github_workflows",
    ): "None（確認不能）として、検証済みとは扱わない",
    (
        "agent-toolkit/agent_toolkit/_atk/wi/operation_permissions.py",
        "_call",
    ): "操作の対象を確かめられない拒否を、承認の候補にしない",
    (
        "agent-toolkit/agent_toolkit/_atk/wi/operation_permissions.py",
        "permission_status",
    ): "`complete`の偽で、照会が終わっていないことを伝える",
    (
        "agent-toolkit/agent_toolkit/_atk/wi/process_loop_alerts.py",
        "cmd_check_alerts",
    ): "作業ツリーを確認できないと、対象ごとに失敗を示す",
    (
        "agent-toolkit/agent_toolkit/_atk/wi/provisional.py",
        "orchestrator_notice",
    ): "通知を見送り、次のターンで読み直す",
    (
        "agent-toolkit/agent_toolkit/_atk/wi/readiness.py",
        "_worktrees",
    ): "確認のWIが候補から消えないよう、公開の待ちがないものとして扱う",
    (
        "agent-toolkit/agent_toolkit/_atk/wi/sync.py",
        "_claim_delivered",
    ): "拒否された着手を取り消し、着手できなかったと伝える",
    (
        "agent-toolkit/agent_toolkit/_git/public_destination.py",
        "default_repo",
    ): "公開先を不明として扱う",
    (
        "agent-toolkit/agent_toolkit/_git/stale_lock.py",
        "resolve_target",
    ): "ロックを消さずに残し、元の失敗を伝える",
    (
        "agent-toolkit/agent_toolkit/_hooks/pretooluse/shell_checks_git.py",
        "_has_single_worktree",
    ): "作業ツリーが複数あるものとして、退避の警告を残す",
    (
        "agent-toolkit/agent_toolkit/_hooks/pretooluse/shell_checks_git.py",
        "_duplicate_subject",
    ): "同じ件名の注意だけを見送る",
    (
        "agent-toolkit/agent_toolkit/_hooks/process_wi_notifications.py",
        "build_notice",
    ): "通知済みの位置を進めず、次のターンで読み直す",
    (
        "agent-toolkit/agent_toolkit/_hooks/provisional.py",
        "changes",
    ): "停止中と記録済みの間だけ重ねて知らせず、次のターンで読み直す",
    (
        "agent-toolkit/agent_toolkit/_hooks/repository_protection.py",
        "start_notice",
    ): "検証OSの案内だけを見送る（編集の可否は先に決まっている）",
    (
        "agent-toolkit/skills/atk-mode/scripts/run_commit.py",
        "main",
    ): "外側の実行枠を省かずに待つ",
    (
        "agent-toolkit/skills/atk-mode/scripts/session_review_prepare.py",
        "_reference_document",
    ): "振り返りの固有資料を添えない",
    (
        "pytools/_internal/setup_atk_serve.py",
        "_serve_address",
    ): "待ち受け先の表示だけに使う",
    (
        "scripts/_pyfltr_precommit_static.py",
        "static_inputs",
    ): "前の静的チェックの記録を使い回さず、実行し直す",
}


@dataclasses.dataclass
class _GitCalls:
    """呼び出しごとに、時間切れを最初に受けて外へ出さない節を持つ（なければNone）。 pyfltr: allow-comment(判断の理由)"""

    path: str
    tree: ast.Module
    calls: list[tuple[str, ast.Try | None, ast.ExceptHandler | None]] = dataclasses.field(default_factory=list)


def _git_module(path: pathlib.PurePath) -> str:
    parts = path.with_suffix("").parts
    return ".".join(parts[1:] if parts[:2] == ("agent-toolkit", "agent_toolkit") else parts).removesuffix(".__init__")


def _dotted(node: ast.expr) -> str:
    match node:
        case ast.Name():
            return node.id
        case ast.Attribute() if parent := _dotted(node.value):
            return f"{parent}.{node.attr}"
    return ""


class _GitCallReader(ast.NodeVisitor):
    def __init__(self, path: pathlib.PurePath, tree: ast.Module) -> None:
        self.module = _git_module(path)
        self.path = path.as_posix()
        self.tree = tree
        self.scopes: list[tuple[str, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef]] = []
        self.owner = ""
        self.catchers: list[tuple[ast.Try, ast.ExceptHandler]] = []
        self.functions: dict[str, _GitCalls] = {}
        self.names: dict[str, str] = {}
        self.visit(tree)

    def _qualified(self) -> str:
        return ".".join([self.module, *(name for name, _ in self.scopes)])

    def _resolve(self, name: str, depth: int) -> list[str]:
        head, dot, rest = name.partition(".")
        if head in {"self", "cls"} and self.owner:
            return [f"{self.owner}.{rest}"]
        for outer in reversed(range(depth)):
            scope = self.scopes[outer][1]
            if isinstance(scope, ast.ClassDef):
                continue
            arguments = [*scope.args.posonlyargs, *scope.args.args]
            positional = zip(reversed(arguments), reversed(scope.args.defaults), strict=False)
            keywords = zip(scope.args.kwonlyargs, scope.args.kw_defaults, strict=True)
            for argument, value in itertools.chain(positional, keywords):
                if argument.arg == head and value is not None and (default := _dotted(value)):
                    return self._resolve(default + dot + rest, outer)
        if head in self.names:
            return [self.names[head] + dot + rest]
        return [".".join([self.module, *(item for item, _ in self.scopes[:outer]), name]) for outer in range(depth + 1)]

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.names[alias.asname or alias.name.partition(".")[0]] = (
                alias.name if alias.asname else alias.name.partition(".")[0]
            )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            self.names[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        outer = self.owner
        self.scopes.append((node.name, node))
        self.owner = self._qualified()
        self.generic_visit(node)
        self.scopes.pop()
        self.owner = outer

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scopes.append((node.name, node))
        self.functions[self._qualified()] = _GitCalls(self.path, self.tree)
        catchers, self.catchers = self.catchers, []
        for child in node.body:
            self.visit(child)
        self.catchers = catchers
        self.scopes.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)

    def visit_Try(self, node: ast.Try) -> None:
        handler = next(
            (
                item
                for item in node.handlers
                if any(name in _GIT_FAILURES or name.strip("_*").isupper() for name in _handled([item]))
            ),
            None,
        )
        caught = handler is not None and not any(
            isinstance(item, ast.Raise) for part in handler.body for item in ast.walk(part)
        )
        if handler is not None and caught:
            self.catchers.append((node, handler))
        for child in node.body:
            self.visit(child)
        if caught:
            self.catchers.pop()
        for child in [*node.handlers, *node.orelse, *node.finalbody]:
            self.visit(child)

    def visit_Call(self, node: ast.Call) -> None:
        self.generic_visit(node)
        if (calls := self.functions.get(self._qualified())) is None:
            return
        attempt, handler = self.catchers[-1] if self.catchers else (None, None)
        direct = any(
            isinstance(item, ast.List) and item.elts and isinstance(item.elts[0], ast.Constant) and item.elts[0].value == "git"
            for item in node.args
        )
        name = _dotted(node.func)
        called = [_GIT_RUN] if direct else self._resolve(name, len(self.scopes)) if name else []
        calls.calls.extend((name, attempt, handler) for name in called)


def _is_empty(value: ast.expr | None) -> bool:
    match value:
        case None:
            return True
        case ast.Constant():
            return not value.value
        case ast.Tuple() | ast.List() | ast.Set():
            return all(map(_is_empty, value.elts))
        case ast.Dict():
            return not value.keys
        case ast.Call(func=ast.Name(id="set" | "dict" | "list" | "tuple" | "frozenset")):
            return not value.args
    return False


def _returns_empty_after(tree: ast.Module, attempt: ast.Try) -> bool:
    for node in ast.walk(tree):
        for _, block in ast.iter_fields(node):
            if isinstance(block, list) and attempt in block:
                after = block[block.index(attempt) + 1 :][:1]
                return bool(after) and isinstance(after[0], ast.Return) and _is_empty(after[0].value)
    return False


def _hides_failure(tree: ast.Module, attempt: ast.Try, handler: ast.ExceptHandler) -> bool:
    """受けた例外を使う節は、失敗を報告しているとみなす。 pyfltr: allow-comment(判断の理由)"""
    nodes = [item for part in handler.body for item in ast.walk(part)]
    if handler.name is not None and any(isinstance(item, ast.Name) and item.id == handler.name for item in nodes):
        return False
    if any(isinstance(item, (ast.Return, ast.Assign)) and _is_empty(item.value) for item in nodes):
        return True
    return isinstance(handler.body[-1], ast.Pass) and _returns_empty_after(tree, attempt)


def _hidden_git_failures(sources: Iterable[tuple[pathlib.PurePath, str]]) -> list[str]:
    readers = [_GitCallReader(path, ast.parse(source, filename=str(path))) for path, source in sources]
    exported = {f"{reader.module}.{name}": target for reader in readers for name, target in reader.names.items()}
    functions = {name: calls for reader in readers for name, calls in reader.functions.items()}

    def original(name: str) -> str:
        seen: set[str] = set()
        while name not in functions and name in exported and name not in seen:
            seen.add(name)
            name = exported[name]
        return name

    callers: dict[str, set[str]] = collections.defaultdict(set)
    for name, item in functions.items():
        item.calls = [(original(called), attempt, handler) for called, attempt, handler in item.calls]
        for called, attempt, _ in item.calls:
            if attempt is None:
                callers[called].add(name)
    failing = {_GIT_RUN}
    pending = [_GIT_RUN]
    while pending:
        added = callers[pending.pop()] - failing
        failing |= added
        pending.extend(added)
    return sorted(
        {
            f"{item.path}:{handler.lineno}: {name.rpartition('.')[2]}"
            for name, item in functions.items()
            for called, attempt, handler in item.calls
            if called in failing
            and attempt is not None
            and handler is not None
            and (item.path, name.rpartition(".")[2]) not in _EMPTY_ON_GIT_FAILURE
            and _hides_failure(item.tree, attempt, handler)
        }
    )


@pytest.mark.cpu_limit(20.0, reason="全追跡製品Pythonの呼び出しをまたいでGitの失敗の行き先をたどる全量走査が必要")
def test_failed_git_queries_are_not_read_as_empty() -> None:
    root = pathlib.Path(__file__).resolve().parent
    failures = _hidden_git_failures((path.relative_to(root), path.read_text("utf-8")) for path in scan_files(__file__))
    assert not failures, (
        "`git`に聞けなかった（時間切れ・起動の失敗）ことを、空の値かFalseにして返している。"
        "例外を呼び出し元へ伝える。空でも呼び出し元が誤らない箇所だけ、理由を`_EMPTY_ON_GIT_FAILURE`へ書いて除く:\n"
        + "\n".join(failures)
    )


def test_hidden_git_failure_check_follows_calls_between_modules() -> None:
    helper = "from agent_toolkit._git import command\ndef branch(cwd):\n    return command.run(['branch'], cwd)\n"
    shared = "from helper import branch\ndef name(cwd, *, ask=branch):\n    return ask(cwd)\n"
    caller = "import shared\ndef current(cwd):\n    try:\n        return shared.name(cwd)\n    except OSError:\n        return None\n"

    def found(caller: str = caller, helper: str = helper) -> list[str]:
        sources = {"helper.py": helper, "shared.py": shared, "caller.py": caller}
        return _hidden_git_failures((pathlib.PurePath(name), source) for name, source in sources.items())

    assert found() == ["caller.py:5: current"]
    assert found(caller.replace("return None", "pass\n    return False"))
    assert found(caller.replace("return None", "cwd = []\n    return cwd"))
    assert found(
        "def current(cwd):\n    try:\n        subprocess.run(['git', 'log'])\n    except Exception:\n        return ''\n"
    )
    assert not found(caller.replace("return None", "raise"))
    assert not found(
        caller.replace("except OSError:\n        return None", "except OSError as error:\n        return str(error)")
    )
    assert not found(caller.replace("OSError", "ValueError"))
    assert not found(helper="def branch(cwd):\n    return None\n")
