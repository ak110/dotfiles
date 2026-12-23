from typing import Any

lazy from agent_toolkit._atk import help_text as _atk_help
lazy from agent_toolkit._atk.loop import cli as _loop_cli
lazy from agent_toolkit._atk.loop import tell_cli as _tell_cli


def _add_mq_process_loop_parser(sub: Any) -> None:
    check_alerts = _atk_help.add_command(sub, "check-alerts", **_atk_help.HELP["atk wi check-alerts"])
    check_alerts.add_argument(
        "--target-repo",
        metavar="LOCAL_WORKTREE",
        default=None,
        help="CI監視対象のローカルGit作業ツリー。省略時は現在の作業ツリーを使う。",
    )
    check_alerts.add_argument(
        "--configured-repos",
        action="store_true",
        help="巡回が有効で手元に作業ツリーがある全登録を確認する。--target-repoとは併用できない。",
    )
    check_alerts.set_defaults(_target_repo_resolved_by_consumer=True)
    check_alerts.add_argument(
        "--forge",
        choices=("auto", "github", "gitlab"),
        default="auto",
        help="CI取得先。autoはgithub.comならGitHub、それ以外はGitLabを使う。",
    )
    _atk_help.add_command(sub, "reconcile-remote", **_atk_help.HELP["atk wi reconcile-remote"])
    loop = _atk_help.add_command(sub, "process-loop", **_atk_help.HELP["atk wi process-loop"])
    loop.set_defaults(_target_repo_multiple=False, _target_repo_allow_all=False, _target_repo_resolved_by_consumer=True)
    loop_sub = _atk_help.add_subcommands(loop, dest="process_loop_subcommand", required=False, show_help_when_missing=True)
    _loop_cli.build_run_parser(_atk_help.add_command(loop_sub, "run", **_atk_help.HELP["atk wi process-loop run"]))
    _loop_cli.build_status_parser(_atk_help.add_command(loop_sub, "status", **_atk_help.HELP["atk wi process-loop status"]))
    logs = _atk_help.add_command(loop_sub, "logs", **_atk_help.HELP["atk wi process-loop logs"])
    logs.add_argument("--since", help="journalctlの開始日時（指定時は行数制限なし）")
    logs.add_argument("--priority", help="journalctlの重大度（例: err）")
    _loop_cli.build_snapshot_parser(
        _atk_help.add_command(loop_sub, "snapshot", **_atk_help.HELP["atk wi process-loop snapshot"])
    )
    _loop_cli.build_candidates_parser(
        _atk_help.add_command(loop_sub, "candidates", **_atk_help.HELP["atk wi process-loop candidates"])
    )
    _tell_cli.build_tell_parser(_atk_help.add_command(loop_sub, "tell", **_atk_help.HELP["atk wi process-loop tell"]))
    _loop_cli.build_handoff_parser(_atk_help.add_command(loop_sub, "handoff", **_atk_help.HELP["atk wi process-loop handoff"]))
    _loop_cli.build_exec_parser(_atk_help.add_command(loop_sub, "exec", **_atk_help.HELP["atk wi process-loop exec"]))
    _loop_cli.build_judgment_parser(
        _atk_help.add_command(loop_sub, "judgment", **_atk_help.HELP["atk wi process-loop judgment"])
    )
    _loop_cli.build_periodic_done_parser(
        _atk_help.add_command(loop_sub, "periodic-done", **_atk_help.HELP["atk wi process-loop periodic-done"])
    )
    _loop_cli.build_dotfiles_candidate_parser(
        _atk_help.add_command(loop_sub, "dotfiles-candidate", **_atk_help.HELP["atk wi process-loop dotfiles-candidate"])
    )
    _atk_help.add_command(loop_sub, "glatasks", **_atk_help.HELP["atk wi process-loop glatasks"])
    _loop_cli.build_stop_parser(_atk_help.add_command(loop_sub, "stop", **_atk_help.HELP["atk wi process-loop stop"]))
