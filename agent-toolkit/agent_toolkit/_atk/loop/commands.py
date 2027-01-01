from __future__ import annotations

import argparse
import pathlib
import subprocess

from agent_toolkit._common.next_action import for_error
lazy from agent_toolkit._atk import cli_support as _cli_support
lazy from agent_toolkit._atk import git_sync as _git_sync
lazy from agent_toolkit._atk import help_text as _atk_help
lazy from agent_toolkit._atk import outcome as _outcome
lazy from agent_toolkit._atk.loop import cli as _loop_cli
lazy from agent_toolkit._atk.loop import glatasks_cli as _glatasks_cli
lazy from agent_toolkit._atk.loop import tell_cli as _tell_cli
lazy from agent_toolkit._common import private_notes as _private_notes


def build_parser(loop: argparse.ArgumentParser) -> None:
    loop.set_defaults(_target_repo_multiple=False, _target_repo_allow_all=False, _target_repo_resolved_by_consumer=True)
    loop_sub = _atk_help.add_subcommands(loop, dest="process_loop_subcommand", required=False, show_help_when_missing=True)
    _loop_cli.build_run_parser(_atk_help.add_command(loop_sub, "run", **_atk_help.HELP["atk wi process-loop run"]))
    _loop_cli.build_status_parser(_atk_help.add_command(loop_sub, "status", **_atk_help.HELP["atk wi process-loop status"]))
    logs = _atk_help.add_command(loop_sub, "logs", **_atk_help.HELP["atk wi process-loop logs"])
    logs.add_argument("--since", help="開始日時（時差付きISO 8601かjournalctl形式、指定時は行数制限なし）")
    logs.add_argument("--priority", help="journalctlの重大度（例: err）")
    _loop_cli.build_snapshot_parser(
        _atk_help.add_command(loop_sub, "snapshot", **_atk_help.HELP["atk wi process-loop snapshot"])
    )
    _loop_cli.build_candidates_parser(
        _atk_help.add_command(loop_sub, "candidates", **_atk_help.HELP["atk wi process-loop candidates"])
    )
    _tell_cli.build_tell_parser(_atk_help.add_command(loop_sub, "tell", **_atk_help.HELP["atk wi process-loop tell"]))
    _loop_cli.build_handoff_parser(_atk_help.add_command(loop_sub, "handoff", **_atk_help.HELP["atk wi process-loop handoff"]))
    _loop_cli.build_judgment_parser(
        _atk_help.add_command(loop_sub, "judgment", **_atk_help.HELP["atk wi process-loop judgment"])
    )
    _loop_cli.build_surveys_parser(_atk_help.add_command(loop_sub, "surveys", **_atk_help.HELP["atk wi process-loop surveys"]))
    _loop_cli.build_periodic_done_parser(
        _atk_help.add_command(loop_sub, "periodic-done", **_atk_help.HELP["atk wi process-loop periodic-done"])
    )
    _loop_cli.build_dotfiles_candidate_parser(
        _atk_help.add_command(loop_sub, "dotfiles-candidate", **_atk_help.HELP["atk wi process-loop dotfiles-candidate"])
    )
    _atk_help.add_command(loop_sub, "glatasks", **_atk_help.HELP["atk wi process-loop glatasks"])
    _loop_cli.build_stop_parser(_atk_help.add_command(loop_sub, "stop", **_atk_help.HELP["atk wi process-loop stop"]))


def _status(args: argparse.Namespace, home: pathlib.Path) -> int:
    if args.json:
        _loop_cli.print_status_json(_private_notes.default_private_notes(home), args)
    else:
        _loop_cli.print_status(_private_notes.default_private_notes(home), local=args.local)
    return 0


def dispatch(args: argparse.Namespace, *, home: pathlib.Path) -> int:
    commands = {
        "run": lambda: _loop_cli.cmd_run(args),
        "status": lambda: _status(args, home),
        "logs": lambda: _loop_cli.cmd_logs(args.since, args.priority),
        "snapshot": lambda: _loop_cli.cmd_snapshot(args),
        "candidates": lambda: _loop_cli.cmd_candidates(args, home),
        "tell": lambda: _tell_cli.cmd_tell(args, home),
        "judgment": lambda: _loop_cli.cmd_judgment(args, home),
        "surveys": lambda: _loop_cli.cmd_surveys(args),
        "periodic-done": lambda: _loop_cli.cmd_periodic_done(args),
        "dotfiles-candidate": lambda: _loop_cli.cmd_dotfiles_candidate(args),
        "handoff": lambda: _loop_cli.cmd_handoff(args),
        "stop": lambda: _loop_cli.cmd_stop(args),
        "glatasks": lambda: _glatasks_cli.cmd_glatasks(),
    }
    try:
        return commands[args.process_loop_subcommand]()
    except _git_sync.RebaseInProgressError as error:
        _cli_support.report_rejected(args, error)
        return 1
    except subprocess.CalledProcessError as error:
        if error.cmd[0] != "git":
            raise
        _cli_support.report_git_failure(error, _private_notes.default_private_notes(home))
        return 1
    except (OSError, ValueError) as error:
        _outcome.report_failure(
            str(error),
            next_action=(for_error(error, hint="稼働の状態が原因なら`atk wi process-loop status`で確かめる")),
        )
        return 1
