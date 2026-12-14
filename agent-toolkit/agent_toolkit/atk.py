# PYTHON_ARGCOMPLETE_OK

import argparse
import dataclasses
import datetime
import os
import pathlib
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from agent_toolkit._atk.environment import is_agent_environment  # noqa: E402
from agent_toolkit._common import storage_locations

# pylint: disable=wrong-import-position,protected-access
# 使うサブコマンドだけを読み込む。
lazy from agent_toolkit._agents_server import commands as _agents
lazy from agent_toolkit._agents_server import delivery_records as _delivery_records
lazy from agent_toolkit._agents_server import notify as _notify
lazy from agent_toolkit._agents_server import progress_status as _progress_status
lazy from agent_toolkit._agents_server import runtime_version as _agents_runtime_version
lazy from agent_toolkit._agents_server import service_forward as _service_forward
lazy from agent_toolkit._agents_server import service_transport as _service_transport
lazy from agent_toolkit._agents_server import shared_roots as _shared_roots
lazy from agent_toolkit._agents_server import wait_journal as _wait_journal
lazy from agent_toolkit._agents_server import wait_origins as _wait_origins
lazy from agent_toolkit._agents_server.session_listing import serve_agent_listing as _agent_listing  # noqa: E402
lazy from agent_toolkit._atk import agents_exit_session as _agents_exit_session  # noqa: E402
lazy from agent_toolkit._atk import cli_support as _cli_support
lazy from agent_toolkit._atk import config as _config_cmd  # noqa: E402
lazy from agent_toolkit._atk import config_local_migration as _config_local_migration
lazy from agent_toolkit._atk import git_sync as _git_sync
lazy from agent_toolkit._atk import help_text as _atk_help  # noqa: E402
lazy from agent_toolkit._atk import info as _info
lazy from agent_toolkit._atk import lane as _lane
lazy from agent_toolkit._atk import managed_temp as _managed_temp  # noqa: E402  # pylint: disable=ungrouped-imports
lazy from agent_toolkit._atk import operations as _operations
lazy from agent_toolkit._atk import outcome as _outcome  # noqa: E402
lazy from agent_toolkit._atk import output_file as _output_file  # noqa: E402
lazy from agent_toolkit._atk import plans as _plans  # noqa: E402
lazy from agent_toolkit._atk import review_audit as _review_audit  # noqa: E402
lazy from agent_toolkit._atk import review_table_cli as _review_table_cli  # noqa: E402
lazy from agent_toolkit._atk import run_script as _run_script  # noqa: E402
lazy from agent_toolkit._atk import run_skill as _run_skill  # noqa: E402
lazy from agent_toolkit._atk import setup_project as _setup_project  # noqa: E402
lazy from agent_toolkit._atk import trial_worktree as _trial_worktree
lazy from agent_toolkit._atk import usage_refresh as _usage_refresh
lazy from agent_toolkit._atk import user_events_summary as _user_events_summary  # noqa: E402
lazy from agent_toolkit._atk import wait_background as _wait_background
lazy from agent_toolkit._atk import weekly_command as _weekly_cmd
lazy from agent_toolkit._atk import worktree_stash as _worktree_stash  # noqa: E402
lazy from agent_toolkit._atk.loop import children as _loop_children
lazy from agent_toolkit._atk.managed_temp import auto_sweep as _auto_sweep
lazy from agent_toolkit._atk.serve import command as _serve_command
lazy from agent_toolkit._atk.wi import cli as _wi_cli
lazy from agent_toolkit._atk.wi import cli_input as _wi_cli_input
lazy from agent_toolkit._atk.wi import show as _wi_show
lazy from agent_toolkit._common import inherited_venv as _inherited_venv
lazy from agent_toolkit._common import plugin_root_leases as _plugin_root_leases
lazy from agent_toolkit._common import private_notes as _private_notes  # noqa: E402
lazy from agent_toolkit._git import command as _git_command


