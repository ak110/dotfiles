from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import time
import typing

lazy import psutil

from agent_toolkit._atk import help_text, lane_workers, managed_temp, outcome, run_command
from agent_toolkit._atk import lane_cleanup as _lane_cleanup
from agent_toolkit._atk import lane_create as _lane_create
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk import lane_submit as _lane_submit
from agent_toolkit._atk import trial_worktree as _trial_worktree
from agent_toolkit._atk.environment import is_agent_environment
from agent_toolkit._atk.lane_create import prepare as _prepare
from agent_toolkit._atk.lane_integration_steps import IntegrationStepError, verification_summary
from agent_toolkit._atk.lane_records import SESSION_ENV, current_session_id, list_resources
from agent_toolkit._atk.lane_records import git as _git
from agent_toolkit._atk.managed_temp import permissions as temp_permissions
from agent_toolkit._atk.run_command import atk_script as _atk_script
from agent_toolkit._atk.worktree_usage import process_activity as _process_activity
from agent_toolkit._atk.worktree_usage import session_activity as _session_activity
from agent_toolkit._atk.worktree_usage import worktree_activity as _worktree_activity
from agent_toolkit._common import published_distribution
from agent_toolkit._common.next_action import for_error
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command

__all__ = [
    "SESSION_ENV",
    "_atk_script",
    "_git",
    "_prepare",
    "_process_activity",
    "_session_activity",
    "_worktree_activity",
    "current_session_id",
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
        help="作業ツリーの最上位（ベアリポジトリではリポジトリ自身）の絶対パス。--base-branchと一緒に指定する。",
    )
    target.add_argument(
        "--integration-worktree", type=pathlib.Path, help="チェックアウト中のブランチを使う統合先worktreeの絶対パス。"
    )
    create_parser.add_argument("--base-branch", help="--repoを指定した時の統合先ブランチ。")
    create_parser.add_argument(
        "--lane", required=True, help="割当識別子。lane-NNは同じ番号、lane-<先頭WIのID>は最小の空き番号に作成する。"
    )
    create_parser.add_argument(
        "--wi",
        action="append",
        required=True,
        metavar="WI",
        help=("割り当てるWIのファイル名（反復可）。再実行では割当の全件を渡し、足すか減らすとその割当に変わる。"),
    )
    create_parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "同じホストの別のセッションが処理中のWIを、--wiを減らして割当から外す時に使う。"
            "作業ツリーで担当が動いていれば拒否する。"
        ),
    )
    create_parser.add_argument(
        "--reason",
        metavar="TEXT",
        default=None,
        help="--forceを使う理由。",
    )
    create_parser.add_argument(
        "--subscription-only",
        choices=("claude", "codex", "none"),
        help=(
            "余った利用枠で進めるレーンにする。担当は指定した製品のAPIクレジットとサブスクリプションの枠だけで動き（従量課金は使わない）、"
            "割り当ての表は通常のWIをこのレーンへ足さない。上限は通常のレーンと別に数え、名前はimprovement-lane-01から付ける。WIを足す時は省略できる。余り枠のレーンに別の製品を指定すると、担当がいない時に限り、続きをその製品で進めるよう替える。`none`を指定すると、担当がいない時に限り余り枠の指定を外して通常のレーンへ移す（通常のレーンには後から付けられない）。"
        ),
    )
    create_parser.add_argument("--branch", help="専用ブランチ名。省略すると統合先ブランチと割当識別子から決める。")
    create_parser.add_argument(
        "--worktree", type=pathlib.Path, help="作成先の絶対パス。省略すると主作業ツリーの固定作成先を使う。"
    )
    create_parser.add_argument(
        "--commands-file",
        type=pathlib.Path,
        help=(
            "固有の準備手順（create・prepare・deleteのargvと、任意のprepare_outputs）のJSONの絶対パス。"
            "省略した新しい割当では、基点にscripts/lane-commands.jsonがあればそれを使う。"
        ),
    )
    create_parser.add_argument(
        "--timeout",
        type=_lane_records.positive_timeout,
        default=_lane_records.DEFAULT_TIMEOUT,
        help="固有の手順とWIの採否の操作の上限秒数。省略すると600秒。",
    )
    create_parser.add_argument("--session-id", help="操作するセッション。省略すると実行環境から解決する。")
    list_parser = help_text.add_command(children, "list", **help_text.HELP["atk lane list"])
    list_parser.add_argument(
        "--repo",
        type=pathlib.Path,
        help="統合先worktreeの絶対パス。その統合先の割当だけを返す。--summaryを付けなければ、登録外の資源の候補も返す。",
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
        "--session-id", help="操作するセッション。割当のWIの所有者と照合する。省略すると実行環境から解決する。"
    )
    delete_parser.add_argument(
        "--lane",
        help="回収する1つの割当識別子（lane-<先頭WIのID>）か表示番号（lane-NN）。省略すると全ての割当の登録を判定して回収する。",
    )
    delete_parser.add_argument(
        "--record",
        type=pathlib.Path,
        help="回収する1つの登録の絶対パス（`--list`のrecord_path）。同じ統合先に同じ割当識別子の登録が複数ある時に使う。",
    )
    delete_parser.add_argument(
        "--list", action="store_true", help="割当の登録を読み、削除しない。--repoを付けなければ全ての統合先の分を返す。"
    )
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
        "--repo",
        type=pathlib.Path,
        help=(
            "統合先worktreeの絶対パス。--laneと併せると、その統合先の割当に限定する（同じ割当識別子が複数のリポジトリにある時に要る）。"
            "--listでは、その統合先の割当だけを返し、--summaryを付けなければ登録外の資源の候補も返す。--orphanでは回収する資源の統合先にする。"
        ),
    )
    delete_parser.add_argument(
        "--orphan",
        action="append",
        metavar="TARGET",
        help=(
            "回収する登録外の資源（反復可）。--repoと併せ、`atk lane list --repo`のorphan_candidatesから選んだ"
            "worktreeの絶対パス（専用のブランチも消す）か、worktreeのないブランチの名前を渡す。"
            "取り込んでいない成果、変更、無視対象のファイル、使用中の資源があれば保持する。"
        ),
    )
    delete_parser.add_argument(
        "--discard",
        action="store_true",
        help=(
            "--laneか--recordで指定した割当を不要と確定した時に、未取り込みのコミット、未コミット・未追跡の変更、"
            "生成物を退避せずに捨てて回収する。割当のWIを別のセッションが所有する時、稼働中の担当、主・統合先のworktree、"
            "upstreamを設定したブランチ、ロックは保持する。"
            "同じworktreeかブランチを別の登録が指す時は、指定した登録だけを外してworktreeと共有のブランチを残す。"
            "成果を引き継ぐ場合は使わず、同じ割当識別子でatk lane createを実行する。"
        ),
    )
    delete_parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "--laneか--recordで指定した割当について、コマンドの誤検出や破損登録などで回収が停止した時に、"
            "うっかり対策（未処置WI・稼働プロセス誤検出・作業ツリーのブランチの不一致・他登録の読取エラー・破損登録）を警告へ降格して回収・登録解放する。"
            "主・呼出元・統合先のworktree、共有・upstream付きブランチ、同一ホストの他のセッションがWIを所有中（foreign_leases）の保護は維持する。"
            "未取り込みの成果を捨てる場合は--discardも併用する。"
        ),
    )
    delete_parser.add_argument(
        "--reason",
        metavar="TEXT",
        default=None,
        help="--forceを指定する任意の理由（誤検出や手動回復の経緯など）。",
    )
    delete_parser.add_argument(
        "--suspend",
        action="store_true",
        help=(
            "--laneで指定した部分取り込み済みの割当を中断し、ブランチと登録を残して作業ツリーだけを外し、番号を空ける。"
            "同じ引数のatk lane createで再開する。"
        ),
    )
    _lane_submit.build_parser(help_text.add_command(children, "submit", **help_text.HELP["atk lane submit"]))
    for name in ("queue", "land", "unqueue"):
        queued = help_text.add_command(children, name, **help_text.HELP[f"atk lane {name}"])
        queued.add_argument(
            "--worktree",
            type=pathlib.Path,
            default=None,
            help="対象リポジトリの作業ツリー。landでは候補をチェックアウトした作業ツリー。省略すると現在の場所。",
        )
        queued.add_argument("--target-branch", required=name != "queue", help="統合先ブランチ。")
        queued.set_defaults(session_id=None)
        if name == "land":
            queued.add_argument("--base", required=True, help="候補を作った時の統合先の完全OID（atk lane queueのbase）。")
            queued.add_argument(
                "--branch",
                action="append",
                required=True,
                help="候補に入れたブランチ。マージキューのentriesのbranch。複数回指定可。",
            )
        elif name == "unqueue":
            queued.add_argument("--branch", required=True, help="マージキューから外して担当へ戻すブランチ。")
            queued.add_argument(
                "--reason-file", type=pathlib.Path, required=True, help="戻す理由と、失敗の説明・証拠の所在を書いたファイル。"
            )


