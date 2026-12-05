import pathlib
from typing import Any

lazy from agent_toolkit._atk import help_text as _atk_help
lazy from agent_toolkit._atk.loop import cli as _loop_cli
lazy from agent_toolkit._atk.wi import process_loop_env as _process_loop_env


def _add_mq_process_loop_parser(sub: Any) -> None:
    check_alerts = _atk_help.add_command(sub, "check-alerts", **_atk_help.HELP["atk wi check-alerts"])
    check_alerts.add_argument(
        "--target-repo",
        metavar="LOCAL_WORKTREE",
        default=None,
        help="CI監視対象のローカルGit作業ツリー。省略時は現在の作業ツリーを使う。",
    )
    check_alerts.set_defaults(_target_repo_resolved_by_consumer=True)
    check_alerts.add_argument(
        "--forge",
        choices=("auto", "github", "gitlab"),
        default="auto",
        help="CI取得先。autoはgithub.comならGitHub、それ以外はGitLabを使う。",
    )
    check_alerts.add_argument(
        "--periodic",
        action="store_true",
        help="GitLabのCI、または取込を有効にしたGitHubのCIとIssue・PRを定期確認する。",
    )
    loop = _atk_help.add_command(sub, "process-loop", **_atk_help.HELP["atk wi process-loop"])
    loop.set_defaults(_target_repo_multiple=False, _target_repo_allow_all=False, _target_repo_resolved_by_consumer=True)
    loop.add_argument("--once", action="store_true", help="1セッションを起動して、終了後に再起動せず終了する。")
    loop.add_argument("--cli-subscription", action="store_true", help="統括CLIをサブスクリプション接続だけで起動する。")
    loop.add_argument("--no-alerts", action="store_true", help="巡回中のCIおよびIssue・PRの定期確認を停止する。")
    loop.add_argument(
        "--alert-interval",
        metavar="SECONDS",
        type=_process_loop_env.positive_alert_interval,
        default=_process_loop_env.DEFAULT_ALERT_INTERVAL,
        help="定期確認の間隔を正の整数秒で指定する。既定は1800秒。",
    )
    loop_sub = _atk_help.add_subcommands(loop, dest="process_loop_subcommand", required=False)
    resume = _atk_help.add_command(loop_sub, "resume", **_atk_help.HELP["atk wi process-loop resume"])
    resume.add_argument(
        "value", nargs="?", metavar="ID", help="再開する会話ID。Claude Codeでは必須。省略できる実行系では会話選択画面を開く。"
    )
    resume.add_argument(
        "--migrate-state-home", metavar="ABSOLUTE_DIR", help="正式に切り替える移行先の状態ホームの絶対パス。会話IDが必須。"
    )
    _atk_help.add_command(loop_sub, "resume-cancel", **_atk_help.HELP["atk wi process-loop resume-cancel"])
    rotate = _atk_help.add_command(loop_sub, "rotate", **_atk_help.HELP["atk wi process-loop rotate"])
    rotate.add_argument("--handoff-file", required=True, type=pathlib.Path, help="引き継ぎ記録の絶対パス。")
    _atk_help.add_command(loop_sub, "abort", **_atk_help.HELP["atk wi process-loop abort"])
    _atk_help.add_command(loop_sub, "abort-cancel", **_atk_help.HELP["atk wi process-loop abort-cancel"])
    _atk_help.add_command(loop_sub, "status", **_atk_help.HELP["atk wi process-loop status"])
    _atk_help.add_command(loop_sub, "run", **_atk_help.HELP["atk wi process-loop run"]).add_argument(
        "--select",
        action="store_true",
        help="選定・公開・リリース・反映を動かす。省略すると観測と報告だけで、担当を起動しない。",
    )
    _loop_cli.build_decision_submit_parser(
        _atk_help.add_command(loop_sub, "decision-submit", **_atk_help.HELP["atk wi process-loop decision-submit"])
    )
    instruct = _atk_help.add_command(loop_sub, "instruct", **_atk_help.HELP["atk wi process-loop instruct"])
    instruct.add_argument(
        "body",
        nargs="?",
        metavar="BODY",
        help="稼働中の巡回会話へ次のツール実行後に届け、無ければ次に起動する1会話へ渡す追加指示の本文。",
    )
    instruct.add_argument(
        "--body-file",
        type=pathlib.Path,
        default=None,
        help="追加指示の本文を書いたUTF-8のファイル。BODYと同時には指定できない。",
    )
    instruction_origin = instruct.add_mutually_exclusive_group()
    instruction_origin.add_argument("--from-user", action="store_true", help="ユーザーが対話端末で直接入力する。")
    instruction_origin.add_argument("--from-agent", metavar="ACTION", help="送信元が使ったスキルまたは処理の名前。")
    instruct.add_argument("--sender-session", metavar="ID", help="環境から取得できない場合に指定する送信元自身の会話ID。")
    _atk_help.add_command(loop_sub, "instruct-cancel", **_atk_help.HELP["atk wi process-loop instruct-cancel"])
    wait = _atk_help.add_command(loop_sub, "wait", **_atk_help.HELP["atk wi process-loop wait"])
    wait.add_argument(
        "--timeout",
        metavar="SECONDS",
        type=float,
        default=1800,
        help="待機の上限秒数。既定と上限は1800秒。",
    )


def _add_mq_submit_parser(sub: Any) -> None:
    submit = _atk_help.add_command(sub, "submit", **_atk_help.HELP["atk wi submit"])
    operation = submit.add_mutually_exclusive_group(required=True)
    operation.add_argument("--request-file", type=pathlib.Path, help="自己完結した受付JSONのUTF-8ファイル")
    operation.add_argument("--show", metavar="REQUEST_ID", help="受付と同じ実行の処置・未報告を照会する")
    operation.add_argument("--finish", type=pathlib.Path, help="投入専用セッションの要求ごとの結果JSON")
    operation.add_argument("--resume", metavar="REQUEST_ID", help="同じ受付とrun_idの未完了工程を独立監督へ再移管する")
