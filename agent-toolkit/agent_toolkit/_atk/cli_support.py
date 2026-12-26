import argparse
import pathlib
import subprocess
from collections.abc import Callable

from agent_toolkit._atk import git_sync as _atk_git_sync
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.next_action import recover_from_failure
from agent_toolkit._git import command as _git_command


def argument_type_error(reason: str, next_action: str) -> argparse.ArgumentTypeError:
    return argparse.ArgumentTypeError(_next_action.with_next_action(reason, next_action))


_SUBCOMMAND_DESTS = (
    "wi_subcommand",
    "process_loop_subcommand",
    "plans_subcommand",
    "review_table_subcommand",
    "review_audit_subcommand",
)


def command_label(args: argparse.Namespace) -> str:
    parts = ["atk", args.command]
    for dest in _SUBCOMMAND_DESTS:
        value = getattr(args, dest, None)
        if isinstance(value, str) and value:
            parts.append(value)
    return " ".join(parts)


def report_rejected(args: argparse.Namespace, error: ValueError | _atk_git_sync.RebaseInProgressError) -> None:
    if isinstance(error, (_next_action.ActionableError, _atk_git_sync.RebaseInProgressError)):
        next_action = error.next_action
    else:
        next_action = recover_from_failure(
            component="CLIの入力処理",
            evidence="エラー本文とヘルプ",
            first_step=f"{command_label(args)} --help で受理形式を確かめる",
            retry="入力の誤りを直し、先行操作が未適用の場合だけ再実行する",
        )
    _outcome.report_failure(f"操作を拒否した: {error}", next_action=next_action)


def report_git_failure(error: subprocess.CalledProcessError, private_notes: pathlib.Path) -> None:
    if _atk_git_sync.is_reported(error):
        return
    if isinstance(error, _atk_git_sync.ClaimRefusedError):
        _git_command.forward_output(error)
        _outcome.report_failure(error.reason, next_action=error.next_action)
        return
    _outcome.report_failure(
        f"Git操作に失敗した: {error}",
        next_action=f"`git -C {private_notes.resolve()} status`で確認し、元の操作を再実行する",
    )


def run_rejecting_value_error(args: argparse.Namespace, dispatch: Callable[[argparse.Namespace], int]) -> int:
    try:
        return dispatch(args)
    except ValueError as error:
        report_rejected(args, error)
        return 1
