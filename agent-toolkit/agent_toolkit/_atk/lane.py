from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import time

lazy import psutil

from agent_toolkit._atk import help_text, managed_temp, outcome, run_command
from agent_toolkit._atk import lane_cleanup as _lane_cleanup
from agent_toolkit._atk import lane_create as _lane_create
from agent_toolkit._atk import lane_integration as _lane_integration
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk import lane_report as _lane_report
from agent_toolkit._atk import trial_worktree as _trial_worktree
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.lane_activity import process_activity as _process_activity
from agent_toolkit._atk.lane_activity import session_activity as _session_activity
from agent_toolkit._atk.lane_activity import worktree_activity as _worktree_activity
from agent_toolkit._atk.lane_cleanup import cleanup_session
from agent_toolkit._atk.lane_create import prepare as _prepare
from agent_toolkit._atk.lane_integration_input import IntegrationStepError
from agent_toolkit._atk.lane_integration_input import atk_script as _atk_script
from agent_toolkit._atk.lane_records import SESSION_ENV, current_session_id, list_resources
from agent_toolkit._atk.lane_records import git as _git
from agent_toolkit._atk.managed_temp import permissions as temp_permissions
from agent_toolkit._common.wait_schedule import get_wait_timeout
from agent_toolkit._git import command as git_command
lazy from agent_toolkit._atk import lane_release as _lane_release

__all__ = [
    "SESSION_ENV",
    "_atk_script",
    "_git",
    "_prepare",
    "_process_activity",
    "_session_activity",
    "_worktree_activity",
    "cleanup_session",
    "current_session_id",
    "get_wait_timeout",
    "list_resources",
    "psutil",
    "run_command",
    "time",
    "temp_permissions",
    "git_command",
]


