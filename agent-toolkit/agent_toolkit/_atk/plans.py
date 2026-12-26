from __future__ import annotations

import argparse
import datetime
import pathlib
import subprocess

from agent_toolkit._atk import cli_support as _cli_support
from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import plans_bundle as _plans_bundle
from agent_toolkit._atk import plans_checkout as _plans_checkout
from agent_toolkit._atk import plans_commit as _plans_commit
from agent_toolkit._atk.wi import sync as _wi_sync
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._plan import locations as _plan_file
from agent_toolkit._review.table_inputs import CI_REVIEW_TABLE_NAME_FORMAT, WI_REVIEW_TABLE_NAME_FORMAT, is_wi_review_name


def build_parser(parser) -> None:
    from agent_toolkit._atk import help_text as _atk_help

    sub = _atk_help.add_subcommands(
        parser,
        dest="plans_subcommand",
        required=False,
        show_help_when_missing=True,
    )
    checkout_parser = _atk_help.add_command(sub, "checkout", **_atk_help.HELP["atk wi-processing-lists checkout"])
    checkout_parser.add_argument(
        "plan_file",
        metavar="PLAN_FILE",
        help="保存先からの相対パス、または保存先配下の絶対パス",
    )
    commit_parser = _atk_help.add_command(sub, "commit", **_atk_help.HELP["atk wi-processing-lists commit"])
    commit_parser.add_argument(
        "plan_file",
        metavar="PLAN_FILE",
        help=(
            f"WI単独の表は作業先（既定は~/.claude/{_plan_file.NEW_PLANS_DIRECTORY}）直下の{WI_REVIEW_TABLE_NAME_FORMAT}の絶対パス。"
            f"CI対応の表は{CI_REVIEW_TABLE_NAME_FORMAT}か、作業先での絶対パス。"
        ),
    )
    commit_parser.add_argument(
        "--skip-push",
        action="store_true",
        help="対象限定コミットを作成し、プッシュは行わない",
    )
    _atk_help.add_command(sub, "list", **_atk_help.HELP["atk wi-processing-lists list"])


def _is_working_record(path: pathlib.Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    if is_wi_review_name(path.name):
        return True
    try:
        _plans_bundle.validate_record_path(path.name)
    except ValueError:
        return False
    return True


def list_working_records(home: pathlib.Path | str | None = None) -> tuple[tuple[pathlib.Path, str], ...]:
    entries: list[tuple[pathlib.Path, str]] = []
    for directory in _plan_file.PLAN_DIRECTORIES:
        root = _plan_file.working_lists_root(home, directory)
        if not root.is_dir():
            continue
        for path in sorted(filter(_is_working_record, root.iterdir())):
            updated = max(member.stat().st_mtime for member in _plans_bundle.member_files(path))
            entries.append((path, datetime.datetime.fromtimestamp(updated).astimezone().isoformat()))
    return tuple(entries)


def dispatch(args, private_notes: pathlib.Path, home: pathlib.Path) -> int:
    if args.plans_subcommand == "checkout":
        paths = _plans_checkout.checkout_plan(private_notes, args.plan_file, home=home)
        main = next(path for path in paths if path.name == pathlib.Path(args.plan_file).name)
        _outcome.report_success(f"保存済みの記録を取得した: {main}")
        return 0
    if args.plans_subcommand == "commit":
        result = _plans_commit.commit_plan(private_notes, args.plan_file, home=home, skip_push=args.skip_push)
        action = "同期を確認した" if result.get("synced") else "ローカルにコミットした"
        subject = {"ci-review": "CI対応レビュー指摘管理表", "wi-review": "WI単独のレビュー指摘管理表"}.get(
            result["kind"], "処理対象WI一覧と付属記録"
        )
        paths = result["paths"]
        if not paths:
            _outcome.report_success(f"作業ファイルがないため、取得記録だけを回収した: {result['plan_file']}")
            return 0
        directory: _plan_file.PlanDirectory = _plan_file.NEW_PLANS_DIRECTORY
        if paths[0].startswith(f"{_plan_file.WI_PROCESSING_LISTS_DIRECTORY}/"):
            directory = _plan_file.WI_PROCESSING_LISTS_DIRECTORY
        _outcome.report_success(f"{subject}を`private-notes/{directory}/`へ移動して{action}: {result['plan_file']}")
        sync_code = result.get("sync_code")
        return sync_code if isinstance(sync_code, int) else 0
    if args.plans_subcommand == "list":
        for path, updated_at in list_working_records(home):
            print(f"{path}\t{updated_at}")
        return 0
    raise _wi_web_input.WebInputError(
        f"レビューの記録の未知のサブコマンド: {args.plans_subcommand}",
        next_action="`atk wi-processing-lists --help`で受理するサブコマンドを確認する",
    )


def dispatch_command(args: argparse.Namespace, *, home: pathlib.Path) -> int:
    private_notes = _wi_sync.ensure_environment(home)
    try:
        exit_code = dispatch(args, private_notes, home)
        if args.plans_subcommand == "commit":
            return exit_code
        return _wi_sync.sync_exit_code(
            exit_code,
            private_notes,
            should_check=args.plans_subcommand != "list" and not getattr(args, "skip_push", False),
        )
    except (ValueError, _atk_git_sync.RebaseInProgressError) as error:
        _cli_support.report_rejected(args, error)
        return 1
    except subprocess.CalledProcessError as error:
        _cli_support.report_git_failure(error, private_notes)
        return 1