def _extract_legacy_repo_path(argv: list[str]) -> tuple[list[str], str | None]:
    """`wi add`のサブコマンド名直後のトークンが実在ディレクトリの場合、argparseへ渡す前に取り除く。

    REPO_PATH位置引数廃止後の後方互換のため、argparse解析前の生argvへ適用する。
    サブコマンド名直後という先頭位置に限定して抽出し、後続のオプションは通常解析に委ねる。
    """
    if len(argv) < 2 or (argv[0], argv[1]) != ("wi", "add"):
        return argv, None
    candidate_index = 2
    value_options = {
        "--type",
        "--source",
        "--scope",
        "--question-type",
        "--question-file",
        "--target-repo",
        "--depends-on",
        "--cooldown-until",
        "--cooldown-reason",
        "--body-file",
    }
    while candidate_index < len(argv) and argv[candidate_index].startswith("-"):
        option = argv[candidate_index].split("=", 1)[0]
        if "=" not in argv[candidate_index] and option in value_options:
            candidate_index += 2
        else:
            candidate_index += 1
    if candidate_index >= len(argv):
        return argv, None
    candidate = argv[candidate_index]
    if candidate.startswith("-") or not candidate:
        # 空文字列は`Path("").expanduser()`がカレントディレクトリ（常に実在）へ解決され、
        # 本文としての空メッセージ（UWIの空質問等）を誤ってREPO_PATHと誤認するため除外する。
        return argv, None
    candidate_path = pathlib.Path(candidate).expanduser()
    if not _wi_cli_input.is_existing_dir(candidate_path):
        return argv, None
    new_argv = argv[:candidate_index] + argv[candidate_index + 1 :]
    return new_argv, str(candidate_path)


_PROCESSING_LIST_COMMAND = "wi-processing-lists"


def _ops_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("action", choices=["check"], help="登録先と自ホストの増分ログを点検")


# 関数の参照もlazy importを解決するため、属性へは呼び出し時に触れる。
# pylint: disable=unnecessary-lambda
_PARSER_REGISTRATIONS: tuple[tuple[str, Callable[[argparse.ArgumentParser], None]], ...] = (
    ("ops", _ops_parser),
    ("info", lambda parser: _info.build_parser(parser)),
    ("status", lambda parser: _progress_status.build_parser(parser)),
    ("setup-project", lambda parser: _setup_project.build_parser(parser)),
    ("wi", lambda parser: _wi_cli.build_parser(parser)),
    ("run-script", lambda parser: _run_script.build_parser(parser)),
    ("run-skill", lambda parser: _run_skill.build_parser(parser)),
    (_PROCESSING_LIST_COMMAND, lambda parser: _plans.build_parser(parser)),
    ("serve", lambda parser: _serve_command.build_parser(parser)),
    ("config", lambda parser: _config_cmd.build_parser(parser)),
    ("wait-background", lambda parser: _wait_background.build_parser(parser)),
    ("weekly", lambda parser: _weekly_cmd.build_parser(parser)),
    ("agents", lambda parser: _agents.build_parser(parser)),
    ("agents-exit-session", lambda parser: _agents_exit_session.build_parser(parser)),
    ("lane", lambda parser: _lane.build_parser(parser)),
    ("worktree-stash", lambda parser: _worktree_stash.build_parser(parser, command_dest="worktree_stash_subcommand")),
    ("trial-worktree", lambda parser: _trial_worktree.build_parser(parser)),
)
"""トップレベルのサブコマンドと引数を登録する関数の対応。`review-table`・`review-audit`は自身でサブコマンドを登録する。"""
# pylint: enable=unnecessary-lambda


def _build_parser(command: str | None = None) -> argparse.ArgumentParser:
    parser = _atk_help.create_root_parser(
        "atk",
        description=_atk_help.ROOT_DESCRIPTION,
        epilog=_atk_help.ROOT_EPILOG,
    )
    top = _atk_help.add_subcommands(
        parser,
        dest="command",
        required=False,
        show_help_when_missing=True,
    )
    for name, register in _PARSER_REGISTRATIONS:
        if name == _PROCESSING_LIST_COMMAND:
            subparser = _atk_help.add_command(top, name, aliases=["plans"], **_atk_help.HELP["atk wi-processing-lists"])
        else:
            subparser = _atk_help.add_command(top, name, **_atk_help.HELP[f"atk {name}"])
        if command is None or name == command or (name == _PROCESSING_LIST_COMMAND and command == "plans"):
            register(subparser)
    for name, register in (
        ("review-table", lambda: _review_table_cli.build_parser(top)),
        ("review-audit", lambda: _review_audit.build_parser(top)),
    ):
        if command is None or name == command:
            register()
        else:
            _atk_help.add_command(top, name, **_atk_help.HELP[f"atk {name}"])
    return parser


