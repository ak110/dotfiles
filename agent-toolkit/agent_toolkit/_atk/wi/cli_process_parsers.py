import argparse
from collections.abc import Callable
from typing import Any

lazy from agent_toolkit._atk import help_text as _atk_help


def _add_mq_process_loop_parser(
    sub: Any, subcommand: str | None, process_loop: Callable[[argparse.ArgumentParser], None]
) -> None:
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
        help="process-loopの対象で手元に作業ツリーがある全登録を確認する。--target-repoとは併用できない。",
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
    if subcommand not in {None, "process-loop"}:
        return
    process_loop(loop)
