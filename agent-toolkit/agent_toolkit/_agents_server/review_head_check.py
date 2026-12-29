"""コミットか検査に失敗したままの先端で、実行レビューを始めるのを防ぐ。

担当は検査・検証結果の保存・レビューの依頼を1回のコマンドにまとめるため、途中の失敗に気付くのは依頼の後になる。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import logging
import pathlib
import subprocess
import tomllib

from agent_toolkit._common import process_tree
from agent_toolkit._common.next_action import LaunchInputError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command

_LOG = logging.getLogger(__name__)
_SECONDS = 20


def require_ready(head: str, cwd: str | None, *, undelivered: str) -> None:
    try:
        tree, git_dir, common_dir, current = _git(
            cwd, "rev-parse", "--path-format=absolute", "--show-toplevel", "--absolute-git-dir", "--git-common-dir", "HEAD"
        )
        # 共用の作業ツリーにある変更は、依頼した担当のものとは限らない。 pyfltr: allow-comment(判断の理由)
        lane = pathlib.Path(git_dir) != pathlib.Path(common_dir)
        changed = _git(tree, "status", "--porcelain", "--untracked-files=no") if lane and current == head else []
        command = _check_command(pathlib.Path(tree))
        result = (
            process_tree.run_with_timeout(
                [*command, head],
                cwd=tree,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=_SECONDS,
                check=False,
            )
            if command and not changed
            else None
        )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        _LOG.info("review_head_unchecked cwd=%s: %s", cwd, error)
        return
    if changed:
        raise LaunchInputError(
            Check.MISTAKE.explain(
                f"`対象HEAD`（{head[:12]}）の作業ツリーに、コミットしていない変更がある"
                f"（{'、'.join(line[3:] for line in changed[:3])}など{len(changed)}件）。"
                f"コミットに失敗した先端のおそれがある。{undelivered}"
            ),
            next_action="変更をコミットして検査し、検証結果と`対象HEAD`を新しい先端に直して再実行する。"
            "レビューに含めない変更は、別のコミットか作業ツリーへ移す",
        )
    if result is None or result.returncode == 0:
        return
    if result.returncode == 1:
        raise LaunchInputError(
            Check.MISTAKE.explain(f"`対象HEAD`（{head[:12]}）は検査に成功していない: {result.stdout.strip()}。{undelivered}"),
            next_action="検査を成功させ、検証結果に実際の終了コードと先端を書き直して再実行する",
        )
    _LOG.warning(
        "head-check returncode=%s head=%s: %s", result.returncode, head, (result.stderr.strip() or result.stdout.strip())[:500]
    )


def _check_command(tree: pathlib.Path) -> list[str]:
    path = tree / "pyproject.toml"
    if not path.is_file():
        return []
    tables = tomllib.loads(path.read_text(encoding="utf-8"))
    command = tables.get("tool", {}).get("agent-toolkit", {}).get("exec-review", {}).get("head-check", [])
    if not isinstance(command, list) or not all(isinstance(value, str) for value in command):
        raise ValueError("[tool.agent-toolkit.exec-review]のhead-checkがargv配列でない")
    return command


def _git(cwd: str | None, *argv: str) -> list[str]:
    result = git_command.run(list(argv), cwd=cwd or None, capture_output=True, text=True, timeout=_SECONDS, check=True)
    return result.stdout.splitlines()
