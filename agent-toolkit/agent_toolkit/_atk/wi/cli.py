import argparse
import datetime
import pathlib
import subprocess
import sys

from agent_toolkit._atk.wi.cli_mutation_parsers import _add_mq_edit_parsers, _add_mq_transition_parsers, _add_wi_add_parser
from agent_toolkit._atk.wi.cli_process_parsers import _add_mq_process_loop_parser, _add_mq_submit_parser
from agent_toolkit._atk.wi.cli_read_parsers import _add_mq_read_parsers, _add_mq_search_and_answer_parsers
lazy from agent_toolkit._atk import cli_support as _cli_support
lazy from agent_toolkit._atk import git_sync as _atk_git_sync
lazy from agent_toolkit._atk import help_text as _atk_help
lazy from agent_toolkit._atk import outcome as _outcome
lazy from agent_toolkit._atk.loop import cli as _loop_cli
lazy from agent_toolkit._atk.wi import add_cli
lazy from agent_toolkit._atk.wi import attachments as _attachments
lazy from agent_toolkit._atk.wi import background_sync as _background_sync
lazy from agent_toolkit._atk.wi import batch as _batch
lazy from agent_toolkit._atk.wi import constants as _wi_constants
lazy from agent_toolkit._atk.wi import effect_check as _effect_check
lazy from agent_toolkit._atk.wi import grep as _grep
lazy from agent_toolkit._atk.wi import listing as _listing
lazy from agent_toolkit._atk.wi import merge_verification as _merge_verification
lazy from agent_toolkit._atk.wi import process_loop as _process_loop
lazy from agent_toolkit._atk.wi import process_loop_alerts as _process_loop_alerts
lazy from agent_toolkit._atk.wi import process_loop_control as _process_loop_control
lazy from agent_toolkit._atk.wi import process_loop_schedule as _process_loop_schedule
lazy from agent_toolkit._atk.wi import repo as _wi_repo
lazy from agent_toolkit._atk.wi import show as _show
lazy from agent_toolkit._atk.wi import submit as _submit
lazy from agent_toolkit._atk.wi import sync as _wi_sync
lazy from agent_toolkit._atk.wi import uwi as _uwi
lazy from agent_toolkit._atk.wi import wait as _wait
lazy from agent_toolkit._atk.wi.mutations import content as _mutation_content
lazy from agent_toolkit._atk.wi.mutations import dependencies as _mutation_dependencies
lazy from agent_toolkit._atk.wi.mutations import priority as _mutation_priority
lazy from agent_toolkit._atk.wi.mutations import targets as _mutation_targets
lazy from agent_toolkit._atk.wi.mutations import transition_cli as _transition_cli
lazy from agent_toolkit._common import next_action as _next_action
lazy from agent_toolkit._common import private_notes as _private_notes


def build_parser(mq: argparse.ArgumentParser) -> None:
    sub = _atk_help.add_subcommands(
        mq,
        dest="wi_subcommand",
        required=False,
        show_help_when_missing=True,
    )
    for register in (
        _add_wi_add_parser,
        _add_mq_read_parsers,
        _add_mq_transition_parsers,
        _add_mq_edit_parsers,
        _add_mq_search_and_answer_parsers,
        _add_mq_process_loop_parser,
        _add_mq_submit_parser,
    ):
        register(sub)
    for name in ("attach", "attachments", "detach"):
        parser = _atk_help.add_command(sub, name, **_atk_help.HELP[f"atk wi {name}"])
        parser.add_argument("filename", help="保存済みWIのファイル名")
        if name == "attach":
            parser.add_argument("paths", type=pathlib.Path, nargs="+", help="添付するファイルのパス")
        elif name == "detach":
            parser.add_argument("name", help="削除する添付名")
    merge = _atk_help.add_command(sub, "verify-merge", **_atk_help.HELP["atk wi verify-merge"])
    merge.add_argument("filename", metavar="FILENAME", help="確認するマージ用WIのファイル名")
    merge.add_argument("--head", required=True, metavar="OID", help="取込み候補の取得済み完全OID")