def _without_execution_conditions(value: object) -> object:
    if isinstance(value, dict):
        return {key: _without_execution_conditions(item) for key, item in value.items() if key != "execution_conditions"}
    if isinstance(value, list):
        return [_without_execution_conditions(item) for item in value]
    return value


def _with_verification_summary(result: dict[str, typing.Any]) -> dict[str, typing.Any]:
    lines = verification_summary(result)
    return {"verification_summary": lines, **result} if lines else result


def _print_result(result: object) -> None:
    print(json.dumps(_without_execution_conditions(result), ensure_ascii=False))


def dispatch(
    args: argparse.Namespace,
    *,
    send: typing.Callable[..., dict[str, typing.Any]],
    notify: typing.Callable[[str], object],
) -> int:
    # マージキューの担当は変更が並ぶ間ずっと動き、起動した時の配布物を使い続ける。
    # 取り込みの修正が次の1回から効くように、この3つだけは公開中の配布物で動かす。 pyfltr: allow-comment(判断の理由)
    if args.lane_subcommand in {"queue", "land", "unqueue"} and (
        newer := published_distribution.newer_than_copy(pathlib.Path(__file__).resolve().parents[2])
    ):
        return published_distribution.restart_in_foreground(newer, sys.argv[1:])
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
                listed["records"] = [item for item in listed["records"] if _lane_cleanup.belongs_to(item["record"], args.repo)]
            _print_result(listed)
            return 1 if listed["errors"] else 0
        except (OSError, ValueError) as error:
            outcome.report_failure(str(error), next_action=for_error(error))
            return 2
    callers = _lane_records.caller_sessions(args.session_id)
    try:
        if args.lane_subcommand == "create":
            result = _lane_create.create(args, callers)
            if result["reused"] and result["started_wis"]:
                result["notification"] = lane_workers.notify_started(result, args.session_id, send)
        elif args.lane_subcommand == "submit":
            result = _lane_submit.submit(args, callers, notify=notify)
        elif args.lane_subcommand in {"queue", "land", "unqueue"}:
            from agent_toolkit._atk import lane_merge_queue

            tree = (args.worktree or pathlib.Path.cwd()).resolve(strict=True)
            if args.lane_subcommand == "queue":
                result = typing.cast(dict[str, typing.Any], lane_merge_queue.queue(tree, args.target_branch))
            elif args.lane_subcommand == "land":
                result = lane_merge_queue.land(tree, args.target_branch, base=args.base, chosen=args.branch)
            else:
                reason = args.reason_file.read_text(encoding="utf-8")
                result = lane_merge_queue.return_entry(tree, args.target_branch, branch=args.branch, reason=reason)
        elif args.suspend:
            if args.lane is None or args.discard or args.force or args.orphan:
                raise ValueError(Check.MISTAKE.explain("--suspendは--laneと指定し、ほかの回収の指定と併用しない"))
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
                target = _lane_records.find_lane(args.lane, args.repo.resolve() if args.repo else None, record_option=True)
            elif args.record is not None:
                target = _lane_records.registered_path(args.record)
            if args.orphan:
                if args.repo is None or target is not None:
                    raise ValueError(Check.MISTAKE.explain("--orphanは--repoと指定し、--lane・--recordと併用しない"))
                result = _lane_cleanup.cleanup_orphans(args.repo.resolve(), args.orphan, pathlib.Path.cwd())
            elif args.repo is not None and target is None:
                raise ValueError(Check.MISTAKE.explain("--repoは--lane・--orphan・--listのどれかと併せて指定する"))
            else:
                result = _lane_cleanup.cleanup(callers, target=target, discard=args.discard, force=force, reason=reason)
                if target is None:
                    result["trials"] = _trial_worktree.retry()
        shown = result
        if args.lane_subcommand == "create" and is_agent_environment():
            keys = ("lane", "record_path", "worktree", "branch", "base_branch", "initial_head", "ready", "reused")
            shown = {key: result[key] for key in keys}
            claim_keys = ("started_wis", "not_started_wis", "dropped_wis", "returned_wis", "notification")
            shown |= {key: result[key] for key in (*claim_keys, "subscription_only") if result.get(key)}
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
                f"統合先が進み続けている: {result['target_advanced']['actual']}",
                next_action="同じ`atk lane submit`を再実行してください",
            )
            return 1
        if result.get("retained"):
            if getattr(args, "suspend", False):
                outcome.report_warning(
                    "中断できない登録を保持した",
                    next_action="retainedの理由を解消し同じ`atk lane delete --suspend`を再実行してください",
                )
            else:
                outcome.report_warning(
                    "未回収のレーン資源を保持した", next_action="retainedの理由を解消し同じlane deleteを再実行してください"
                )
            return 1
        for missing in result.get("missing", []):
            outcome.report_warning(
                f"実体の無いレーン登録を回収した: lane={missing['lane']}, last_head={missing['last_head']}",
                next_action="消失の原因を確認し、取り込まれていない成果があれば記録したHEADから復元してください",
            )
        if result.get("merge_verification_required"):
            head_oid = result["merge_verification_required"]
            outcome.report_warning(
                f"統合先をレーンへマージした（新HEAD: {head_oid}）ため、未検証のまま統合先を更新していない",
                next_action=result["next_action"],
            )
            return 1
        if removed := result.get("removed_foreign_wis"):
            suffix = f"。理由: {result['removal_reason']}" if result.get("removal_reason") else ""
            print(f"{outcome.INFO_PREFIX}別の会話が処理中のWIを割当から外した: {'、'.join(removed)}{suffix}", file=sys.stderr)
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
        outcome.report_failure(
            str(error), next_action=for_error(error, hint="登録と残った資源は`atk lane list`で確かめられます")
        )
        return 2
