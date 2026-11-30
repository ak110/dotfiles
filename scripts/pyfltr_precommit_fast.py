"""hookのpyfltrで、少数のファイルに閉じる検査だけを共有枠の外へ出す。pyfltr: allow-comment"""

import contextlib
import functools
import pathlib
import sys
from collections.abc import Callable, Generator

import pyfltr.cli.main
from pyfltr.command import core_, execution_slot, executor, precommit_guidance, stage_runner
from pyfltr.config.model import command_setting

_FILE_LIMIT = 8
_SCOPED_CHECKS = frozenset(
    {
        "ruff-format",
        "ruff-check",
        "ty",
        "arid",
        "typos",
        "comment-check",
        "colloquial-check",
        "agent-doc-tone",
        "file-lines",
        "dotfiles-test-copies",
    }
)

_run_stages = stage_runner.run_stages


def _scoped(command: str, context: core_.ExecutionBaseContext) -> bool:
    configs = (context.config, *context.subproject_configs.values())
    if command == "sync-generated-files":
        return all(
            command_setting(config.values, command, "path", "") == "uv"
            and command_setting(config.values, command, "args", [])
            == [
                "run",
                "--frozen",
                "python",
                "-E",
                "scripts/sync_generated_files.py",
            ]
            for config in configs
            if command in config.commands
        )
    if command in {"prek", "pre-commit"}:
        return precommit_guidance.is_running_under_precommit() and all(
            config.commands[command].execution_kind == "precommit" for config in configs if command in config.commands
        )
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
    callbacks: stage_runner.StageCallbacks | None = None,
    results: list[core_.CommandResult] | None = None,
) -> list[core_.CommandResult]:
    stages = functools.partial(
        _run_stages,
        base_ctx=base_ctx,
        execute=execute,
        include_fix_stage=include_fix_stage,
        fail_fast=fail_fast,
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


if __name__ == "__main__":
    sys.argv[0] = "pyfltr"
    # ディレクトリ・全体指定や広い型検査は従来のpyfltrをそのまま使う。  # pyfltr: allow-comment
    files = sys.argv[4:]
    if (
        sys.argv[1:3] == ["fast", "--disable"]
        and 0 < len(files) <= _FILE_LIMIT
        and all(not name.startswith("-") and pathlib.Path(name).is_file() for name in files)
    ):
        stage_runner.run_stages = _split_stages  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
    pyfltr.cli.main.main()