def format_command_help(command_path: tuple[str, ...]) -> str | None:
    parser = _build_parser()
    for name in command_path:
        choices = next(
            (action.choices for action in parser._actions if isinstance(action, argparse._SubParsersAction)),
            None,
        )
        if choices is None or name not in choices:
            return None
        parser = choices[name]
    return parser.format_help()


def command_option_contract(command_path: tuple[str, ...]) -> tuple[frozenset[str], frozenset[str], tuple[str, ...]] | None:
    parser = _build_parser()
    for name in command_path:
        choices = next(
            (action.choices for action in parser._actions if isinstance(action, argparse._SubParsersAction)),
            None,
        )
        if choices is None or name not in choices:
            return None
        parser = choices[name]
    flags: set[str] = set()
    valued: set[str] = set()
    positionals: list[str] = []
    for action in parser._actions:
        if action.option_strings:
            target = flags if action.nargs == 0 else valued
            target.update(action.option_strings)
        elif not isinstance(action, argparse._SubParsersAction):
            metavar = action.metavar or action.dest.upper()
            positionals.append(" ".join(metavar) if isinstance(metavar, tuple) else str(metavar))
    return frozenset(flags), frozenset(valued), tuple(positionals)


def format_command_contract(command_path: tuple[str, ...]) -> str | None:
    contract = command_option_contract(command_path)
    if contract is None:
        return None
    flags, valued, positionals = contract
    fields = [
        "値なし: " + (", ".join(sorted(flags)) or "なし"),
        "値付き: " + (", ".join(sorted(valued)) or "なし"),
        "位置引数: " + (", ".join(positionals) or "なし"),
    ]
    return " / ".join(fields)


def _is_wi_draft_preview(args: argparse.Namespace) -> bool:
    return args.command == "wi" and args.wi_subcommand in ("add", "edit") and args.dry_run


def _auto_saves_output(args: argparse.Namespace) -> bool:
    """エージェント環境で、長い標準出力を自動退避するサブコマンドかを返す。

    ユーザーが直接呼んだ場合は出力をそのまま表示する。標準出力を逐次書き続ける常駐と追従の起動は、
    終了まで出力を受け取ると経過を表示できなくなるため対象から外す。
    原稿のdry-runは冒頭全文を直接読む契約のため対象から外す。
    """
    if not is_agent_environment() or _is_wi_draft_preview(args):
        return False
    if args.command == "serve":
        return False
    if (
        args.command == "wi"
        and args.wi_subcommand == "process-loop"
        and getattr(args, "process_loop_subcommand", None) == "run"
    ):
        return False
    return not (args.command == "agents" and args.agents_subcommand == "logs" and getattr(args, "follow", False))


def _writes_stdout_directly(args: argparse.Namespace) -> bool:
    """出力が呼び出し元へ届いた後に状態を確定する待機か。標準出力を受け取らずに直接書く。  pyfltr: allow-comment"""
    return args.command == "agents" and args.agents_subcommand == "wait"


@dataclasses.dataclass(frozen=True)
class _OutputAsFile:
    applies: Callable[[argparse.Namespace], bool]
    after_save: Callable[[pathlib.Path, int], None] | None
    reason: str


_OUTPUT_AS_FILE_CALLS = (
    _OutputAsFile(
        applies=lambda args: args.command == "review-audit" and args.review_audit_subcommand == "pending",
        # pendingの保存を使うときに監査moduleを読み込む。
        # pylint: disable-next=unnecessary-lambda
        after_save=lambda path, _remaining: _review_audit.summarize_saved_pending(path),
        reason="監査担当へ生成元のJSONファイルを渡す。保存後は起動判断に必要な件数と取得状態だけを表示する",
    ),
    _OutputAsFile(
        applies=lambda args: (
            args.command == "wi"
            and args.wi_subcommand == "show"
            and not args.summary_only
            and (args.all or len(set(args.filenames)) > 1)
        ),
        after_save=None,
        reason="一括取得の本文を保存し、保存後はユーザー専用の記入欄がある項目の開始行と、記入欄が無い項目の件数を表示する",
    ),
    _OutputAsFile(
        applies=lambda args: (
            args.command == "run-script"
            and args.script_name == "session-review-evidence"
            and "--user-events" in args.script_args
        ),
        after_save=lambda path, remaining: _user_events_summary.summarize_saved_user_events(path, remaining),  # pylint: disable=unnecessary-lambda  # 保存対象だけ読み込む
        reason="逐語引用の出所ファイルとしてWI投入担当へ渡す。保存後は上限内で発話の記録位置と本文の冒頭を表示する",
    ),
)
"""結果をファイルとして消費する呼び出しの一覧。単発の`wi show`と他の証拠照会はその場で読むため、通常の量の判定に従う。"""