def build_parser(parser: argparse.ArgumentParser) -> None:
    children = help_text.add_subcommands(parser, dest="lane_subcommand", required=True)
    create_parser = help_text.add_command(children, "create", **help_text.HELP["atk lane create"])
    target = create_parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--repo", type=pathlib.Path, help="対象repoの絶対パス。--base-branchと一緒に指定する。")
    target.add_argument(
        "--integration-worktree", type=pathlib.Path, help="チェックアウト中のbranchを使う統合先worktreeの絶対パス。"
    )
    create_parser.add_argument("--base-branch", help="--repoを指定した時の統合先branch。")
    create_parser.add_argument(
        "--lane", required=True, help="選定の割当識別子。lane-NNは同じ番号、lane-<先頭WIのID>は最小の空き番号に作成する。"
    )
    create_parser.add_argument("--selection-file", type=pathlib.Path, required=True, help="統合状態を読む選定YAML。")
    create_parser.add_argument("--branch", help="専用branch名。省略するとsessionとlaneから決める。")
    create_parser.add_argument(
        "--worktree", type=pathlib.Path, help="作成先の絶対パス。省略すると主作業ツリーの固定作成先を使う。"
    )
    create_parser.add_argument(
        "--commands-file",
        type=pathlib.Path,
        help="create・prepare・deleteのargvと、任意のprepare_outputs（準備が再生成するworktree相対パスの配列）を持つJSON。",
    )
    create_parser.add_argument(
        "--prepare-launch",
        action="store_true",
        help="旧手順との互換用。開始時刻はこの指定がなくても所有登録へ保存する。",
    )
    create_parser.add_argument("--reuse-record", type=pathlib.Path, help="終了済みの担当が使っていた資源のrecord_path。")
    create_parser.add_argument(
        "--timeout",
        type=_lane_records.positive_timeout,
        default=600,
        help="固有手順・timeoutの無いhook・統合の最終化操作の正の上限秒数。省略すると600秒。",
    )
    create_parser.add_argument("--session-id", help="所有session。省略すると実行環境から解決する。")
    delete_parser = help_text.add_command(children, "delete", **help_text.HELP["atk lane delete"])
    delete_parser.add_argument("--session-id", help="回収する所有session。省略すると実行環境から解決する。")
    delete_parser.add_argument(
        "--lane", help="回収する1本の割当識別子（lane-NNかlane-<先頭WIのID>）。省略すると所有sessionの全登録を回収する。"
    )
    delete_parser.add_argument("--list", action="store_true", help="全sessionの登録と前回結果を読み、削除しない。")
    delete_parser.add_argument(
        "--repo", type=pathlib.Path, help="登録外資源の照会先。統合先worktreeがなく、登録済みレーンだけを回収する時は省く。"
    )
    delete_parser.add_argument(
        "--retire-integrated",
        action="store_true",
        help=(
            "終了確認済みの旧所有sessionで、選定の統合状態だけが未統合の登録を、統合先への取込みを確かめて回収する。"
            "統合先から履歴を辿れるか、tree全体が一致する場合だけ取込みと認める。選定の終了は代行しない。"
            "--session-idが必要。保持された後も、理由を解消して同じフラグで再実行する。"
        ),
    )
    delete_parser.add_argument(
        "--discard",
        action="store_true",
        help=(
            "指定した所有session（--laneで1本に限定）のレーンを不要と確定した時に、未統合のcommit、未commit・未追跡の変更、"
            "生成物を退避せずに捨てて回収する。稼働中の担当、主・統合先のworktree、upstreamを設定したbranch、ロックは保持する。"
            "成果を引き継ぐ場合は使わず、atk lane create --reuse-recordで移す。"
        ),
    )
    recover_parser = help_text.add_command(children, "recover", **help_text.HELP["atk lane recover"])
    recover_parser.add_argument(
        "--session-id", required=True, help="回復する旧登録、または--suspendで中断するレーンの所有session。"
    )
    recover_parser.add_argument(
        "--lane",
        action="append",
        default=None,
        help="対象の割当識別子（lane-NNかlane-<先頭WIのID>）。省略すると全登録。複数指定可能。",
    )
    recover_parser.add_argument(
        "--suspend",
        action="store_true",
        help="部分統合済みの1レーンの成果と割当を保持して番号を空ける。再開はatk lane create --integration-worktree。",
    )
    _lane_report.build_parser(help_text.add_command(children, "report", **help_text.HELP["atk lane report"]))
    release_parser = help_text.add_command(children, "merge-release", **help_text.HELP["atk lane merge-release"])
    release_parser.add_argument("--target-worktree", type=pathlib.Path, required=True, help="統合先worktreeの絶対パス。")
    release_parser.add_argument("--release-head", required=True, help="公開済みのリリースのcommitの完全OID。")
    release_parser.add_argument(
        "--upstream-head",
        help="省略可。取得済みの公開上流の完全OID。統合先が同じかfast-forwardできる場合だけ、そのOIDから取り込む。",
    )
    integrate_parser = help_text.add_command(children, "integrate", **help_text.HELP["atk lane integrate"])
    integrate_parser.add_argument("--record", type=pathlib.Path, required=True, help="所有登録の絶対パス。")
    integrate_parser.add_argument(
        "--candidate-record",
        type=pathlib.Path,
        metavar="PATH",
        help="オーケストレーターが使用を承認した、同じ所有sessionとリポジトリにある合成候補の所有登録。省略時は--recordの作業ツリー。",
    )
    integrate_parser.add_argument("--reviewed-head", required=True, help="受理済みレビュー対象HEAD。")
    integrate_parser.add_argument(
        "--target-worktree",
        type=pathlib.Path,
        help="統合先worktreeの絶対パス。省略すると統合先branchをcheckoutしているworktreeを使う。",
    )
    integrate_parser.add_argument(
        "--target-branch", help="統合先branch。省略すると所有登録のbase_branchを使う。指定時は所有登録と同じ値にする。"
    )
    integrate_parser.add_argument(
        "--manifest",
        type=pathlib.Path,
        required=True,
        help=(
            "JSONのplans/wisは{name,commands:[argv,...]}の順序付き配列、verificationはargv配列。"
            "任意のverification_recordsは同じHEAD・argv・cwd・実行条件で成功した実行記録JSONの絶対パス配列。"
            "任意のverification_input_filesは範囲検証が候補外から読む入力と内側で呼ぶ実行ファイルの絶対パス配列。"
            "入力が変化したか同定できない場合は範囲検証を再実行する。"
            "計画なしはplans:[]。保存済みplansはcommands:[]とsaved:ABS、延期wisはcommands:[]。"
            "lane_started_atは省略可。省略すると所有登録の開始時刻を使う。plans/wisのargvの"
            "{{integrated_head_short}}・{{completed_at}}・{{lane_seconds}}と{{expand-file:ABS}}を確定値で展開する。"
            "実装なしのplans/wisにはno_merge:trueを指定する。"
        ),
    )
    integrate_parser.add_argument(
        "--no-merge",
        action="store_true",
        help=(
            "Gitを変更せず計画保存・WI終了だけ行う。"
            "他レーンが統合済みの成果は、実際にレビューしたHEADを--reviewed-headへ渡す"
            "（レーンの履歴にあり統合先にも含まれていれば現在HEADと異なってよく、manifestのverificationは実行しない）。"
        ),
    )
    integrate_parser.add_argument(
        "--restart-review",
        action="store_true",
        help="Git統合前の入力是正から再開し、最新統合先へ追随する。同条件成功を再利用し、必要な検証後に統合する。",
    )
    integrate_parser.add_argument(
        "--check-only",
        action="store_true",
        help=(
            "統合と同じ判定で入力（manifest、WI集合、承認HEAD、WI: trailer）だけを確かめ、"
            "所有登録・統合先・レーンのbranchを変えない。統合準備の報告の前に使う。"
            "合格すると統合時に実行するリポジトリの検証のargvをproject_verificationで返す。"
        ),
    )
    integrate_parser.add_argument(
        "--session-id",
        help="所有登録のsession（atk lane createの所有session）。省略すると--recordの所有登録のsession_idを使う。",
    )
    integrate_parser.add_argument(
        "--amend-finalization", action="store_true", help="全計画・WIの集合を変えずに、未完了の最終化操作のargvを補完する。"
    )
    integrate_parser.add_argument(
        "--writer-session",
        action="append",
        default=None,
        help=(
            "判定が数える稼働中の担当（レーンの作業ツリーをcwdとし、書き込む役割か宣言の無い起動）のうち、統合に合意した担当のsession。"
            "呼出元とその委譲元の連鎖、explore、書き込まない役割の担当は指定しなくても数えない。複数指定可能。"
        ),
    )