_BULK_TRANSITION_SUBCOMMANDS = (
    "start-processing",
    "hold",
    "unhold",
    "return-to-inbox",
    "adopt",
    "reject",
    "rm",
)

"""`--all`とフィルター系引数を受理する状態遷移サブコマンド。"""


def _validate_bulk_transition_args(args: argparse.Namespace) -> None:
    """状態遷移サブコマンドの個別指定と一括指定が排他的であることを検証する。"""
    if args.command != "wi" or args.wi_subcommand not in _BULK_TRANSITION_SUBCOMMANDS:
        return
    if args.all:
        if args.filenames:
            args.subparser.error("FILENAMEと--allは同時に指定できません。")
        if args.target_repo is None:
            args.subparser.error(
                "--allの対象リポジトリを確定できません。"
                "カレントディレクトリを対象リポジトリの作業ツリーへ移すか、--target-repoを指定してください。"
            )
        if getattr(args, "state", None) is not None:
            args.subparser.error("--stateは--allと併用できません。")
        if getattr(args, "if_inbox", False):
            args.subparser.error("--if-inboxは--allと併用できません。")
        return
    if not args.filenames:
        args.subparser.error("対象のFILENAME、または--allを指定してください。")
    if args.yes:
        args.subparser.error("--yesは--allとともに指定してください。")
    if args.skip_pull:
        args.subparser.error("--skip-pullは--allとともに指定してください。")
    non_all_filters = args.type != ["all"] or args.status != ["active"] or args.answered != ["all"] or args.source is not None
    if non_all_filters:
        args.subparser.error("--type・--status・--answered・--sourceは--allとともに指定してください。")


