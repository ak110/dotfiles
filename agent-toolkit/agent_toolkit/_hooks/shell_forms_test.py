from collections.abc import Callable

import pytest

from agent_toolkit._agents_server import wait_output_tracking
from agent_toolkit._common.bash_invocations import bash_commands
from agent_toolkit._common.shell_tokens import is_agents_exit_session_command
from agent_toolkit._hooks import agents_server_observations
from agent_toolkit._hooks.pretooluse import setting_changes, shell_checks, shell_checks_process
from agent_toolkit._hooks.pretooluse.shell_checks_backup import _local_backup_copy
from agent_toolkit._hooks.pretooluse.shell_checks_git import _git_commit_messages, check_shared_stash_creation
from agent_toolkit._testing.shell_forms import DATA, EXECUTED

_KILL_BY_PATTERN = "pk" + "ill -f worker"
_CHECKS: dict[str, tuple[str, Callable[[str], object]]] = {
    "process-kill": (_KILL_BY_PATTERN, shell_checks_process._check_bash_process_kill_by_pattern),
    "self-matching-search": ("kill $(pgrep -f worker)", shell_checks_process._check_bash_self_matching_pgrep),
    "stash": ("git stash", lambda command: check_shared_stash_creation(command, "")),
    "commit-message": ("git commit -m 件名", lambda command: list(_git_commit_messages(command, cwd=""))),
    "commit-message-stdin": (
        "git commit -F - <<< 件名",
        lambda command: list(_git_commit_messages(command, cwd="")),
    ),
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


@pytest.mark.parametrize("name", _CHECKS)
@pytest.mark.parametrize("form", EXECUTED)
def test_every_check_finds_the_executed_command(name: str, form: str) -> None:
    target, check = _CHECKS[name]
    assert check(form.replace("CHANGE", target))


@pytest.mark.parametrize("name", _CHECKS)
@pytest.mark.parametrize("form", DATA)
def test_no_check_reads_text_as_a_command(name: str, form: str) -> None:
    target, check = _CHECKS[name]
    assert not check(form.replace("CHANGE", target))
