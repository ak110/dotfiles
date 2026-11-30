# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
# pylint: disable=protected-access
"""shell_checks_commitの契約テスト。"""

import pathlib
import re
import shlex

import pytest

from agent_toolkit._hooks.pretooluse import shell_checks, shell_checks_git
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.pretooluse_support import _additional_context, _run
from agent_toolkit._testing.shell_checks_support import _existing_work_contract as _existing_work_contract
from agent_toolkit._testing.shell_checks_support import _run_git_commit_message_hook


class TestGitCommitMessageFormat:
    @pytest.mark.parametrize(
        "command",
        [
            "git commit -m '件名\n本文'",
            "git commit --message='件名\nCo-Authored-By: 著者'",
            "git commit -F - <<'EOF'\n件名\n本文\nEOF",
            "atk run-script commit-with-timeout -- --timeout 3 -- -F - <<'EOF'\n件名\n本文\nEOF",
            "git commit --file=message.txt",
            "atk run-script commit-with-timeout -- --timeout 3 -- --file=message.txt",
        ],
    )
    def test_warns_about_missing_blank_line(self, tmp_path: pathlib.Path, command: str) -> None:
        (tmp_path / "message.txt").write_text("件名\n本文\n", encoding="utf-8")
        assert shell_checks._git_commit_warning(shell_checks._git_commit_messages(command, cwd=str(tmp_path))) is not None

    @pytest.mark.parametrize(
        "command",
        [
            "git commit -m 件名",
            "git commit -m 件名 -m 本文",
            "git commit -m '件名\n\n本文'",
            "git commit -F - <<'EOF'\n件名\n\n本文\nEOF",
            "git commit -F missing.txt",
            "git commit --amend --no-edit",
            "git commit --fixup=HEAD -m '件名\n本文'",
            "git commit --squash HEAD -m '件名\n本文'",
            "git commit -C HEAD",
            "git commit -c HEAD",
            "git commit --reuse-message=HEAD",
            "git commit --reedit-message HEAD",
            "echo 'git commit -m message'",
            "cd elsewhere && git commit -F message.txt",
        ],
    )
    def test_accepts_valid_and_unresolved_messages(self, tmp_path: pathlib.Path, command: str) -> None:
        (tmp_path / "message.txt").write_text("件名\n本文\n", encoding="utf-8")
        assert shell_checks._git_commit_warning(shell_checks._git_commit_messages(command, cwd=str(tmp_path))) is None


@pytest.mark.parametrize(
    "command, expected",
    [
        ("time for item in one; do atk wi list > /dev/null; done", "結果と終了状態"),
        ("time -- atk x | cat", "結果と終了状態"),
        ("time -p -- atk x | cat", "結果と終了状態"),
        ("! if test -f marker; then git rev-parse --short HEAD HEAD~1; fi", "単一リビジョン検証"),
        ("time -p case value in one) rg -- needle --glob '*.py' .;; esac", "オプション終端"),
        ("! time -p while test -f marker; do git commit -m '件名\n本文'; done", "空行"),
        ("coproc WORKER if test -f marker; then atk wi list; fi", "結果と終了状態"),
        ("coproc atk agents wait", "結果と終了状態"),
    ],
)
@pytest.mark.parametrize("extra_payload", [{}, {"turn_id": "codex-turn"}], ids=["claude-code", "codex"])
def test_reserved_prefix_reaches_bash_hook_checks(
    tmp_path: pathlib.Path,
    command: str,
    expected: str,
    extra_payload: dict[str, str],
) -> None:
    """共通解析の前置分岐が、公開hookの出力接続・Git・オプションの判定まで到達する。"""
    result = _run({"tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": command}, **extra_payload})
    assert result.returncode == 0
    assert not result.stderr
    assert expected in _additional_context(result)


@pytest.mark.parametrize("extra_payload", [{}, {"turn_id": "codex-turn"}], ids=["claude-code", "codex"])
@pytest.mark.parametrize(
    "command_kind",
    ["message", "file", "heredoc", "am", "am-attached", "aF"],
)
@pytest.mark.parametrize("launcher", ["git commit", "atk run-script commit-with-timeout -- --timeout 3 --"])
def test_git_commit_with_work_item_filename_warns_in_public_hook(
    tmp_path: pathlib.Path, command_kind: str, extra_payload: dict[str, str], launcher: str
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", commit_message="判定前の履歴")
    message = "変更理由\n\n対応AWI: 20261020-151224-001.md"
    if command_kind in {"am", "am-attached"}:
        command = "git commit -am" + (" " if command_kind == "am" else "") + shlex.quote(message)
    elif command_kind == "message":
        command = "git commit -m '変更理由' -m '対応AWI: 20261020-151224-001.md'"
    elif command_kind in {"file", "aF"}:
        message_file = repo / "message.txt"
        message_file.write_text(message, encoding="utf-8")
        command = f"git commit {'-aF' if command_kind == 'aF' else '-F'} '{message_file}'"
    else:
        command = "git commit -F - <<'EOF'\n" + message + "\nEOF"

    result = _run_git_commit_message_hook(repo, tmp_path, command.replace("git commit", launcher, 1), extra_payload)

    assert "deny" not in result.stdout
    reason = _additional_context(result)
    assert re.search(r"公開するコミットへ作業項目のファイル名を書かないでください", reason)
    assert "ファイル名を含む行を除いてください" in reason


@pytest.mark.parametrize("extra_payload", [{}, {"turn_id": "codex-turn"}], ids=["claude-code", "codex"])
@pytest.mark.parametrize(
    "command_kind",
    ["message", "file", "heredoc", "am", "am-attached", "aF"],
)
@pytest.mark.parametrize("launcher", ["git commit", "atk run-script commit-with-timeout -- --timeout 3 --"])
def test_git_commit_without_work_item_filename_passes_public_hook(
    tmp_path: pathlib.Path, command_kind: str, extra_payload: dict[str, str], launcher: str
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", commit_message="判定前の履歴")
    message = "変更理由\n\n対象の動作を更新した。"
    if command_kind in {"am", "am-attached"}:
        command = "git commit -am" + (" " if command_kind == "am" else "") + shlex.quote(message)
    elif command_kind == "message":
        command = "git commit -m '変更理由' -m '対象の動作を更新した。'"
    elif command_kind in {"file", "aF"}:
        message_file = repo / "message.txt"
        message_file.write_text(message, encoding="utf-8")
        command = f"git commit {'-aF' if command_kind == 'aF' else '-F'} '{message_file}'"
    else:
        command = "git commit -F - <<'EOF'\n" + message + "\nEOF"

    result = _run_git_commit_message_hook(repo, tmp_path, command.replace("git commit", launcher, 1), extra_payload)

    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


def test_commit_wrapper_message_file_is_relative_to_current_directory(tmp_path: pathlib.Path) -> None:
    message = "件名\n\n本文\n"
    (tmp_path / "-C").write_text(message, encoding="utf-8")
    command = "atk run-script commit-with-timeout -- --timeout 3 -- -F -C -m 追記"
    assert list(shell_checks._git_commit_messages(command, cwd=str(tmp_path))) == ["追記\n\n" + message]


def test_wi_trailer_line_is_not_a_work_item_filename_violation() -> None:
    message = "feat: 変更\n\n本文\n\nWI: 20261020-151224-001.md\n"
    assert shell_checks_git._git_commit_format_violations((message,)) == []
    body = message.replace("本文", "対応: 20261020-151224-001.md")
    assert len(shell_checks_git._git_commit_format_violations((body,))) == 1
