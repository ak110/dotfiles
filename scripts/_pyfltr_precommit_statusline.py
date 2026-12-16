import os
import pathlib
import sys

from agent_toolkit._common import process_tree
from agent_toolkit._git import command as git_command


def check(root: pathlib.Path, base: str, *, timeout: float) -> int:
    head = git_command.run(
        ["rev-parse", "HEAD"], root, capture_output=True, text=True, check=True, timeout=timeout
    ).stdout.strip()
    changed = git_command.run(
        ["diff", "--no-ext-diff", "--quiet", base, head, "--", "rust/claude-statusline/"],
        root,
        timeout=timeout,
    )
    if changed.returncode != 1:
        changed.check_returncode()
        return 0
    checked = process_tree.run_with_timeout(
        [sys.executable, "scripts/check_statusline_version.py"],
        cwd=root,
        env={**os.environ, "BASE_SHA": base, "CURRENT_SHA": head},
        check=False,
        timeout=timeout,
    )
    if checked.returncode == 1:
        print(
            "次の操作: rust/claude-statusline/Cargo.tomlのversionを上げ、"
            "同じディレクトリでcargo checkを実行してCargo.lockを更新し、commitして再検査してください。",
            file=sys.stderr,
        )
    return checked.returncode
