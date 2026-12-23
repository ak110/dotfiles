"""shell_checks_gitの契約テスト。"""

import json
import pathlib

import pytest

from agent_toolkit._common import git_invocation
from agent_toolkit._hooks.pretooluse import shell_checks, shell_checks_git
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.pretooluse_support import _run
from agent_toolkit._testing.shell_checks_support import _existing_work_contract as _existing_work_contract
from agent_toolkit._testing.shell_checks_support import _run_git_commit_message_hook


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("git -C sub commit -m text", ("commit", ("-m", "text"))),
        ("atk run-script commit-with-timeout -- -C /repo --timeout 3 -- -m text", ("commit", ("-m", "text"))),
        ("atk run-script commit-with-timeout -- --timeout 3 -C /repo -- -m text", ("commit", ("-m", "text"))),
        ("atk run-script commit-with-timeout -- --timeout 3 -- -m text", ("commit", ("-m", "text"))),
        ("/tools/atk run-script commit-with-timeout -- -C /repo --timeout=3 -- -F -", ("commit", ("-F", "-"))),
        (
            "env FLAG=1 atk run-script commit-with-timeout -- -C /repo --timeout 3 -- --amend --no-edit",
            ("commit", ("--amend", "--no-edit")),
        ),
        ("atk run-script other -- --timeout 3 -- -m text", None),
        ("atk run-script commit-with-timeout -- --help", None),
        ("atk run-script commit-with-timeout -- --timeout 3 -m text", None),
        ("atk run-script commit-with-timeout -- -C /repo -- -m text", None),
        ("atk run-script commit-with-timeout -- -C /a -C /b --timeout 3 -- -m text", None),
        ("echo atk run-script commit-with-timeout -- --timeout 3 -- -m text", None),
    ],
)
def test_git_subcommand_tokens_recognizes_only_the_fixed_commit_wrapper(
    command: str, expected: tuple[str, tuple[str, ...]] | None
) -> None:
    """専用起動の固定構文だけを通常commitへ対応付け、データと別scriptを除外する。"""
    segments = shell_checks.extract_execution_segments(command)
    assert len(segments) == 1
    assert shell_checks.git_subcommand_tokens(segments[0]) == expected


@pytest.mark.parametrize("tool_name", ["Bash", "exec_command"])
@pytest.mark.parametrize(
    ("command", "blocked"),
    [
        ("git commit --fixup=HEAD && git rebase -i --autosquash HEAD~2", True),
        ("atk run-script commit-with-timeout -- -C {repo} --timeout 3 -- --fixup=HEAD", True),
        ("git commit --squash=HEAD", True),
        ("git commit --fixup=amend:HEAD", False),
        ("git commit -m 'fixup! {oid}'", False),
    ],
)
def test_fixup_ambiguous_subject_is_blocked_in_the_actual_repository(tmp_path, tool_name, command, blocked):
    git_repository.init_repository(tmp_path)
    for _ in range(2):
        git_repository.run_git(tmp_path, "commit", "--allow-empty", "-m", "同じ件名")
    oid = git_repository.git_output(tmp_path, "rev-parse", "HEAD")
    result = _run_git_commit_message_hook(tmp_path, tmp_path, command.format(oid=oid, repo=tmp_path), {"tool_name": tool_name})
    assert ('"deny"' in result.stdout) is blocked
    assert ("`autosquash`の統合先を一意に決められない" in result.stdout) is (not command.startswith("git commit -m"))
    if blocked:
        assert f"git commit -m '{'squash' if '--squash' in command else 'fixup'}! {oid}'" in result.stdout


