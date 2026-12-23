import argparse
import contextlib
import datetime
import io
import pathlib
import subprocess
import sys

from agent_toolkit._atk.wi.cli_mutation_parsers import _add_mq_edit_parsers, _add_mq_transition_parsers, _add_wi_add_parser
from agent_toolkit._atk.wi.cli_process_parsers import _add_mq_process_loop_parser
from agent_toolkit._atk.wi.cli_read_parsers import _add_mq_read_parsers, _add_mq_search_and_answer_parsers
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import cli_support as _cli_support
lazy from agent_toolkit._atk import git_sync as _atk_git_sync
lazy from agent_toolkit._atk import help_text as _atk_help
lazy from agent_toolkit._atk import outcome as _outcome
lazy from agent_toolkit._atk.loop import cli as _loop_cli
lazy from agent_toolkit._atk.loop import glatasks_cli as _loop_glatasks_cli
lazy from agent_toolkit._atk.loop import tell_cli as _tell_cli
lazy from agent_toolkit._atk.wi import add_cli
lazy from agent_toolkit._atk.wi import add_validation as _add_validation
lazy from agent_toolkit._atk.wi import attachments as _attachments
lazy from agent_toolkit._atk.wi import background_sync as _background_sync
lazy from agent_toolkit._atk.wi import batch as _batch
lazy from agent_toolkit._atk.wi import cli_input as _wi_cli_input
lazy from agent_toolkit._atk.wi import constants as _wi_constants
lazy from agent_toolkit._atk.wi import filters as _wi_filters
lazy from agent_toolkit._atk.wi import grep as _grep
lazy from agent_toolkit._atk.wi import listing as _listing
lazy from agent_toolkit._atk.wi import merge_verification as _merge_verification
lazy from agent_toolkit._atk.wi import observation_convert as _observation_convert
lazy from agent_toolkit._atk.wi import process_loop_alerts as _process_loop_alerts
lazy from agent_toolkit._atk.wi import remote_reconcile as _remote_reconcile
lazy from agent_toolkit._atk.wi import repo as _wi_repo
lazy from agent_toolkit._atk.wi import show as _show
lazy from agent_toolkit._atk.wi import sync as _wi_sync
lazy from agent_toolkit._atk.wi import uwi as _uwi
lazy from agent_toolkit._atk.wi import uwi_reply as _uwi_reply
lazy from agent_toolkit._atk.wi import wait as _wait
lazy from agent_toolkit._atk.wi.mutations import content as _mutation_content
lazy from agent_toolkit._atk.wi.mutations import dependencies as _mutation_dependencies
lazy from agent_toolkit._atk.wi.mutations import observation as _mutation_observation
lazy from agent_toolkit._atk.wi.mutations import targets as _mutation_targets
lazy from agent_toolkit._atk.wi.mutations import transition_cli as _transition_cli
lazy from agent_toolkit._common import private_notes as _private_notes


def build_parser(mq: argparse.ArgumentParser, subcommand: str | None = None) -> None:
    """`subcommand`を渡すと、`process-loop`と`glatasks`の引数は、それを使う時だけ登録する。  pyfltr: allow-comment

    この2つの登録は、集計・従量課金・HTTPのモジュールを読み込み、他のサブコマンドの起動の大半を占めるためである。
    """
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
    ):
        register(sub)
    _add_mq_process_loop_parser(sub, subcommand)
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
    glatasks_parser = _atk_help.add_command(sub, "glatasks", **_atk_help.HELP["atk wi glatasks"])
    if subcommand in {None, "glatasks"}:
        from agent_toolkit._atk.wi import glatasks_cli as _glatasks_cli  # noqa: PLC0415

        _glatasks_cli.build_parser(glatasks_parser)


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


_SINGLE_ITEM_STATES: dict[str, tuple[str, ...]] = {
    "hold": ("processing", "adopted", "rejected"),
    "return-to-inbox": ("adopted", "rejected"),
    "rm": ("inbox", "processing", "hold", "adopted", "rejected"),
}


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
        if getattr(args, "if_inbox", False):
            args.subparser.error("--if-inboxは--allと併用できません。")
        return
    if not args.filenames:
        args.subparser.error("対象のFILENAME、または--allを指定してください。")
    if args.yes:
        args.subparser.error("--yesは--allとともに指定してください。")
    if args.skip_pull:
        args.subparser.error("--skip-pullは--allとともに指定してください。")
    status_explicit = getattr(args, "_status_explicit", args.status != ["active"])
    allowed_single = _SINGLE_ITEM_STATES.get(args.wi_subcommand)
    if allowed_single is not None and status_explicit:
        if len(args.status) == 1 and args.status[0] in allowed_single:
            args.state = args.status[0]
            args.status = ["active"]
            status_explicit = False
        else:
            args.subparser.error(
                f"個別指定の--stateは {', '.join(allowed_single)} のいずれかで指定してください: {', '.join(args.status)}"
            )
    non_all_filters = args.type != ["all"] or status_explicit or args.answered != ["all"] or args.source is not None
    if non_all_filters:
        args.subparser.error("--type・--status・--answered・--sourceは--allとともに指定してください。")