def _output_as_file_call(args: argparse.Namespace) -> _OutputAsFile | None:
    if args._help_parser is not None:
        return None
    return next((call for call in _OUTPUT_AS_FILE_CALLS if call.applies(args)), None)


@dataclasses.dataclass(frozen=True)
class _Invocation:
    args: argparse.Namespace
    home: pathlib.Path
    now: datetime.datetime


# parserと同じく、登録時の属性参照による一括読込を避ける。
# pylint: disable=unnecessary-lambda
_EARLY_COMMANDS: dict[str, Callable[[argparse.Namespace], int | None]] = {
    "ops": lambda args: _operations.dispatch(),
    "info": lambda args: _info.dispatch(args),
    "setup-project": lambda args: _setup_project.dispatch(args),
}
"""managed-tempの掃引と`atk wi`の引数の確定より前に実行するサブコマンド。Noneを返すと終了コードを指定せず戻る。"""
# pylint: enable=unnecessary-lambda


def serve_agents_version() -> tuple[bool, str | None]:
    return _agents_runtime_version.observe()


def serve_isolated_agents_version() -> tuple[str, str | None] | None:
    return _agents_runtime_version.observe_isolated()


def serve_agent_listing(include_terminated: bool) -> list[dict[str, Any]]:
    return _agent_listing(include_terminated=include_terminated)


def _notify_owner(body: str) -> bool:
    """turnを続ける担当のレーンの報告も届くよう、即時通知と同じ保存先へ置く。委譲先の外では置かない。  pyfltr: allow-comment"""
    identity = _shared_roots.resolve_status_file_identity(os.environ)
    if identity is None or identity.host_session_id is None:
        return False
    _notify.save_notification(body, identity)
    return True


def _dispatch_wi(invocation: _Invocation) -> int:
    args = invocation.args
    if args.wi_subcommand == "process-loop" and args.process_loop_subcommand == "run":
        # スーパーバイザーが使うagents_serverの起動と待機記録は、両方の層をimportできる起動層で渡す。  # pyfltr: allow-comment
        server = _loop_children.AgentsServer(
            ensure=lambda caller: _service_forward.ensure_service(caller, _loop_children.PLUGIN_ROOT),
            journal=lambda root: _wait_journal.entries(_wait_journal.journal_path(root)),
            delivery=lambda root, session, ident: _delivery_records.DeliveryRecords.under(root, None).receipt(session, ident),
            scope=lambda caller: _service_transport.current_scope(caller, _loop_children.PLUGIN_ROOT),
            backlog=lambda root, writer: _wait_origins.writer_backlog(root, writer),
        )
        with _loop_children.bind_agents_server(server):
            return _wi_cli.dispatch(args, home=invocation.home, now=invocation.now)
    return _wi_cli.dispatch(args, home=invocation.home, now=invocation.now)


_COMMANDS: dict[str, Callable[[_Invocation], int]] = {
    "status": lambda invocation: _progress_status.run(invocation.args, home=invocation.home, now=invocation.now.timestamp()),
    "wait-background": lambda invocation: _wait_background.dispatch(invocation.args),
    "weekly": lambda invocation: _weekly_cmd.dispatch(invocation.args),
    "agents": lambda invocation: _agents.dispatch(invocation.args),
    "agents-exit-session": lambda invocation: _agents_exit_session.dispatch(invocation.args),
    "lane": lambda invocation: _lane.dispatch(invocation.args, notify_owner=_notify_owner),
    "run-script": lambda invocation: _cli_support.run_rejecting_value_error(invocation.args, _run_script.dispatch),
    "run-skill": lambda invocation: _run_skill.dispatch(invocation.args),
    "serve": lambda invocation: _serve_command.dispatch(
        invocation.args,
        home=invocation.home,
        agent_listing=serve_agent_listing,
        agents_version=serve_agents_version,
        isolated_agents_version=serve_isolated_agents_version,
    ),
    "worktree-stash": lambda invocation: _worktree_stash.dispatch(
        invocation.args,
        command_dest="worktree_stash_subcommand",
        private_notes=_private_notes.default_private_notes(invocation.home),
    ),
    "trial-worktree": lambda invocation: _trial_worktree.dispatch(invocation.args),
    "config": lambda invocation: _config_cmd.dispatch(
        invocation.args,
        invocation.home,
        refresh=_usage_refresh.ensure_fresh,
        observe_usage=_usage_refresh.refresh_for_display,
    ),
    _PROCESSING_LIST_COMMAND: lambda invocation: _plans.dispatch_command(invocation.args, home=invocation.home),
    "review-table": lambda invocation: _cli_support.run_rejecting_value_error(invocation.args, _review_table_cli.dispatch),
    "review-audit": lambda invocation: _cli_support.run_rejecting_value_error(invocation.args, _review_audit.dispatch),
    "wi": _dispatch_wi,
}
"""共通の前処理の後に実行するサブコマンドと実行関数の対応。"""