@pytest.mark.parametrize("tool_name", ["Bash", "exec_command", "functions.exec_command"])
@pytest.mark.parametrize(
    ("command", "warned"),
    [
        ("git stash", True),
        ("git -C '/workspace/old tree' stash -u", True),
        ("git stash --include-untracked", True),
        ("git stash push -- README.md", True),
        ("git stash store example-oid", True),
        ("git stash save", True),
        ("git status && git stash -qu", True),
        ("git stash push -- --help", True),
        ("git stash -u -- -h", True),
        ("git stash push -- -h", True),
        ("git stash push -m -h", True),
        ("git stash push --message=-h", True),
        ("git stash push --message -h", True),
        ("git stash push --pathspec-from-file -h", True),
        ("git stash push -mqh", True),
        ("git stash -qm -h", True),
        ("git stash list", False),
        ("git stash show --include-untracked --patch", False),
        ("git stash apply refs/worktree/owned", False),
        ("git stash create", False),
        ("git stash -h", False),
        ("git stash push --help", False),
        ("git stash -u -h", False),
        ("git stash push -u -h", False),
        ("git stash save -u -h", False),
        ("git stash push -u --help", False),
        ("git stash push -qh", False),
        ("git stash push tracked -h", False),
        ("git stash push --message -- -h", False),
        ("git --help stash", False),
        ("atk worktree-stash save --label owned", False),
        ("update-dotfiles", False),
        ("""printf '%s' 'git stash -u'""", False),
        ('git stash "$action"', False),
    ],
)
def test_public_shell_warns_before_direct_shared_stash_creation(
    command: str, warned: bool, tool_name: str, tmp_path: pathlib.Path
) -> None:
    payload = {"tool_name": tool_name, "tool_input": {"command": command}, "cwd": str(tmp_path)}
    if tool_name != "Bash":
        payload["turn_id"] = "codex-turn"
    result = _run(payload)
    assert result.returncode == 0 and not result.stderr
    decision = json.loads(result.stdout or "{}").get("hookSpecificOutput", {})
    assert decision.get("permissionDecision") != "deny"
    assert ("共有の退避" in decision.get("additionalContext", "")) is warned
    if warned:
        reason = decision["additionalContext"]
        assert "一時コミット" in reason and "専用worktree" in reason


@pytest.mark.parametrize(
    ("command", "warned"),
    [
        ("git stash", False),
        ("cd {shared} && git stash", True),
        ("git -C {shared} stash", True),
        ("git -C {linked} stash", True),
        ("cd {shared} && git -C {single} stash", False),
        ("cd {single}/new && git init -q . && git stash", False),
        ('cd "$D" && git init -q . && git stash', False),
        ('cd "$D" && git stash', True),
        ("git clone -q . $E; git -C $E stash", False),
        ("git -C $E stash", True),
    ],
)
def test_stash_warns_only_when_another_worktree_can_share_it(command: str, warned: bool, tmp_path: pathlib.Path) -> None:
    single = git_repository.init_repository(tmp_path / "single", commit_message="初期履歴")
    shared = git_repository.init_repository(tmp_path / "shared", commit_message="初期履歴")
    linked = tmp_path / "linked"
    git_repository.run_git(shared, "worktree", "add", "-q", "--detach", str(linked))
    command = command.format(single=single, shared=shared, linked=linked)

    assert bool(shell_checks_git.check_shared_stash_creation(command, str(single))) is warned


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("atk run-script commit-with-timeout -- -C /repo --timeout 3 -- -m text", ("-C", "/repo")),
        ("atk run-script commit-with-timeout -- --timeout 3 -- -m text", ()),
        ("git -C sub -c a=b commit -m text", ("-C", "sub", "-c", "a=b")),
        ("git status", ()),
        ("echo text", None),
    ],
)
def test_git_global_options_returns_the_commit_target_of_the_wrapper(command: str, expected: tuple[str, ...] | None) -> None:
    """専用起動の`-C`を、Gitの呼び出しの全体オプションと同じ形で返す。  pyfltr: allow-comment"""
    segments = shell_checks.extract_execution_segments(command)
    assert git_invocation.git_global_options(segments[0]) == expected
