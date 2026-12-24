"""書き方の表に行を足すと、全部の検査がその書き方で確かめられる。コマンドの読み方の不具合を直した時は、検査ごとの試験ではなく
ここへ書き方を足す。 pyfltr: allow-comment(判断の理由)
"""

from collections.abc import Callable

import pytest

from agent_toolkit._agents_server import wait_output_tracking
from agent_toolkit._common.bash_invocations import bash_commands
from agent_toolkit._common.shell_tokens import is_agents_exit_session_command
from agent_toolkit._hooks import agents_server_observations
from agent_toolkit._hooks.pretooluse import setting_changes, shell_checks, shell_checks_process
from agent_toolkit._hooks.pretooluse.shell_checks_backup import _local_backup_copy
from agent_toolkit._hooks.pretooluse.shell_checks_git import _git_commit_messages, check_shared_stash_creation

_KILL_BY_PATTERN = "pk" + "ill -f worker"
_CHECKS: dict[str, tuple[str, Callable[[str], object]]] = {
    "process-kill": (_KILL_BY_PATTERN, shell_checks_process._check_bash_process_kill_by_pattern),
    "self-matching-search": ("kill $(pgrep -f worker)", shell_checks_process._check_bash_self_matching_pgrep),
    "stash": ("git stash", lambda command: check_shared_stash_creation(command, "")),
    "commit-message": ("git commit -m 件名", lambda command: list(_git_commit_messages(command, cwd=""))),
    "backup-copy": ("cp /etc/a.conf /etc/a.conf.bak", _local_backup_copy),
    "setting-change": ("atk config set claude_code_mode false", setting_changes.protected_changes),
    "container-mount": ("docker run -v /home/u/x:/x img", shell_checks._warn_container_root_bind_mount),
    "wait": ("atk agents wait", agents_server_observations.runs_agents_wait),
    "wait-output": (
        "atk agents wait",
        lambda command: wait_output_tracking._is_agents_wait_command({"command": command}),
    ),
    "exit-session": (
        "atk agents-exit-session",
        lambda command: any(map(is_agents_exit_session_command, bash_commands(command))),
    ),
}

_EXECUTED = [
    "CHANGE",
    "( cd /x && CHANGE )",
    "{ CHANGE; }",
    "! CHANGE",
    "for i in a b; do CHANGE; done",
    "for i in a b\ndo\nCHANGE\ndone",
    "while true; do CHANGE; break; done",
    "x=(a b); CHANGE",
    "x+=(a 'b)'); CHANGE",
    "if [[ $x =~ ^(a|b)$ ]]; then CHANGE; fi",
    "case $x in a|b) CHANGE;; esac",
    "cat > memo.md <<'E'\nit's; a (memo\nE\nCHANGE",
    "bash <<'E'\nCHANGE\nE",
    "main() { CHANGE; }; main",
    "bash -c '{ CHANGE; }'",
    'echo "a;b" # note; |\nCHANGE',
    "ls a/{b,c}.py; CHANGE",
    "timeout 5 CHANGE",
]
_DATA = [
    "echo 'CHANGE'",
    "printf '%s\\n' 'x; CHANGE'",
    "grep -rn 'CHANGE' docs | head -5",
    "rg -n 'CHANGE' docs; bash build.sh",
    "cat > memo.md <<'E'\nCHANGE\nE",
    "cat > memo.md <<'E'\n$(CHANGE)\nE\ngit add memo.md",
    "x=('CHANGE'); ls",
    "main() { CHANGE; }; ls",
    "# CHANGE\nls",
    "git tag -a v1 -m 'CHANGE'",
]


@pytest.mark.parametrize("name", _CHECKS)
@pytest.mark.parametrize("form", _EXECUTED)
def test_every_check_finds_the_executed_command(name: str, form: str) -> None:
    target, check = _CHECKS[name]
    assert check(form.replace("CHANGE", target))


@pytest.mark.parametrize("name", _CHECKS)
@pytest.mark.parametrize("form", _DATA)
def test_no_check_reads_text_as_a_command(name: str, form: str) -> None:
    target, check = _CHECKS[name]
    assert not check(form.replace("CHANGE", target))
