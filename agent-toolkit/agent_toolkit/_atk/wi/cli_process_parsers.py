import pathlib
from typing import Any

lazy from agent_toolkit._atk import help_text as _atk_help
lazy from agent_toolkit._atk.loop import cli as _loop_cli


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
    loop = _atk_help.add_command(sub, "process-loop", **_atk_help.HELP["atk wi process-loop"])
    loop.set_defaults(_target_repo_multiple=False, _target_repo_allow_all=False, _target_repo_resolved_by_consumer=True)
    loop_sub = _atk_help.add_subcommands(loop, dest="process_loop_subcommand", required=False, show_help_when_missing=True)
    _loop_cli.build_run_parser(_atk_help.add_command(loop_sub, "run", **_atk_help.HELP["atk wi process-loop run"]))
    _atk_help.add_command(loop_sub, "status", **_atk_help.HELP["atk wi process-loop status"])
    _loop_cli.build_snapshot_parser(
        _atk_help.add_command(loop_sub, "snapshot", **_atk_help.HELP["atk wi process-loop snapshot"])
    )
    _loop_cli.build_tell_parser(_atk_help.add_command(loop_sub, "tell", **_atk_help.HELP["atk wi process-loop tell"]))
    _loop_cli.build_handoff_parser(_atk_help.add_command(loop_sub, "handoff", **_atk_help.HELP["atk wi process-loop handoff"]))
    _loop_cli.build_exec_parser(_atk_help.add_command(loop_sub, "exec", **_atk_help.HELP["atk wi process-loop exec"]))
    _loop_cli.build_judgment_parser(
        _atk_help.add_command(loop_sub, "judgment", **_atk_help.HELP["atk wi process-loop judgment"])
    )
    _loop_cli.build_periodic_done_parser(
        _atk_help.add_command(loop_sub, "periodic-done", **_atk_help.HELP["atk wi process-loop periodic-done"])
    )
    _atk_help.add_command(loop_sub, "stop", **_atk_help.HELP["atk wi process-loop stop"])


def _add_mq_submit_parser(sub: Any) -> None:
    submit = _atk_help.add_command(sub, "submit", **_atk_help.HELP["atk wi submit"])
    operation = submit.add_mutually_exclusive_group(required=True)
    operation.add_argument("--request-file", type=pathlib.Path, help="自己完結した受付JSONのUTF-8ファイル")
    operation.add_argument("--show", metavar="REQUEST_ID", help="受付と同じ実行の処置・保存済みWIの対応を照会する")
    operation.add_argument("--finish", type=pathlib.Path, help="投入専用セッションの要求ごとの結果JSON")
    operation.add_argument(
        "--resume", metavar="REQUEST_ID", help="同じ受付とrun_idの未完了工程を独立したスーパーバイザーへ再移管する"
    )
    operation.add_argument(
        "--watch",
        metavar="REQUEST_ID",
        help="受付の実行が利用上限の解除待ちに入るか、終わるまで待って照会結果を返す",
    )
    submit.add_argument("--seen", metavar="WAIT_ID", help="--watchで報告済みの解除待ちの`run.wait.id`。同じ待機では返らない")