def transition_argument_problem(subcommand: str, arguments: list[str]) -> str | None:
    """対象リポジトリの解決と--note-fileの読み込みは実行時に決まるため判定に含めない。  pyfltr: allow-comment"""
    return transition_arguments(subcommand, arguments)[1]


def transition_arguments(subcommand: str, arguments: list[str]) -> tuple[argparse.Namespace | None, str | None]:
    parser = argparse.ArgumentParser(prog="atk wi", add_help=False)
    build_parser(parser, subcommand)
    errors = io.StringIO()
    try:
        with contextlib.redirect_stderr(errors):
            args = parser.parse_args([subcommand, *arguments])
            args.command = "wi"
            _normalize_repeatable_wi_filters(args)
            _normalize_source_filter(args)
            if args.all and args.target_repo is None:
                args.target_repo = "（実行時に作業ディレクトリから解決する）"
            _validate_bulk_transition_args(args)
    except SystemExit:
        reason = errors.getvalue().strip()
        return None, reason.split(": error: ", 1)[1] if ": error: " in reason else reason
    return args, None


def _resolve_wi_target_repo(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.command != "wi" or not hasattr(args, "target_repo"):
        return
    if getattr(args, "configured_repos", False):
        if args.target_repo is not None:
            parser.error(Check.MISTAKE.explain("--configured-reposと--target-repoは同時に指定できません。"))
        return
    raw = args.target_repo
    values = raw if isinstance(raw, list) else ([] if raw is None else [raw])
    if _wi_repo.TARGET_REPO_ALL in values:
        if not getattr(args, "_target_repo_allow_all", False):
            parser.error(
                Check.MISTAKE.explain(
                    f"--target-repo={_wi_repo.TARGET_REPO_ALL}は、単一の対象リポジトリを確定する"
                    f"`atk wi {args.wi_subcommand}`では指定できません。"
                )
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
    args._status_explicit = args.status is not None
    args.type = args.type or ["all"]
    closed_range = args.wi_subcommand == "list" and (
        getattr(args, "closed_since", None) is not None or getattr(args, "closed_until", None) is not None
    )
    args.status = args.status or (
        [_wi_constants.WI_STATE_ADOPTED, _wi_constants.WI_STATE_REJECTED] if closed_range else ["active"]
    )
    args.answered = args.answered or ["all"]


def _normalize_source_filter(args: argparse.Namespace) -> None:
    """条件の`--source`に`all`を含む指定は、いずれかに一致すれば対象なので指定なしと同じにする。  pyfltr: allow-comment"""
    if not getattr(args, "_source_filter", False) or args.source is None:
        return
    values = [args.source] if isinstance(args.source, str) else args.source
    if _wi_filters.SOURCE_ALL in values:
        args.source = None


def _resolve_note_file(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """メモファイルを状態変更より前にUTF-8として解決する。"""
    note_file = getattr(args, "note_file", None)
    if note_file is None:
        return
    try:
        args.note = note_file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        detail = (
            f"--note-fileをUTF-8として読み込めません: {note_file}: {error}。"
            "対象ファイルの存在・読取権限・UTF-8の文字コードを確認し、"
            "修正後に同じ--note-file付きコマンドを再実行してください"
        )
        parser.error(Check.MISTAKE.explain(detail) if isinstance(error, UnicodeError) else detail)


def _resolve_reply_file(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    """閉じる一言のファイルを状態変更より前にUTF-8として解決する。  pyfltr: allow-comment"""
    reply_file = getattr(args, "reply_file", None)
    if reply_file is None:
        return
    try:
        args.reply = reply_file.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        detail = (
            f"--reply-fileをUTF-8として読み込めません: {reply_file}: {error}。"
            "対象ファイルの存在・読取権限・UTF-8の文字コードを確認し、修正後に同じコマンドを再実行してください"
        )
        parser.error(Check.MISTAKE.explain(detail) if isinstance(error, UnicodeError) else detail)


def _validate_add_args(args: argparse.Namespace) -> None:
    """`atk wi add`の`--batch`併用制約を検証し、種別を指定しない場合の値を確定する。

    `--type`を省略した場合は`None`を設定することで、`--batch`との併用判定で明示指定
    （`--type=awi`を含む）を区別する。検証後に通常のadd処理が省略時に使う`awi`へ正規化する。
    """
    if args.batch and args.dry_run:
        args.subparser.error("--dry-runは--batchと併用できません。")
    for option, names in (
        ("--batch-source-file", getattr(args, "batch_source_file", None)),
        ("--batch-same", getattr(args, "batch_same", None)),
        ("--batch-distinct", getattr(args, "batch_distinct", None)),
    ):
        if names and not args.batch:
            args.subparser.error(f"{option}は--batchと共に指定してください。")
    if both := sorted(set(getattr(args, "batch_same", None) or ()) & set(getattr(args, "batch_distinct", None) or ())):
        args.subparser.error(f"--batch-sameと--batch-distinctに同じ名前を指定できません: {'、'.join(both)}")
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
                ("--question-file", getattr(args, "question_file", None)),
                ("--depends-on", args.depends_on),
                ("--cooldown-until", args.cooldown_until),
                ("--cooldown-reason", args.cooldown_reason),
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
    if getattr(args, "confirm_plan", False):
        if args.batch or args.type != _wi_constants.WI_TYPE_AWI:
            args.subparser.error("--confirm-planは--type=awiの通常の投入でのみ指定できます。--batch・UWIとは併用できません。")
        if getattr(args, "detailed", False):
            args.subparser.error("--confirm-planは--detailedと併用できません。")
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
    if args.command == "wi" and args.wi_subcommand in {"list", "grep"}:
        since = getattr(args, "closed_since", None)
        until = getattr(args, "closed_until", None)
        if since is not None and until is not None and since >= until:
            args.subparser.error("--closed-untilは--closed-sinceより後の日時を指定してください。")
        if (since is not None or until is not None) and (
            getattr(args, "selection_candidates", False) or getattr(args, "staleness_for", None)
        ):
            args.subparser.error("--closed-since・--closed-untilは--selection-candidates・--staleness-forと併用できません。")
    if args.command == "wi" and args.wi_subcommand == "grep":
        if args.pattern is not None and args.regexp is not None:
            args.subparser.error("PATTERNと-eは併用できません。すべての検索語を-e PATTERNで反復指定する。")
        if args.pattern is None and args.regexp is None:
            args.subparser.error("検索パターンがありません。PATTERNを1個、または-e PATTERNを1回以上指定する。")
    _normalize_repeatable_wi_filters(args)
    _normalize_source_filter(args)
    _resolve_wi_target_repo(args, parser)
    _resolve_note_file(args, parser)
    _resolve_reply_file(args, parser)
    _reject_note_placeholders(args, parser)


def note_placeholder_problem(note: str) -> str | None:
    found = _add_validation.unfilled_placeholders(note)
    if not found:
        return None
    listed = "、".join(f"{number}行目の{text}" for number, text in found)
    return (
        f"採否のメモに置き換わっていない参照が残っている: {listed}。保存していない。"
        "atk lane integrateのmanifestで採否を行うなら--note-file={{expand-file:<絶対パス>}}でテンプレートを渡し、"
        "直接実行するなら実際の値を書き、参照そのものに触れるならインラインコードで囲んで再実行する"
    )


def _reject_note_placeholders(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.command != "wi" or getattr(args, "wi_subcommand", None) not in {"adopt", "reject"}:
        return
    note = getattr(args, "note", None)
    if isinstance(note, str) and (problem := note_placeholder_problem(note)):
        parser.error(Check.MISTAKE.explain(problem))


def _validate_uwi_add_args(args: argparse.Namespace) -> None:
    question_files = getattr(args, "question_file", None)
    if args.type != _wi_constants.WI_TYPE_UWI:
        uwi_only = [
            name
            for name, value in (
                ("--scope", args.scope),
                ("--question-type", args.question_type),
                ("--question-file", question_files),
            )
            if value is not None
        ]
        if uwi_only:
            args.subparser.error(f"{'・'.join(uwi_only)}は--type=uwiでのみ指定できます。")
        return
    if question_files:
        return
    if args.question_type not in _wi_constants.NEW_QUESTION_TYPES:
        _outcome.report_failure(
            f"--type=uwiの--question-typeが不正か未指定のため保存しなかった（指定値: {args.question_type}）",
            next_action=(
                "質問は`--question-file`のJSONで問いと選択肢を渡して投入する。"
                "報告は`--question-type=post-approval`（作業完了の報告）か`--question-type=report`（回答を求めない通知）と"
                "`--body-file`で投入する"
            ),
            check=Check.MISTAKE,
        )
        sys.exit(2)


def validate_args(args: argparse.Namespace) -> None:
    """一括指定の排他と`atk wi add`の引数の組み合わせを検証する。managed-tempの掃引の後に呼ぶ。"""
    _validate_bulk_transition_args(args)
    if args.wi_subcommand in ("add", "edit") and args.opening_output is not None and not args.dry_run:
        args.subparser.error("--opening-outputは--dry-runでのみ指定できます。")

    if args.wi_subcommand == "add":
        _validate_add_args(args)
        _validate_uwi_add_args(args)


def _process_loop_status(args: argparse.Namespace, home: pathlib.Path) -> int:
    if args.json:
        _loop_cli.print_status_json(_private_notes.default_private_notes(home), args)
    else:
        _loop_cli.print_status(_private_notes.default_private_notes(home), local=args.local)
    return 0


def _convert_observations(private_notes: pathlib.Path) -> None:
    """旧形式の再開記録を変換する。失敗は求められた操作を止めず、次の操作で試し直す。  pyfltr: allow-comment"""
    try:
        count = _observation_convert.run_once(private_notes)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        _outcome.report_warning(
            f"旧形式の再開記録を変換できなかった: {error}", next_action="次の`atk wi`の操作が自動で変換し直す"
        )
        return
    if count:
        print(f"再開記録{count}件をfrontmatterの値へ変換した: {private_notes}", file=sys.stderr)


def dispatch(
    args: argparse.Namespace,
    *,
    home: pathlib.Path,
    now: datetime.datetime,
) -> int:
    sub = args.wi_subcommand
    if sub == "process-loop":
        # これらの操作はprivate-notesを必要としないため、環境の用意より前で処理する。
        process_loop_dispatch = {
            "run": lambda: _loop_cli.cmd_run(args),
            "status": lambda: _process_loop_status(args, home),
            "logs": lambda: _loop_cli.cmd_logs(args.since, args.priority),
            "snapshot": lambda: _loop_cli.cmd_snapshot(args),
            "candidates": lambda: _loop_cli.cmd_candidates(args, home),
            "tell": lambda: _tell_cli.cmd_tell(args, home),
            "judgment": lambda: _loop_cli.cmd_judgment(args, home),
            "periodic-done": lambda: _loop_cli.cmd_periodic_done(args),
            "dotfiles-candidate": lambda: _loop_cli.cmd_dotfiles_candidate(args),
            "handoff": lambda: _loop_cli.cmd_handoff(args),
            "stop": lambda: _loop_cli.cmd_stop(args),
            "glatasks": lambda: _loop_glatasks_cli.cmd_glatasks(),
        }
        try:
            return process_loop_dispatch[args.process_loop_subcommand]()
        except (OSError, ValueError) as error:
            _outcome.report_failure(
                str(error),
                next_action=(
                    "理由に示された指定か状態を直して再実行する。稼働の状態が原因なら`atk wi process-loop status`で確かめる"
                ),
            )
            return 1
    if sub == "glatasks":
        from agent_toolkit._atk.wi import glatasks_cli as _glatasks_cli  # noqa: PLC0415

        return _glatasks_cli.dispatch(args)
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
        _convert_observations(private_notes)
        return private_notes

    # 読み取りの操作は同期も書き込みもしない指定があるため、変換は状態を変える操作に任せる。  pyfltr: allow-comment
    if sub not in {"add", "list", "show", "grep"} and not getattr(args, "dry_run", False):
        _convert_observations(private_notes)

    commands = {
        "add": lambda: (
            _batch.cmd_add_batch(args, private_notes, now, home, prepare_storage=prepare_storage)
            if args.batch
            else add_cli.cmd_add(args, private_notes, now, home, prepare_storage=prepare_storage)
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
        "set-dependencies": lambda: _mutation_dependencies.cmd_set_dependencies(args, private_notes),
        "record-observation": lambda: _mutation_observation.cmd_record_observation(args, private_notes, now),
        "grep": lambda: _grep.cmd_grep(args, private_notes),
        "answer": lambda: _uwi.cmd_answer(args, private_notes),
        "reply": lambda: _uwi_reply.cmd_reply(args, private_notes),
        "commit": lambda: _mutation_targets.cmd_commit(private_notes),
        "pull": lambda: _pull_command(private_notes),
        "check-alerts": lambda: _process_loop_alerts.cmd_check_alerts(args, private_notes, now),
        "reconcile-remote": lambda: _remote_reconcile.cmd_reconcile_remote(args, private_notes, now),
    }
    local_save = (
        sub
        in {
            "add",
            "hold",
            "unhold",
            "return-to-inbox",
            "adopt",
            "reject",
            "rm",
            "set-dependencies",
            "record-observation",
            "reply",
        }
        or sub in {"edit", "answer"}
        and bool(getattr(args, "filenames", None) or getattr(args, "filename", None))
    ) and not getattr(args, "dry_run", False)
    _atk_git_sync.reset_sync_attempt()
    try:
        with _wi_sync.local_save(local_save), _wi_cli_input.editor_drafts():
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
    _background_sync.warn_if_unhealthy(private_notes)
    return exit_code
