import os
import pathlib
import sys

import pyfltr.cli.main
import pyfltr.cli.pipeline_targets
import pyfltr.command.core_
import pyfltr.run_options
import pyfltr_precommit
from pyfltr.config.model import DEFAULT_CONFIG


def _enable_whole_tree_mode() -> None:
    DEFAULT_CONFIG["ty-pass-filenames"] = False
    DEFAULT_CONFIG["arid-pass-filenames"] = False
    DEFAULT_CONFIG["arid-args"] = []


def _precommit_short_static_scope(
    args: pyfltr.run_options.RunOptions, base_ctx: pyfltr.command.core_.ExecutionBaseContext
) -> bool:
    """pre-commitはステージ済みファイルだけを渡すため、9件以上のコミットでも`short-static`を枠外で動かす。

    pyfltr: allow-comment(判断の理由)
    """
    if not args.targets:
        return False
    if args.changed_since is not None or args.only_failed or args.slot_priority or any(args.command_arguments.values()):
        return False
    try:
        root = base_ctx.start_cwd.resolve()
        files = {(root / target).resolve(strict=True) for target in args.targets}
        if any(not path.is_relative_to(root) or not path.is_file() for path in files):
            return False
        if any((root / path).resolve() not in files for path in base_ctx.all_files):
            return False
    except OSError, RuntimeError:
        return False
    return True


if __name__ == "__main__":
    sys.argv[0] = "pyfltr"
    if os.environ.get(pyfltr_precommit.WHOLE_TREE_ENV) == "1":
        _enable_whole_tree_mode()
    else:
        files = sys.argv[1 + len(pyfltr_precommit.FAST_ARGUMENTS) :]
        if (
            tuple(sys.argv[1 : 1 + len(pyfltr_precommit.FAST_ARGUMENTS)]) == pyfltr_precommit.FAST_ARGUMENTS
            and files
            and all(not name.startswith("-") and pathlib.Path(name).is_file() for name in files)
        ):
            pyfltr.cli.pipeline_targets.is_short_static_scope = _precommit_short_static_scope  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
    pyfltr.cli.main.main()