def _without_execution_conditions(value: object) -> object:
    if isinstance(value, dict):
        return {key: _without_execution_conditions(item) for key, item in value.items() if key != "execution_conditions"}
    if isinstance(value, list):
        return [_without_execution_conditions(item) for item in value]
    return value


def _print_result(result: object) -> None:
    print(json.dumps(_without_execution_conditions(result), ensure_ascii=False))


def dispatch(args: argparse.Namespace) -> int:
    if args.lane_subcommand == "delete" and getattr(args, "list", False):
        try:
            listed = _lane_records.list_resources(args.session_id)
            if getattr(args, "repo", None):
                records = listed if args.session_id is None else _lane_records.list_resources()
                if records["errors"]:
                    paths = "、".join(str(item["record_path"]) for item in records["errors"])
                    raise ValueError(f"所有登録を確認できないため登録外候補を分類しない: {paths}")
                listed["orphan_candidates"] = _lane_cleanup.classify_orphans(
                    args.repo.resolve(), records["records"], caller=pathlib.Path.cwd()
                )
            _print_result(listed)
            return 1 if listed["errors"] else 0
        except (OSError, ValueError) as error:
            outcome.report_failure(str(error), next_action="指定したリポジトリと所有登録の保存先・読取権限を確認する")
            return 2
    if args.lane_subcommand == "merge-release":
        return _lane_release.dispatch(args)
    if args.lane_subcommand == "report":
        return _lane_report.dispatch(args)
    if args.lane_subcommand == "integrate" and args.session_id is None:
        # 統合を委譲された担当の実行環境のsessionは、レーンを作った所有sessionと異なる。  pyfltr: allow-comment
        args.session_id = _lane_integration.record_owner(args.record)
    session_id = args.session_id or _lane_records.current_session_id()
    if session_id is None:
        outcome.report_failure("所有sessionを解決できない", next_action="--session-idで作成したsessionを指定する")
        return 2
    try:
        if args.lane_subcommand == "create":
            result = _lane_create.create(args, session_id)
        elif args.lane_subcommand == "integrate":
            result = _lane_integration.integrate(args, session_id)
        elif args.lane_subcommand == "recover":
            result = _lane_cleanup.recover(session_id, args.lane, suspend=args.suspend)
        else:
            retire = getattr(args, "retire_integrated", False)
            if retire and not args.session_id:
                raise ValueError("--retire-integratedには終了確認済みの--session-idが必要")
            discard = getattr(args, "discard", False)
            if discard and not (args.session_id or args.lane):
                raise ValueError("--discardには不要と確定した対象の--session-idか--laneが必要")
            caller = pathlib.Path.cwd()
            repo = getattr(args, "repo", None)
            finished_session = bool(args.session_id and repo is not None)
            base = None
            if repo is None and not args.session_id:
                for entry in _lane_records.list_resources(session_id)["records"]:
                    record = entry["record"]
                    target = pathlib.Path(record["repo"])
                    if _lane_records.path_absent(target):
                        continue
                    if any(caller.is_relative_to(path) for path in _lane_records.worktrees(target)):
                        repo = pathlib.Path(_lane_records.git(caller, "rev-parse", "--show-toplevel"))
                        base = record["base_branch"]
                        break
            if repo is not None:
                repo = repo.resolve()
                base = base or _lane_records.git(repo, "symbolic-ref", "--short", "HEAD")
            only = None
            if args.lane:
                if not _lane_records.LANE.fullmatch(args.lane):
                    raise ValueError("レーンは選定の割当識別子（lane-NNかlane-<先頭WIのID>）で指定する")
                only = _lane_records.session_directory(session_id) / f"{args.lane}.json"
                if not only.is_file():
                    raise ValueError(f"指定したレーンの登録が無い: {args.lane}")
            result = _lane_cleanup.cleanup_session(
                session_id, only=only, retire_integrated=retire or finished_session, discard=discard
            )
            if only is None:
                # レーンの下位担当が残した試行も、同じ終了の機会に試行の判定で回収する。  # pyfltr: allow-comment
                result["trials"] = _trial_worktree.retry()
            if repo is not None and base is not None and only is None:
                result["orphans"] = _lane_cleanup.cleanup_orphans(repo, f"refs/heads/{base}", caller)
                if result.get("result_path"):
                    _lane_records.save(pathlib.Path(result["result_path"]), result)
        shown = result
        if args.lane_subcommand == "create" and is_agent_environment():
            keys = ("session_id", "lane", "record_path", "worktree", "branch", "base_branch", "initial_head", "ready", "reused")
            shown = {key: result[key] for key in keys}
            if "integration_worktree" in result:
                shown["integration_worktree"] = result["integration_worktree"]
            shown["display_lane"] = _lane_records.display_lane(result)
            prepare = result.get("procedure_results", {}).get("prepare")
            if prepare:
                path_keys = ("record_path", "stdout_path", "stderr_path")
                shown["prepare"] = {key: prepare[key] for key in path_keys if key in prepare}
        _print_result(shown)
        if result.get("target_advanced"):
            outcome.report_warning(
                f"統合先が準備の時点から進んだ: {result['target_advanced']['actual']}", next_action=result["next_action"]
            )
            return 1
        if result.get("retained"):
            if args.lane_subcommand == "recover":
                outcome.report_warning(
                    "回復できない登録を保持した", next_action="retainedの理由を解消し同じlane recoverを再実行してください"
                )
            else:
                outcome.report_warning(
                    "未回収のレーン資源を保持した", next_action="result_pathの理由を解消し同じlane deleteを再実行してください"
                )
            return 1
        for missing in result.get("missing", []):
            outcome.report_warning(
                f"実体の無いレーン登録を回収した: lane={missing['lane']}, last_head={missing['last_head']}",
                next_action="消失の原因を確認し、統合されていない成果があれば記録したHEADから復元してください",
            )
        outcome.report_success("レーン資源の操作が完了した", outcome.ResultKind.VALUE_OUTPUT)
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, managed_temp.ManagedTempError) as error:
        if isinstance(error, IntegrationStepError):
            _print_result(error.result)
        outcome.report_failure(str(error), next_action="入力と所有記録、残った資源を確認して同じ操作を再実行してください")
        return 2
