from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import time
import typing
from collections.abc import Callable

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
from agent_toolkit._atk.lane_create import prepare as _prepare
from agent_toolkit._atk.lane_integration_steps import RESUME_WITHOUT_RESTART_REVIEW, IntegrationStepError, verification_summary
from agent_toolkit._atk.lane_integration_steps import atk_script as _atk_script
from agent_toolkit._atk.lane_records import SESSION_ENV, current_session_id, list_resources
from agent_toolkit._atk.lane_records import git as _git
from agent_toolkit._atk.managed_temp import permissions as temp_permissions
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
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
    target.add_argument(
        "--repo",
        type=pathlib.Path,
        help="作業ツリーの最上位（bare repoではrepo自身）の絶対パス。--base-branchと一緒に指定する。",
    )
    target.add_argument(
        "--integration-worktree", type=pathlib.Path, help="チェックアウト中のbranchを使う統合先worktreeの絶対パス。"
    )
    create_parser.add_argument("--base-branch", help="--repoを指定した時の統合先branch。")
    create_parser.add_argument(
        "--lane", required=True, help="選定の割当識別子。lane-NNは同じ番号、lane-<先頭WIのID>は最小の空き番号に作成する。"
    )
    allocation = create_parser.add_mutually_exclusive_group(required=True)
    allocation.add_argument(
        "--selection-file", type=pathlib.Path, help="割当のWIと統合状態を読む選定YAML（単回のprocess-wi）。"
    )
    allocation.add_argument(
        "--wi",
        action="append",
        metavar="WI",
        help=(
            "選定YAMLを使わない時（process-loop）に割り当てるWIのファイル名。反復指定する。再実行では割当の全件を渡す。"
            "既存の割当を全て含めて増やすか、他のセッションがリース中のWI等を外して縮小すると、統合準備中・最終化済みのレーンでも"
            "branchを動かさずに割当だけを更新する（同一ホストの他のセッションがリース中のWIを外す場合は稼働がないことを確認して--forceを付ける）。"
        ),
    )
    create_parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "同一ホストの他のセッションがリース中のWIを--wiの縮小で割当から外す時に指定する。"
            "作業ツリーに稼働中の担当・プロセスがない場合に限り許可する（統合途中や新--wiに他のセッションのリースが残る場合は拒否）。"
        ),
    )
    create_parser.add_argument(
        "--reason",
        metavar="TEXT",
        default=None,
        help="--forceを指定する任意の理由（他のセッションがリース中のWIを割当から外す経緯など）。",
    )
    create_parser.add_argument("--branch", help="専用branch名。省略すると統合先branchと割当識別子から決める。")
    create_parser.add_argument(
        "--worktree", type=pathlib.Path, help="作成先の絶対パス。省略すると主作業ツリーの固定作成先を使う。"
    )
    create_parser.add_argument(
        "--commands-file",
        type=pathlib.Path,
        help="統合先の基点にscripts/lane-commands.jsonがある新規割当では必須。開発手順で指定されたJSONの絶対パス。"
        "WI追加だけなら省略する。create・prepare・deleteのargvと、任意のprepare_outputs（準備が再生成するworktree相対パスの配列）を持つJSON。",
    )
    create_parser.add_argument(
        "--timeout",
        type=_lane_records.positive_timeout,
        default=600,
        help="固有手順・timeoutの無いhook・統合の最終化操作の正の上限秒数。省略すると600秒。",
    )
    create_parser.add_argument(
        "--session-id", help="操作するセッション。割当のWIのリースと照合する。省略すると実行環境から解決する。"
    )
    list_parser = help_text.add_command(children, "list", **help_text.HELP["atk lane list"])
    list_parser.add_argument(
        "--repo",
        type=pathlib.Path,
        help="登録外資源の照会先。--summaryと併せると、その統合先の登録済み割当だけに限定する。",
    )
    list_parser.add_argument(
        "--summary",
        action="store_true",
        help=(
            "割当ごとの状態とatk lane deleteでの扱い（保持理由など）を読み取りだけで1件1行のJSONで返す"
            "（保持する割当は担当が稼働中かをworker_runningで、中断で番号を空けられる割当はcan_recover: trueで示す）。"
        ),
    )
    delete_parser = help_text.add_command(children, "delete", **help_text.HELP["atk lane delete"])
    delete_parser.add_argument(
        "--session-id", help="操作するセッション。割当のWIのリースと照合する。省略すると実行環境から解決する。"
    )
    delete_parser.add_argument(
        "--lane", help="回収する1つの割当識別子（lane-NNかlane-<先頭WIのID>）。省略すると全ての割当の登録を判定して回収する。"
    )
    delete_parser.add_argument(
        "--record",
        type=pathlib.Path,
        help="回収する1つの登録の絶対パス（`--list`のrecord_path）。同じ統合先に同じ割当識別子の登録が複数ある時に使う。",
    )
    delete_parser.add_argument("--list", action="store_true", help="全ての割当の登録を読み、削除しない。")
    delete_parser.add_argument(
        "--summary",
        action="store_true",
        help=(
            "--listと併せて指定する。割当ごとの状態とatk lane deleteでの扱い（保持理由など）を"
            "読み取りだけで1件1行のJSONで返す"
            "（保持する割当は担当が稼働中かをworker_runningで、中断で番号を空けられる割当はcan_recover: trueで示す）。"
        ),
    )
    delete_parser.add_argument(
        "--handoff-observation",
        action="append",
        metavar="WI",
        help=(
            "選定原本を持たない最終化済みの割当で、公開後の観測（延期adopt）を待つWIを割当から外してから回収する。"
            "--laneか--recordと組で反復指定可。WIの状態・リース・観測の記録は変えない。"
            "選定原本を持つ割当は`pick-wi-check --handoff-observation`を使う。"
        ),
    )
    delete_parser.add_argument(
        "--repo",
        type=pathlib.Path,
        help=(
            "統合先worktreeの絶対パス。--laneと併せると、その統合先の割当に限定する（同じ割当識別子が複数のリポジトリにある時に要る）。"
            "--laneを省くと登録外資源の照会先にする。"
        ),
    )
    delete_parser.add_argument(
        "--early",
        action="store_true",
        help=(
            "送信済みの証拠を引き継いだ後に、公開の検収を待たずに回収する。"
            "--laneか--recordで最終化した割当を指定する。未commit・未追跡の変更があれば保持する。"
            "送信と引き継ぎは呼出側で確かめる。"
        ),
    )
    delete_parser.add_argument(
        "--discard",
        action="store_true",
        help=(
            "--laneか--recordで指定した割当を不要と確定した時に、未統合のcommit、未commit・未追跡の変更、"
            "生成物を退避せずに捨てて回収する。割当のWIを別のセッションがリース中の時、稼働中の担当、主・統合先のworktree、"
            "upstreamを設定したbranch、ロックは保持する。"
            "同じworktreeかbranchを別の登録が指す時は、指定した登録だけを外してworktreeと共有のbranchを残す。"
            "成果を引き継ぐ場合は使わず、同じ割当識別子でatk lane createを実行する。"
        ),
    )
    delete_parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "--laneか--recordで指定した割当について、コマンドの誤検出や破損登録などで回収が停止した時に、"
            "うっかり対策（未処置WI・稼働プロセス誤検出・作業ツリーbranch不一致・他登録の読取エラー・破損登録）を警告へ降格して回収・登録解放する。"
            "主・呼出元・統合先のworktree、共有・upstream付きbranch、同一ホストの他のセッションがリース中（foreign_leases）の保護は維持する。"
            "未統合の成果を捨てる場合は--discardも併用する。"
        ),
    )
    delete_parser.add_argument(
        "--reason",
        metavar="TEXT",
        default=None,
        help="--forceを指定する任意の理由（誤検出や手動回復の経緯など）。",
    )
    for subname in ("recover", "suspend"):
        recover_parser = help_text.add_command(children, subname, **help_text.HELP[f"atk lane {subname}"])
        recover_parser.add_argument(
            "--session-id", help="操作するセッション。割当のWIのリースと照合する。省略すると実行環境から解決する。"
        )
        recover_parser.add_argument(
            "--lane",
            required=True,
            help="中断する割当識別子（lane-NNかlane-<先頭WIのID>）。部分統合済みの1割当を指定する。",
        )
        recover_parser.add_argument(
            "--repo",
            type=pathlib.Path,
            help="統合先worktreeの絶対パス。同じ割当識別子が複数のリポジトリにある時に、その統合先の割当に限定する。",
        )
    _lane_report.build_parser(help_text.add_command(children, "report", **help_text.HELP["atk lane report"]))
    release_parser = help_text.add_command(children, "merge-release", **help_text.HELP["atk lane merge-release"])
    release_parser.add_argument("--target-worktree", type=pathlib.Path, required=True, help="統合先worktreeの絶対パス。")
    release_parser.add_argument("--release-head", required=True, help="公開済みのリリースのcommitの完全OID。")
    release_parser.add_argument(
        "--upstream-head",
        help=(
            "省略可。取得済みの公開上流の完全OID。統合先が同じかfast-forwardできる場合だけ、そのOIDから取り込む。"
            "統合先が上流より先行するときは--accepted-headと一致する場合だけ受理する。"
        ),
    )
    release_parser.add_argument(
        "--accepted-head",
        help=(
            "省略可。--upstream-headと併用する。委譲元が同じpushに含めてよいと認めた未pushの統合を載せた統合先HEADの完全OID。"
            "HEADがこのOIDと一致し上流がその祖先なら、fast-forwardせずにその上へ取り込む。一致しなければ終了2。"
        ),
    )
    handoff = help_text.add_command(children, "handoff", **help_text.HELP["atk lane handoff"])
    handoff.add_argument(
        "--record",
        type=pathlib.Path,
        required=True,
        help="atk lane createまたはatk lane delete --listのrecord_path（絶対パス）。",
    )
    handoff.add_argument("--reviewed-head", required=True, help="検証と実行レビューを通したレーンの完全OID。")
    handoff.add_argument(
        "--result", required=True, type=pathlib.Path, help="全件に追記する実装・検証・レビュー結果の本文ファイル。"
    )
    handoff.add_argument("--unfinished", action="append", default=[], help="変更を外した未完のWI名。複数回指定可。")
    handoff.set_defaults(session_id=None)
    integrate_parser = help_text.add_command(children, "integrate", **help_text.HELP["atk lane integrate"])
    integrate_parser.add_argument("--record", type=pathlib.Path, required=True, help="atk lane createが返した登録の絶対パス。")
    integrate_parser.add_argument(
        "--candidate-record",
        type=pathlib.Path,
        metavar="PATH",
        help="オーケストレーターが使用を承認した、同じリポジトリ・統合先にある合成候補の登録。省略時は--recordの作業ツリー。",
    )
    integrate_parser.add_argument(
        "--reviewed-head",
        required=True,
        help=("受理済みレビュー対象HEAD（承認の後に統合先を取り込んだだけなら、取り込み後のHEAD）。"),
    )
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
            "計画なしはplans:[]。同じレーンで保存済みの計画を再びcommitで指定した場合は内容を照合し、"
            "一致すれば再利用する。保存後の更新は取得状態に応じて診断に示す手順で差分を照合し、commitする。"
            "保存済み計画はcommands:[]とsaved:ABS（private-notesのローカルHEADと計画本体・付属記録が一致する原本）で指定できる。延期wisはcommands:[]。"
            "lane_started_atは省略可。省略すると所有登録の開始時刻を使う。plans/wisのargvの"
            "{{integrated_head_short}}・{{completed_at}}・{{lane_seconds}}を確定値で展開する。"
            "{{expand-file:ABS}}はテンプレートABSへ確定値を展開したファイルの絶対パスへ置き換わるため、"
            "--note-fileなどファイルを受け取る引数に使う（--noteには使わない）。"
            "--note-fileへ直接渡したファイルの中身は置き換わらないため、参照を残すとadopt・rejectが拒否する。"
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
            "合格するとリポジトリの検証のargvをproject_verification、その検査名の内訳をproject_verification_checksで返す（--run-verificationの無い統合では担当が先に実行する）。"
        ),
    )
    # `atk lane run`だけが使う。検査を続けて実行し、名前を読む担当がいない。  # pyfltr: allow-comment
    integrate_parser.add_argument("--omit-check-names", action="store_true", help=argparse.SUPPRESS)
    integrate_parser.add_argument(
        "--session-id", help="操作するセッション。割当のWIのリースと照合する。省略すると実行環境から解決する。"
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
    integrate_parser.add_argument(
        "--run-verification",
        action="store_true",
        help=(
            "manifest.verificationとリポジトリのproject_verificationをatk lane integrate内で自動実行する。"
            "省略時は検証を自動実行せず、エージェントが事前実行した結果を前提に統合・最終化だけを行う。"
        ),
    )
    integrate_parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "コマンドの不具合や誤判定時に、うっかり対策のチェック（--reviewed-head不一致、WI: trailer欠落、"
            "input_digest不一致、選定原本の事前検査、稼働担当検出、merge後の未検証停止）を警告へ降格して続行する。"
            "--run-verificationを併用した場合もリポジトリの必須検査は実行し、失敗すれば統合を止める。"
            "未commit変更・レーン側の未追跡ファイル・統合の差分と衝突する統合先の未追跡ファイル・Git中断状態・統合先HEAD前進・ff不可・他のセッションのリース保護は維持する。"
        ),
    )
    integrate_parser.add_argument(
        "--reason",
        metavar="TEXT",
        default=None,
        help="--forceを指定する任意の理由（コマンドの誤動作や手動回復の経緯など）。",
    )


