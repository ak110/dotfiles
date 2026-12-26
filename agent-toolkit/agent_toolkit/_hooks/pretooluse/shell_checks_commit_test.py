import json
import pathlib
import re
import shlex
import subprocess

import pytest

from agent_toolkit._common import commit_hook_environment
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.pretooluse_support import _additional_context, _run
from agent_toolkit._testing.shell_checks_support import _existing_work_contract as _existing_work_contract
from agent_toolkit._testing.shell_checks_support import _run_git_commit_message_hook


def _hook_text(result) -> str:
    assert result.returncode == 0 and not result.stderr
    if not result.stdout:
        return ""
    specific = json.loads(result.stdout)["hookSpecificOutput"]
    return specific.get("permissionDecisionReason", "") + specific.get("additionalContext", "")


@pytest.mark.parametrize(("host", "warned"), [({}, False), ({"runtime": "agy"}, True)], ids=["claude", "antigravity"])
def test_only_hosts_without_a_commit_hook_warn_before_commit(
    tmp_path: pathlib.Path, host: dict[str, str], warned: bool
) -> None:
    hooks = commit_hook_environment.claude_directory(pathlib.Path.home())
    hooks.mkdir(parents=True, exist_ok=True)
    (hooks / "commit-msg").touch()
    repo = git_repository.init_repository(tmp_path / "repo", commit_message="基点")
    command = "git commit --allow-empty -m 試験 -m 20261226-123456-001.md"
    result = _run_git_commit_message_hook(repo, tmp_path, command, host)
    assert "deny" not in result.stdout
    assert ("20261226-123456-001.md" in _hook_text(result)) is warned


@pytest.mark.parametrize(
    ("command", "warned"),
    [
        ("git commit -m '件名\n本文'", True),
        ("git commit --message='件名\nCo-Authored-By: 著者'", True),
        ("git commit -F - <<'EOF'\n件名\n本文\nEOF", True),
        ("atk run-script commit-with-timeout -- -C {cwd} --timeout 3 -- -F - <<'EOF'\n件名\n本文\nEOF", True),
        ("git commit --file=message.txt", True),
        ("atk run-script commit-with-timeout -- -C {cwd} --timeout 3 -- --file=message.txt", True),
        ("git commit -m 件名", False),
        ("git commit -m 件名 -m 本文", False),
        ("git commit -m '件名\n\n本文'", False),
        ("git commit -F - <<'EOF'\n件名\n\n本文\nEOF", False),
        ("git commit -F missing.txt", False),
        ("git commit --amend --no-edit", False),
        ("git commit --fixup=HEAD -m '件名\n本文'", False),
        ("git commit --squash HEAD -m '件名\n本文'", False),
        ("git commit -C HEAD", False),
        ("git commit -c HEAD", False),
        ("git commit --reuse-message=HEAD", False),
        ("git commit --reedit-message HEAD", False),
        ("echo 'git commit -m message'", False),
        ("cd elsewhere && git commit -F message.txt", False),
    ],
)
def test_commit_message_blank_line_warning(tmp_path: pathlib.Path, command: str, warned: bool) -> None:
    (tmp_path / "message.txt").write_text("件名\n本文\n", encoding="utf-8")
    command = command.replace("{cwd}", shlex.quote(str(tmp_path)))
    result = _run({"tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": command}})
    assert ("空行" in _hook_text(result)) is warned


