"""Claude Code agent-toolkit: Git作業ツリー状態確認の共有ヘルパー。"""

from __future__ import annotations

from agent_toolkit._git import command as _git_command


def run_git_lines(args: list[str], cwd: str) -> list[str] | None:
    """`cwd`を作業ディレクトリとしてgitを実行し、空行を除いた出力の行リストを返す。失敗時はNoneを返す。"""
    output = _git_command.lines(args, cwd)
    if output is None:
        return None
    return [line for line in output if line.strip()]