def _without_execution_conditions(value: object) -> object:
    if isinstance(value, dict):
        return {key: _without_execution_conditions(item) for key, item in value.items() if key != "execution_conditions"}
    if isinstance(value, list):
        return [_without_execution_conditions(item) for item in value]
    return value


def _with_verification_summary(result: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """検査ごとの終了コードの行を、統合の結果の先頭に置く。  pyfltr: allow-comment"""
    lines = verification_summary(result)
    return {"verification_summary": lines, **result} if lines else result


def _print_result(result: object) -> None:
    print(json.dumps(_without_execution_conditions(result), ensure_ascii=False))


def dispatch(args: argparse.Namespace, *, notify_owner: Callable[[str], bool] | None = None) -> int:
    if args.lane_subcommand == "list" or (args.lane_subcommand == "delete" and getattr(args, "list", False)):
        try:
            if getattr(args, "summary", False):
                callers = _lane_records.caller_sessions(getattr(args, "session_id", None))
                repo_filter = args.repo.resolve() if getattr(args, "repo", None) else None
                entries, has_indeterminate = _lane_cleanup.summarize_resources(callers, repo=repo_filter)
                for entry in entries:
                    _print_result(entry)
                return 1 if has_indeterminate else 0
            listed = _lane_records.list_resources()
            if getattr(args, "repo", None):
                if listed["errors"]:
                    paths = "、".join(str(item["record_path"]) for item in listed["errors"])
                    raise ValueError(Check.OWNER.explain(f"所有登録を確認できないため登録外候補を分類しない: {paths}"))
                listed["orphan_candidates"] = _lane_cleanup.classify_orphans(
                    args.repo.resolve(), listed["records"], caller=pathlib.Path.cwd()
                )
            _print_result(listed)
            return 1 if listed["errors"] else 0
        except (OSError, ValueError) as error:
            outcome.report_failure(str(error), next_action="指定したリポジトリと登録の保存先・読取権限を確認する")
            return 2
    if args.lane_subcommand == "merge-release":
        return _lane_release.dispatch(args)
    if args.lane_subcommand == "report":
        return _lane_report.dispatch(args, notify_owner=notify_owner)
    callers = _lane_records.caller_sessions(args.session_id)
    try:
        if args.lane_subcommand == "create":
            result = _lane_create.create(args, callers)
        elif args.lane_subcommand == "handoff":
            from agent_toolkit._atk import lane_handoff

            result = lane_handoff.handoff(args, callers)
        elif args.lane_subcommand == "integrate":
            if not getattr(args, "force", False) and getattr(args, "reason", None) is not None:
                raise ValueError(Check.MISTAKE.explain("--reasonは--forceと併せて指定する"))
            result = _lane_integration.integrate(args, callers)
        elif args.lane_subcommand in {"recover", "suspend"}:
            result = _lane_cleanup.recover(callers, args.lane, args.repo.resolve() if args.repo else None)
        else:
            if getattr(args, "summary", False):
                raise ValueError(Check.MISTAKE.explain("--summaryは--listと併せて指定する"))
            if args.lane is not None and args.record is not None:
                raise ValueError(Check.MISTAKE.explain("--laneと--recordはどちらか一方を指定する"))
            force = bool(getattr(args, "force", False))
            reason = (getattr(args, "reason", None) or "").strip() or None
            if not force and getattr(args, "reason", None) is not None:
                raise ValueError(Check.MISTAKE.explain("--reasonは--forceと併せて指定する"))
            if (args.discard or force) and args.lane is None and args.record is None:
                flag = "--force" if force else "--discard"
                raise ValueError(Check.MISTAKE.explain(f"{flag}には対象となる割当の--laneか--recordが必要"))
            target = None
            if args.lane is not None:
                target = _lane_records.find_lane(args.lane, args.repo.resolve() if args.repo else None)
            elif args.record is not None:
                target = _lane_records.registered_path(args.record)
            caller = pathlib.Path.cwd()
            if args.early and (target is None or args.discard or force or args.handoff_observation):
                raise ValueError(
                    Check.MISTAKE.explain(
                        "--earlyは--laneか--recordで指定し、--discard・--force・--handoff-observationと併用しない"
                    )
                )
            if args.handoff_observation:
                if target is None:
                    raise ValueError(
                        Check.MISTAKE.explain("--handoff-observationには観測を引き取る割当の--laneか--recordが必要")
                    )
                _lane_records.handoff_observations(target, set(args.handoff_observation))
            result = _lane_cleanup.cleanup(
                callers, target=target, discard=args.discard, force=force, reason=reason, early=args.early
            )
            if target is None:
                # レーンの下位担当が残した試行も、同じ機会に試行の判定で回収する。  # pyfltr: allow-comment
                result["trials"] = _trial_worktree.retry()
                if args.repo is not None:
                    repo = args.repo.resolve()
                    base = _lane_records.git(repo, "symbolic-ref", "HEAD")
                    result["orphans"] = _lane_cleanup.cleanup_orphans(repo, base, caller)
                    _lane_records.save(pathlib.Path(result["result_path"]), result)
        shown = _with_verification_summary(result) if args.lane_subcommand == "integrate" else result
        if args.lane_subcommand == "create" and is_agent_environment():
            keys = ("lane", "record_path", "worktree", "branch", "base_branch", "initial_head", "ready", "reused")
            shown = {key: result[key] for key in keys}
            claim_keys = ("started_wis", "not_started_wis", "dropped_wis", "returned_wis")
            shown |= {key: result[key] for key in claim_keys if result.get(key)}
            if "integration_worktree" in result:
                shown["integration_worktree"] = result["integration_worktree"]
            shown["display_lane"] = _lane_records.display_lane(result)
            prepare = result.get("procedure_results", {}).get("prepare")
            if prepare:
                path_keys = ("record_path", "stdout_path", "stderr_path")
                shown["prepare"] = {key: prepare[key] for key in path_keys if key in prepare}
        _print_result(shown)
        if dropped := result.get("dropped_wis"):
            outcome.report_warning(
                f"別の会話か場所が処理中のWIを割り当てから外した: {'、'.join(entry['reason'] for entry in dropped)}",
                next_action="外したWIは担当へ渡さず、所有が解けてから選び直してください",
            )
        if result.get("target_advanced"):
            outcome.report_warning(
                f"統合先が準備の時点から進んだ: {result['target_advanced']['actual']}", next_action=result["next_action"]
            )
            return 1
        if result.get("retained"):
            if args.lane_subcommand in {"recover", "suspend"}:
                outcome.report_warning(
                    "中断できない登録を保持した",
                    next_action=f"retainedの理由を解消し同じlane {args.lane_subcommand}を再実行してください",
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
        if result.get("merge_verification_required"):
            head_oid = result["merge_verification_required"]
            outcome.report_warning(
                f"統合先をレーンへmergeした（新HEAD: {head_oid}）ため、未検証のまま統合先を更新していない",
                next_action=result["next_action"],
            )
            return 1
        reason_suffix = f"（理由: {result['bypass_reason']}）" if result.get("bypass_reason") else ""
        for warning in result.get("bypass_warnings", []):
            outcome.report_warning(
                f"{warning}{reason_suffix}",
                next_action="バイパスした理由とコマンドの不具合を報告に残し、必要なら再発防止のAWIを起票してください",
            )
        outcome.report_success("レーン資源の操作が完了した", outcome.ResultKind.VALUE_OUTPUT)
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, managed_temp.ManagedTempError) as error:
        if isinstance(error, IntegrationStepError):
            _print_result(_with_verification_summary(error.result))
        next_action = "入力と登録、残った資源を確認して同じ操作を再実行してください"
        if isinstance(error, ActionableError):
            next_action = error.next_action
        elif args.lane_subcommand == "integrate" and args.restart_review and _git_integrated(args.record):
            next_action = RESUME_WITHOUT_RESTART_REVIEW
        outcome.report_failure(str(error), next_action=next_action)
        return 2


def _git_integrated(record_path: pathlib.Path) -> bool:
    try:
        integration = json.loads(record_path.read_text(encoding="utf-8")).get("integration") or {}
    except OSError, ValueError, AttributeError:
        return False
    return isinstance(integration, dict) and integration.get("phase") in {"git-integrated", "finalized"}
