"""統合時の検証が選ぶ検査の名前を、検査を起動せずに集める。

`pyfltr_precommit.py --integration`の選択処理をそのまま通し、検査を起動する箇所だけを名前の記録に替える。
選択を別に書くと、一覧と実行する検査が一致しなくなるためである。
pyfltr: allow-comment
"""

import contextlib
import contextvars
import json
import os
import pathlib
import subprocess
import sys
from collections.abc import Callable

import verification_records
from agent_toolkit._common import json_lines, process_tree
from agent_toolkit._git import command as git_command

_LISTED: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("listed_checks", default=None)


def active() -> bool:
    return _LISTED.get() is not None


def run(select: Callable[[], int]) -> int:
    """`select`が起動するはずだった検査の名前を、標準出力へJSONの配列で出す。選択の途中の表示は標準エラーへ出す。

    pyfltr: allow-comment
    """
    names: list[str] = []
    token = _LISTED.set(names)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            code = select()
    finally:
        _LISTED.reset(token)
    if code == 0:
        print(json.dumps(list(dict.fromkeys(names)), ensure_ascii=False))
    return code


def add_preconditions(root: pathlib.Path, base: str, *, ci_passed: bool, timeout: float) -> None:
    """pyfltrより前に照合する項目のうち、差分に当たるものを加える。  pyfltr: allow-comment"""
    output = git_command.run(
        ["diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, "HEAD", "--"],
        root,
        capture_output=True,
        check=True,
        timeout=timeout,
    ).stdout
    changed = [os.fsdecode(name) for name in output.split(b"\0") if name]
    if any(name.startswith("rust/claude-statusline/") for name in changed):
        _add(["statusline-version"])
    if not ci_passed and verification_records.requires_impact_record(changed):
        _add(["ci-candidate-record"])


def add_pyfltr(root: pathlib.Path, argv: list[str], disabled: list[str], *, timeout: float) -> int:
    """`pyfltr ci`の起動引数を`--plan`で解決し、対象のある検査を加える。  pyfltr: allow-comment"""
    planned = process_tree.run_with_timeout(
        [argv[0], argv[1], "--plan", *argv[2:]], cwd=root, stdout=subprocess.PIPE, timeout=timeout
    )
    if planned.returncode:
        return planned.returncode
    for line in json_lines.split_lines(planned.stdout.decode("utf-8")):
        item = json.loads(line)
        if item.get("kind") == "static_check_plan":
            _add([name for name, stages in item["tools"].items() if any(stage["outcome"] == "planned" for stage in stages)])
    # `--plan`は静的検査だけを返す。  pyfltr: allow-comment
    if "pytest" not in disabled:
        _add(["pytest"])
    return 0


def _add(names: list[str]) -> None:
    listed = _LISTED.get()
    assert listed is not None
    listed.extend(names)