# 設定を読む入口。端末側に残る共通の値を、実行の前に共有設定へ移す。  pyfltr: allow-comment
_SETTINGS_READERS = frozenset({"config", "wi", "serve"})


def main(
    argv: list[str] | None = None,
    *,
    home: pathlib.Path | None = None,
    now: datetime.datetime | None = None,
    _output_capture_active: bool = False,
    _saved_show_fields: list[str] | None = None,
) -> None:
    try:
        _main(argv, home=home, now=now, _output_capture_active=_output_capture_active, _saved_show_fields=_saved_show_fields)
    except storage_locations.UserStorageRefused as error:
        _outcome.report_failure(error.reason, next_action=error.next_action)
        sys.exit(1)


def _main(
    argv: list[str] | None,
    *,
    home: pathlib.Path | None,
    now: datetime.datetime | None,
    _output_capture_active: bool,
    _saved_show_fields: list[str] | None,
) -> None:
    _inherited_venv.strip_inherited_venv(os.environ)
    # Windowsのcp932環境で日本語出力が文字化けする事象を根本回避するためUTF-8を強制する。
    _outcome.force_utf8_stdio()
    raw_argv = argv if argv is not None else sys.argv[1:]
    if not _output_capture_active and "_ARGCOMPLETE" not in os.environ:
        from agent_toolkit._atk.loop import orchestrator_identity  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

        if (rerun_exit := orchestrator_identity.rerun_as_supervisor(raw_argv)) is not None:
            sys.exit(rerun_exit)

    default_operations = {
        ("config", "repos"): "list",
        ("wi",): "list",
        ("plans",): "list",
        (_PROCESSING_LIST_COMMAND,): "list",
        ("agents",): "list",
        ("lane",): "--help",
        ("worktree-stash",): "--help",
        ("trial-worktree",): "--help",
        ("review-table",): "--help",
        ("review-audit",): "--help",
    }
    if default_operation := default_operations.get(tuple(raw_argv)):
        raw_argv = [*raw_argv, default_operation]
    parser = _build_parser(None if "_ARGCOMPLETE" in os.environ else (raw_argv[0] if raw_argv else ""))

    if "_ARGCOMPLETE" in os.environ:
        import argcomplete  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

        argcomplete.autocomplete(parser)
    raw_argv, repo_path_override = _extract_legacy_repo_path(raw_argv)
    if not _output_capture_active and is_agent_environment() and any(flag in raw_argv for flag in ("--help", "-h")):
        with _output_file.auto_save(lambda: _managed_temp.create_output_temp("atk-output")):
            main(argv, home=home, now=now, _output_capture_active=True)
        return
    args = parser.parse_args(raw_argv)
    if args.command == "plans":
        args.command = _PROCESSING_LIST_COMMAND
    args._saved_show_fields = _saved_show_fields
    if _is_wi_draft_preview(args):
        # 原文のCRLFがWindowsのstdoutでCRCRLFへ変わるため、原稿表示では改行変換を止める。
        reconfigure = getattr(sys.stdout, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(newline="")
    if not _output_capture_active and _auto_saves_output(args):
        output_as_file = _output_as_file_call(args)
        after_save = output_as_file.after_save if output_as_file is not None else None
        if args.command == "run-script" and args.script_name == "session-review-evidence":
            flags = {argument.split("=", 1)[0] for argument in args.script_args}
            if flags & {"--grep", "--tool-calls"} and not flags & {"--summary-only", "--fixed-string"}:
                after_save = _user_events_summary.summarize_saved_matches
        show_fields: list[str] | None = None
        if args.command == "wi" and args.wi_subcommand == "show" and not args.summary_only and args.section is None:
            show_fields = []

            def report_show_fields(path: pathlib.Path, remaining: int) -> None:
                assert show_fields is not None
                _wi_show.report_saved_user_fields(path, remaining, show_fields)

            after_save = report_show_fields
        with _output_file.auto_save(
            lambda: _managed_temp.create_output_temp("atk-output"),
            after_save=after_save,
            force_stdout=output_as_file is not None,
            # 待機は届いた後に案内を記録するため標準出力を直接書き、超過分は標準エラーだけ保存する。  # pyfltr: allow-comment
            direct_stdout=_writes_stdout_directly(args),
            discard_directory=_managed_temp.cleanup_managed_temp,
        ):
            main(argv, home=home, now=now, _output_capture_active=True, _saved_show_fields=show_fields)
        return
    if args._help_parser is not None:
        args._help_parser.print_help()
        return
    early_command = _EARLY_COMMANDS.get(args.command)
    if early_command is not None:
        exit_code = early_command(args)
        if exit_code is not None:
            sys.exit(exit_code)
        return
    if args.command == "wi":
        _wi_cli.prepare_args(args, parser)
    if now is None:
        now = datetime.datetime.now()
    if not _skips_managed_temp_sweep(args):
        _auto_sweep.schedule(now)
    args.repo_path_override = repo_path_override
    if args.command == "wi":
        _wi_cli.validate_args(args)
    command = _COMMANDS.get(args.command)
    if command is None:
        parser.error(f"未知のトップレベルコマンド: {args.command}")
    if args.command in _SETTINGS_READERS:
        resident = args.command == "serve" or getattr(args, "wi_subcommand", None) == "process-loop"
        _config_local_migration.migrate(suppress_repeats=resident)
    invocation = _Invocation(args=args, home=home if home is not None else storage_locations.process_home(), now=now)
    try:
        exit_code = command(invocation)
    except _git_sync.RepoLockTimeoutError as error:
        _outcome.report_failure(error.reason, next_action=error.next_action)
        exit_code = 1
    except subprocess.TimeoutExpired as error:
        if _git_command.timeout_cwd(error) is None:
            raise
        # gitの時間切れをトレースバックで終わらせず、打ち切った対象と次の操作を示す。同期層が出力済みなら重ねない。
        if not _git_sync.is_reported(error):
            _outcome.report_failure(_git_sync.git_timeout_reason(error), next_action=_git_sync.GIT_TIMEOUT_NEXT_ACTION)
        exit_code = 1
    sys.exit(exit_code)


def _skips_managed_temp_sweep(args: argparse.Namespace) -> bool:
    match args.command:
        case "status" | "wait-background":
            return True
        case "wi":
            return args.wi_subcommand in {"grep", "show", "list"} or _is_wi_draft_preview(args)
        case "wi-processing-lists":
            return args.plans_subcommand == "list"
        case "review-table":
            return args.review_table_subcommand in {"show", "validate"}
        case "review-audit":
            return args.review_audit_subcommand in {"list", "pending"}
        case "config":
            return args.config_subcommand in {None, "show", "list", "get", "snapshot"} or (
                args.config_subcommand == "repos" and args.repos_subcommand == "list"
            )
        case "agents":
            return args.agents_subcommand in {"list", "show", "logs", "notify"}
        case "trial-worktree":
            # 自身が掃引のロックを取るため、同じ起動で始めた掃引と競合して失敗しないよう起動しない。  # pyfltr: allow-comment
            return True
        case _:
            return False


def mark_plugin_copy_use(package_root: pathlib.Path) -> None:
    marker = package_root.parent / _plugin_root_leases.SHARED_PLUGIN_ROOT_MARKER
    try:
        if marker.is_file() and not marker.is_symlink():
            os.utime(marker)
    except OSError:
        pass


def _run_cli() -> None:
    mark_plugin_copy_use(pathlib.Path(__file__).resolve().parents[1])
    try:
        try:
            main()
        except SystemExit as error:
            exit_code = error.code
        else:
            exit_code = 0
        sys.stdout.flush()
    except BrokenPipeError:
        # Python公式の推奨どおり、終了時flushで同じ例外を再送出しないようstdoutを破棄する。
        with open(os.devnull, "w", encoding="utf-8") as devnull:
            os.dup2(devnull.fileno(), sys.stdout.fileno())
        exit_code = 1
    raise SystemExit(exit_code)


if __name__ == "__main__":
    _run_cli()
