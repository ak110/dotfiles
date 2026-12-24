"""hookのpyfltrで、少数のファイルに閉じる検査だけを共有枠の外へ出す。pyfltr: allow-comment"""

import contextlib
import functools
import os
import pathlib
import sys
from collections.abc import Callable, Generator

import pyfltr.cli.main
import pyfltr_precommit
from pyfltr.command import core_, execution_slot, executor, stage_runner
from pyfltr.config.model import DEFAULT_CONFIG, command_setting

_SCOPED_CHECKS = frozenset(
    {
        "ruff-format",
        "uv-sort",
        "shfmt",
        "shellcheck",
        "actionlint",
        "pinact",
        "ruff-check",
        "ty",
        "arid",
        "typos",
        "comment-check",
        "colloquial-check",
        "agent-doc-tone",
        "check-templates",
        "require-ps1-bom",
        "writing-check-dash",
        "dotfiles-markdown-structure",
        "markdownlint",
        "textlint",
        "file-lines",
        "dotfiles-test-copies",
    }
)

_run_stages = stage_runner.run_stages


def _scoped(command: str, context: core_.ExecutionBaseContext) -> bool:
    # ファイル名を受け取らないが、ステージした差分だけを読むため、共有枠を待たせない。  pyfltr: allow-comment
    if command in pyfltr_precommit._STAGED_LINTERS:
        return True
    configs = (context.config, *context.subproject_configs.values())
    return command in _SCOPED_CHECKS and all(
        command_setting(config.values, command, "pass-filenames", True) for config in configs
    )


@contextlib.contextmanager
def _no_slot(**_: object) -> Generator[None]:
    yield


def _split_stages(
    commands: list[str],
    base_ctx: core_.ExecutionBaseContext,
    execute: Callable[[str, bool], core_.CommandResult],
    *,
    include_fix_stage: bool = False,
    fail_fast: bool = False,
    slot_priority: bool = False,
    slot_short: bool = False,
    callbacks: stage_runner.StageCallbacks | None = None,
    results: list[core_.CommandResult] | None = None,
) -> list[core_.CommandResult]:
    stages = functools.partial(
        _run_stages,
        base_ctx=base_ctx,
        execute=execute,
        include_fix_stage=include_fix_stage,
        fail_fast=fail_fast,
        slot_priority=slot_priority,
        slot_short=slot_short,
        callbacks=callbacks,
    )
    short = [command for command in commands if _scoped(command, base_ctx)]
    shared = [command for command in commands if command not in short]
    fixers, formatters, _ = executor.split_commands_for_execution(
        shared,
        base_ctx.config,
        base_ctx.all_files,
        include_fix_stage=include_fix_stage,
        subproject_configs=base_ctx.subproject_configs,
    )
    # 枠が必要な書き換えより前にlintを移すと、整形後の内容を検査できない。  # pyfltr: allow-comment
    if not short or any(not executor.has_no_candidate_targets(command, base_ctx) for command in (*fixers, *formatters)):
        return stages(commands, results=results)

    hold = execution_slot.hold
    execution_slot.hold = _no_slot
    try:
        results = stages(short, results=results)
    finally:
        execution_slot.hold = hold
    if (
        shared
        and not (callbacks and callbacks.is_interrupted())
        and not (fail_fast and any(result.failed for result in results))
    ):
        results = stages(shared, results=results)
    return results


def _enable_whole_tree_mode() -> None:
    DEFAULT_CONFIG["ty-pass-filenames"] = False
    DEFAULT_CONFIG["arid-pass-filenames"] = False
    DEFAULT_CONFIG["arid-args"] = []


if __name__ == "__main__":
    sys.argv[0] = "pyfltr"
    if os.environ.get(pyfltr_precommit.WHOLE_TREE_ENV) == "1":
        _enable_whole_tree_mode()
    # ディレクトリ・全体指定や広い型検査は従来のpyfltrをそのまま使う。  # pyfltr: allow-comment
    files = sys.argv[1 + len(pyfltr_precommit.FAST_ARGUMENTS) :]
    if (
        tuple(sys.argv[1 : 1 + len(pyfltr_precommit.FAST_ARGUMENTS)]) == pyfltr_precommit.FAST_ARGUMENTS
        and files
        and all(not name.startswith("-") and pathlib.Path(name).is_file() for name in files)
    ):
        stage_runner.run_stages = _split_stages  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
    pyfltr.cli.main.main()