@pytest.mark.parametrize(
    "command, expected",
    [
        ("time for item in one; do atk wi list > /dev/null; done", "結果と終了状態"),
        ("time -- atk x | cat", "結果と終了状態"),
        ("time -p -- atk x | cat", "結果と終了状態"),
        ("! if test -f marker; then git stash; fi", "共有"),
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
    result = _run({"tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": command}, **extra_payload})
    assert result.returncode == 0
    assert not result.stderr
    assert expected in _additional_context(result)


@pytest.mark.parametrize("extra_payload", [{}, {"turn_id": "codex-turn"}], ids=["claude-code", "codex"])
@pytest.mark.parametrize(
    "command_kind",
    ["message", "file", "heredoc", "am", "am-attached", "aF"],
)
@pytest.mark.parametrize("launcher", ["git commit", "atk run-script commit-with-timeout -- -C {repo} --timeout 3 --"])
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

    result = _run_git_commit_message_hook(
        repo, tmp_path, command.replace("git commit", launcher.format(repo=shlex.quote(str(repo))), 1), extra_payload
    )

    assert "deny" not in result.stdout
    reason = _additional_context(result)
    assert re.search(r"公開するコミットへWIのファイル名を書かないでください", reason)
    assert "ファイル名を含む行を除いてください" in reason


@pytest.mark.parametrize("extra_payload", [{}, {"turn_id": "codex-turn"}], ids=["claude-code", "codex"])
@pytest.mark.parametrize(
    "command_kind",
    ["message", "file", "heredoc", "am", "am-attached", "aF"],
)
@pytest.mark.parametrize("launcher", ["git commit", "atk run-script commit-with-timeout -- -C {repo} --timeout 3 --"])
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

    result = _run_git_commit_message_hook(
        repo, tmp_path, command.replace("git commit", launcher.format(repo=shlex.quote(str(repo))), 1), extra_payload
    )

    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


def test_commit_wrapper_message_file_is_relative_to_the_commit_target(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "-C").write_text("本文\n\n対応: 20261020-151224-001.md\n", encoding="utf-8")
    command = f"atk run-script commit-with-timeout -- -C {shlex.quote(str(target))} --timeout 3 -- -F -C -m 追記"
    result = _run({"tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": command}})
    assert "WIのファイル名" in _hook_text(result)


@pytest.mark.parametrize(("trailer", "warned"), [("WI: 20261020-151224-001.md", False), ("対応: 20261020-151224-001.md", True)])
def test_wi_trailer_line_is_not_a_work_item_filename_violation(tmp_path: pathlib.Path, trailer: str, warned: bool) -> None:
    message = f"feat: 変更\n\n本文\n\n{trailer}\n"
    command = f"git commit -m {shlex.quote(message)}"
    result = _run({"tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": command}})
    assert ("WIのファイル名" in _hook_text(result)) is warned


_CO_AUTHOR = "Co-Authored-By: テスト用モデル <noreply@example.com>"
_WI_PARAGRAPH_CASES = [
    pytest.param(f"feat: 変更\n\n本文\n\nWI: 20261207-014301-001.md\n\n{_CO_AUTHOR}\n", True, id="空行の後のCo-Authored-By"),
    pytest.param("test: 変更\n\n本文\n\nWI: 20261201-163700-001.md\n\nWI: 20261128-151445-001.md\n", True, id="WI行の間の空行"),
    pytest.param("docs: 変更\n\n- 項目\n規範の追従: 済み。\nWI: 20261207-155041-001.md\n", True, id="本文の行と同じ段落"),
    pytest.param(f"chore: 変更\n\n本文\n\nWI: 20261207-014301-001.md\n{_CO_AUTHOR}\n", False, id="同じ段落"),
    pytest.param(
        f"chore: 変更\n\n本文\n\nWI: 20261207-014301-001.md\nWI: 20261207-014301-002.md\n{_CO_AUTHOR}\n", False, id="複数行"
    ),
]


@pytest.mark.parametrize(("message", "warned"), _WI_PARAGRAPH_CASES)
def test_wi_line_outside_git_trailers_warns_before_commit(tmp_path: pathlib.Path, message: str, warned: bool) -> None:
    parsed = subprocess.run(
        ["git", "interpret-trailers", "--parse"], input=message, capture_output=True, text=True, check=True
    ).stdout
    body_values = set(re.findall(r"(?m)^WI: (\S+)$", message))
    assert (not body_values <= set(re.findall(r"(?m)^WI: (\S+)$", parsed))) is warned

    command = f"git commit -m {shlex.quote(message)}"
    result = _run({"tool_name": "Bash", "cwd": str(tmp_path), "tool_input": {"command": command}})
    assert ("トレーラーとして読まれない" in _hook_text(result)) is warned