def _resolve_wi_target_repo(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.command != "wi" or not hasattr(args, "target_repo"):
        return
    if getattr(args, "configured_repos", False):
        if args.target_repo is not None:
            parser.error("--configured-reposと--target-repoは同時に指定できません。")
        return
    raw = args.target_repo
    values = raw if isinstance(raw, list) else ([] if raw is None else [raw])
    if _wi_repo.TARGET_REPO_ALL in values:
        if not getattr(args, "_target_repo_allow_all", False):
            parser.error(
                f"--target-repo={_wi_repo.TARGET_REPO_ALL}は、単一の対象リポジトリを確定する"
                f"`atk wi {args.wi_subcommand}`では指定できません。"
            )
        args.target_repo = None
        return
    if values or getattr(args, "_target_repo_resolved_by_consumer", False):
        return
    current = _wi_repo.detect_current_repo_id()
    if current is None:
        return
    args.target_repo = [current] if getattr(args, "_target_repo_multiple", False) else current
    args.target_repo_defaulted = True


def _normalize_repeatable_wi_filters(args: argparse.Namespace) -> None:
    if args.command != "wi" or args.wi_subcommand not in {"list", "show", *_BULK_TRANSITION_SUBCOMMANDS}:
        return
    args.type = args.type or ["all"]
    args.status = args.status or ["active"]
    args.answered = args.answered or ["all"]


def _resolve_note_file(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """メモファイルを状態変更より前にUTF-8として解決する。"""
    note_file = getattr(args, "note_file", None)
    if note_file is None:
        return
    try:
        args.note = note_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        parser.error(
            f"--note-fileをUTF-8として読み込めません: {note_file}: {error}。"
            "対象ファイルの存在・読取権限・UTF-8の文字コードを確認し、"
            "修正後に同じ--note-file付きコマンドを再実行してください"
        )


def _validate_add_args(args: argparse.Namespace) -> None:
    """`atk wi add`の`--batch`併用制約を検証し、種別を指定しない場合の値を確定する。

    `--type`を省略した場合は`None`を設定することで、`--batch`との併用判定で明示指定
    （`--type=awi`を含む）を区別する。検証後に通常のadd処理が省略時に使う`awi`へ正規化する。
    """
    if args.batch and args.dry_run:
        args.subparser.error("--dry-runは--batchと併用できません。")
    if getattr(args, "batch_source_file", None) and not args.batch:
        args.subparser.error("--batch-source-fileは--batchと共に指定してください。")
    if args.batch and args.hold:
        args.subparser.error(
            "--holdは--batchと併用できません。--batchは保存状態をinboxへ揃えて取り込むため、--holdを外すとinboxに入ります。"
            "保留のまま保存する新規AWIは、--batchを外し、通常の投入へ--holdを付けてください。"
        )
    if args.batch:
        conflicting = [
            name
            for name, value in (
                ("--type", args.type),
                ("--scope", args.scope),
                ("--question-type", args.question_type),
                ("--choices", args.choices),
                ("--depends-on", args.depends_on),
                ("--cooldown-until", args.cooldown_until),
                ("--target-repo", args.target_repo),
                ("--target-branch", args.target_branch),
                ("--source", args.source),
                ("--process-wi-timing", args.process_wi_timing),
                ("REPO_PATH", args.repo_path_override),
            )
            if value is not None
        ]
        if conflicting:
            args.subparser.error(f"{'・'.join(conflicting)}は--batchと併用できません。")
    if args.type is None:
        args.type = _wi_constants.WI_TYPE_AWI
    if getattr(args, "detailed", False) and (args.batch or args.type != _wi_constants.WI_TYPE_AWI):
        args.subparser.error("--detailedは--type=awiの通常の投入でのみ指定できます。--batch・UWIとは併用できません。")
    if args.hold and args.type != _wi_constants.WI_TYPE_AWI:
        args.subparser.error("--holdは--type=awiでのみ指定できます。UWIは--holdを外して投入してください。")
    if args.hold and args.process_wi_timing is not None:
        args.subparser.error(
            "--holdは--process-wi-timingと併用できません。"
            "単回実行の対象を指定するなら--holdを外し、保留で保存するなら--process-wi-timingを外してください。"
        )


def _pull_command(private_notes: pathlib.Path) -> None:
    """private-notesを排他ロック内で明示的に同期する。"""
    with _wi_sync.repo_lock(private_notes):
        _wi_sync.pull(private_notes)
        has_remote = _atk_git_sync.has_remote(private_notes)
    result = "remoteと同期した" if has_remote else "remoteかupstreamが無いため同期していない"
    _outcome.report_success(f"private-notesを{result}: {private_notes.resolve()}")


def prepare_args(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.command == "wi" and args.wi_subcommand == "wait":
        _wait.prepare_args(args)
        return
    if args.command == "wi" and args.wi_subcommand == "list" and args.snapshot_output and args.new_since:
        args.subparser.error("--snapshot-outputと--new-sinceは併用できません。開始時集合は初回だけ保存する。")
    if args.command == "wi" and args.wi_subcommand == "grep":
        if args.pattern is not None and args.regexp is not None:
            args.subparser.error("PATTERNと-eは併用できません。すべての検索語を-e PATTERNで反復指定する。")
        if args.pattern is None and args.regexp is None:
            args.subparser.error("検索パターンがありません。PATTERNを1個、または-e PATTERNを1回以上指定する。")
    _normalize_repeatable_wi_filters(args)
    _resolve_wi_target_repo(args, parser)
    _resolve_note_file(args, parser)


def _validate_uwi_add_args(args: argparse.Namespace) -> None:
    if args.type != _wi_constants.WI_TYPE_UWI:
        uwi_only = [
            name
            for name, value in (
                ("--scope", args.scope),
                ("--question-type", args.question_type),
                ("--choices", args.choices),
            )
            if value is not None
        ]
        if uwi_only:
            args.subparser.error(f"{'・'.join(uwi_only)}は--type=uwiでのみ指定できます。")
        return
    if args.question_type not in _wi_constants.NEW_QUESTION_TYPES:
        _outcome.report_failure(
            f"--type=uwiの--question-typeが不正か未指定のため保存しなかった（指定値: {args.question_type}）",
            next_action=(
                "問いごとに個別のUWIとし、選択肢から選ぶ問いは`--question-type=choice --choices A,B,C`、"
                "2択の可否を問う問いは`--question-type=yes-no`で投入する。選択肢に無い回答は回答欄で受け取る"
            ),
        )
        sys.exit(2)
    if args.question_type == _wi_constants.QUESTION_TYPE_CHOICE and not args.choices:
        args.subparser.error("--question-type=choice のときは --choices を指定してください。")


def validate_args(args: argparse.Namespace) -> None:
    """一括指定の排他と`atk wi add`の引数の組み合わせを検証する。managed-tempの掃引の後に呼ぶ。"""
    _validate_bulk_transition_args(args)
    if args.wi_subcommand in ("add", "edit") and args.opening_output is not None and not args.dry_run:
        args.subparser.error("--opening-outputは--dry-runでのみ指定できます。")

    if args.wi_subcommand == "add":
        _validate_add_args(args)
        _validate_uwi_add_args(args)


def _instruct_body(args: argparse.Namespace) -> str:
    if (args.body is None) == (args.body_file is None):
        raise ValueError("追加指示の本文はBODYか--body-fileのどちらか一方で指定する")
    return args.body if args.body is not None else args.body_file.read_text(encoding="utf-8")


def _process_loop_status() -> None:
    _loop_cli.print_status()
    _process_loop_control.cmd_process_loop_status()


def dispatch(
    args: argparse.Namespace,
    *,
    home: pathlib.Path,
    now: datetime.datetime,
) -> int:
    sub = args.wi_subcommand
    process_loop_subcommand = getattr(args, "process_loop_subcommand", None)
    if sub == "process-loop" and process_loop_subcommand is not None:
        # これらの操作はprivate-notesを必要としないため、環境の用意より前で処理する。
        process_loop_state_dispatch = {
            "abort": _process_loop_control.cmd_process_loop_abort,
            "abort-cancel": _process_loop_control.cmd_process_loop_abort_cancel,
            "status": _process_loop_status,
            "instruct": lambda: _process_loop_control.cmd_process_loop_instruct(
                _instruct_body(args),
                from_user=args.from_user,
                sender_action=args.from_agent,
                sender_session=args.sender_session,
            ),
            "instruct-cancel": _process_loop_control.cmd_process_loop_instruct_cancel,
            "resume": lambda: _process_loop_control.cmd_process_loop_resume(args.value, migration_home=args.migrate_state_home),
            "resume-cancel": _process_loop_control.cmd_process_loop_resume_cancel,
            "rotate": lambda: _process_loop_control.cmd_process_loop_rotate(args.handoff_file),
        }
        if process_loop_subcommand == "wait":
            return _process_loop_schedule.wait_for_signal(args.timeout)
        if process_loop_subcommand == "run":
            return _loop_cli.cmd_run(args)
        if process_loop_subcommand == "decision-submit":
            return _loop_cli.cmd_decision_submit(args)
        try:
            process_loop_state_dispatch[process_loop_subcommand]()
        except (OSError, ValueError) as error:
            _outcome.report_failure(str(error), next_action="process-loop statusで状態を確認し、入力や保存先を直して再実行する")
            return 1
        return 0
    if sub == "process-loop":
        try:
            return _process_loop.cmd_process_loop(args)
        except _next_action.ActionableError as error:
            _outcome.report_failure(error.reason, next_action=error.next_action)
            return 1
        except (OSError, ValueError) as error:
            _outcome.report_failure(str(error), next_action="process-loop statusで状態を確認し、原因を解消して再実行する")
            return 1
    if sub == "submit":
        return _submit.dispatch(args)
    if sub == "wait":
        return _wait.cmd_wait(args, _private_notes.default_private_notes(home))
    private_notes = (
        _private_notes.default_private_notes(home)
        if sub == "add" or (sub == "edit" and args.dry_run)
        else _wi_sync.ensure_environment(home)
    )

    def prepare_storage() -> pathlib.Path:
        nonlocal private_notes
        private_notes = _wi_sync.ensure_environment(home)
        return private_notes

    commands = {
        "add": lambda: (
            _batch.cmd_add_batch(args, private_notes, now, home, prepare_storage=prepare_storage)
            if args.batch
            else add_cli.cmd_add(
                args,
                private_notes,
                now,
                home,
                matches_submit_bindings=_submit.matches_active_bindings,
                prepare_storage=prepare_storage,
            )
        ),
        **{key: lambda: _attachments.cmd_attachments(args, private_notes) for key in ("attach", "attachments", "detach")},
        "list": lambda: _listing.cmd_list(args, private_notes),
        "show": lambda: _show.cmd_show(args, private_notes),
        "start-processing": lambda: _transition_cli.cmd_start_processing(args, private_notes, now),
        "hold": lambda: _transition_cli.cmd_hold(args, private_notes, now),
        "unhold": lambda: _transition_cli.cmd_unhold(args, private_notes, now),
        "return-to-inbox": lambda: _transition_cli.cmd_return_to_inbox(args, private_notes, now),
        "adopt": lambda: _transition_cli.cmd_adopt(args, private_notes, now),
        "reject": lambda: _transition_cli.cmd_reject(args, private_notes, now),
        "rm": lambda: _transition_cli.cmd_rm(args, private_notes),
        "edit": lambda: _mutation_content.cmd_edit(args, private_notes),
        "verify-merge": lambda: _merge_verification.cmd_verify_merge(args, private_notes),
        "record-observation": lambda: _mutation_content.cmd_record_observation(args, private_notes),
        "effect-check": lambda: _effect_check.cmd_effect_check(args, private_notes),
        "set-dependencies": lambda: _mutation_dependencies.cmd_set_dependencies(args, private_notes),
        "set-priority": lambda: _mutation_priority.cmd_set_priority(args, private_notes),
        "grep": lambda: _grep.cmd_grep(args, private_notes),
        "answer": lambda: _uwi.cmd_answer(args, private_notes),
        "commit": lambda: _mutation_targets.cmd_commit(private_notes),
        "pull": lambda: _pull_command(private_notes),
        "check-alerts": lambda: _process_loop_alerts.cmd_check_alerts(args, private_notes, now),
    }
    local_save = (
        (
            sub
            in {
                "add",
                "hold",
                "unhold",
                "return-to-inbox",
                "adopt",
                "reject",
                "rm",
                "record-observation",
                "effect-check",
                "set-dependencies",
                "set-priority",
            }
            or sub in {"edit", "answer"}
            and bool(getattr(args, "filenames", None) or getattr(args, "filename", None))
        )
        and not getattr(args, "dry_run", False)
        and getattr(args, "expect_revision", None) is None
    )
    _atk_git_sync.reset_sync_attempt()
    try:
        with _wi_sync.local_save(local_save):
            exit_code = commands[sub]() or 0
    except (ValueError, _atk_git_sync.RebaseInProgressError) as error:
        _cli_support.report_rejected(args, error)
        _background_sync.warn_if_unhealthy(private_notes)
        return 1
    except subprocess.CalledProcessError as error:
        _cli_support.report_git_failure(error, private_notes)
        _background_sync.warn_if_unhealthy(private_notes)
        return 1
    if local_save:
        return _background_sync.finish_local_save(private_notes, exit_code, skip=getattr(args, "skip_push", False))
    if exit_code == 0 and sub in {"pull", "commit"}:
        _background_sync.explicit_sync_finished(private_notes)
    if sub in {"list", "show", "grep"}:
        return exit_code
    unhealthy = _background_sync.warn_if_unhealthy(private_notes)
    return 3 if not exit_code and unhealthy else exit_code
