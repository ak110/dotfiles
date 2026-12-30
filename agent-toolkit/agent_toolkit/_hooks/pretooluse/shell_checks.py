from __future__ import annotations

import os
import re
import sys
lazy from collections.abc import Sequence

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common import delegated_session, wait_schedule
lazy from agent_toolkit._common.bash_invocations import (
    atk_advisory_tokens,
    extract_bash_effects,
    heredoc_command_substitutions,
)
lazy from agent_toolkit._common.shell_tokens import is_agents_wait_arguments
lazy from agent_toolkit._hooks.notice import _WARN_TAG
lazy from agent_toolkit._hooks.notice import mark_treated as _mark_treated
lazy from agent_toolkit._hooks.notice_render import atk_output_loss, blocked_unquoted_heredoc, git_bash_path
lazy from agent_toolkit._hooks.pretooluse.notices import _block_notice, _llm_notice
lazy from agent_toolkit._hooks.pretooluse.shell_checks_container import (
    _warn_container_root_bind_mount,
)
lazy from agent_toolkit._hooks.pretooluse.shell_checks_git import (
    _GIT_GREP_PATTERN_FILE_OPTIONS,
    _GIT_GREP_PATTERN_OPTIONS,
    _GLOBAL_OPTIONS_LOCATING_REPOSITORY,
    _git_commit_messages,
    _git_commit_warning,
    git_commit_options,
    git_subcommand_tokens,
)
lazy from agent_toolkit._hooks.pretooluse.shell_checks_process import (
    _check_bash_ignored_errexit,
    _check_bash_process_kill_by_pattern,
    _check_bash_self_matching_pgrep,
    _check_bash_waits_on_newest_output,
)
lazy from agent_toolkit._hooks.pretooluse.shell_checks_scan import _check_bash_whole_scan
lazy from agent_toolkit._hooks.pretooluse.shell_checks_search import (
    _GIT_GREP_VALUED_OPTIONS,
    _check_bash_option_after_terminator,
)

__all__ = [
    "_GIT_GREP_PATTERN_FILE_OPTIONS",
    "_GIT_GREP_PATTERN_OPTIONS",
    "_GIT_GREP_VALUED_OPTIONS",
    "_GLOBAL_OPTIONS_LOCATING_REPOSITORY",
    "_check_bash_ignored_errexit",
    "_check_bash_option_after_terminator",
    "_check_bash_process_kill_by_pattern",
    "_check_bash_self_matching_pgrep",
    "_check_bash_waits_on_newest_output",
    "_check_bash_whole_scan",
    "_git_commit_warning",
    "_git_commit_messages",
    "_warn_container_root_bind_mount",
    "git_commit_options",
    "git_subcommand_tokens",
]


_ATK_PROCESS_LOOP_CONTROL_SUBCOMMANDS = frozenset({"status", "tell", "handoff", "stop"})


def _is_atk_resident_display(tokens: tuple[str, ...]) -> bool:
    arguments = tokens[1:]
    if arguments[:1] == ("serve",):
        return True
    if arguments[:2] == ("wi", "process-loop"):
        return not any(token in _ATK_PROCESS_LOOP_CONTROL_SUBCOMMANDS for token in arguments[2:])
    return arguments[:2] == ("agents", "logs") and any(
        token == "--follow" or token.startswith("--follow=") for token in arguments[2:]
    )


def _check_bash_atk_output_loss(command: str, *, is_claude: bool) -> str | None:
    claude_bash = is_claude and delegated_session.is_claude_shell(os.environ)
    saw_atk = False
    for invocation in extract_bash_effects(command):
        tokens = atk_advisory_tokens(invocation)
        if not tokens:
            continue
        if not {"-h", "--help"}.isdisjoint(tokens[1:]):
            continue
        saw_atk = True
        is_wait = is_agents_wait_arguments(tokens[1:])
        if claude_bash and not is_wait:
            continue
        shell_background = is_wait and invocation.background
        if claude_bash:
            # 警告は実行の後に届き、送り先へは全文が渡るので、結果を失う入力だけを知らせる。 pyfltr: allow-comment(外部制約)
            output_pipe = False
            redirected = invocation.variable_outputs[0] == "/dev/null"
        else:
            output_pipe = invocation.output_pipe
            stdout, stderr = invocation.variable_outputs
            verification_files = (
                tokens[1:5] == ("run-script", "verification", "--", "run")
                and isinstance(stdout, str)
                and isinstance(stderr, str)
                and stdout != stderr
                and "/dev/null" not in (stdout, stderr)
            )
            redirected = invocation.outputs_without_pipes != (1, 2) and not (
                _is_atk_resident_display(tokens) or verification_files
            )
        if not (shell_background or output_pipe or redirected):
            continue
        return _llm_notice(
            atk_output_loss(
                is_wait=is_wait,
                shell_background=shell_background,
                output_pipe=output_pipe,
                redirected=redirected,
                host_background=claude_bash and not wait_schedule.background_tasks_disabled(),
                claude_bash=claude_bash,
            ),
            tag=_WARN_TAG,
            subject=command,
            count_repeats=True,
        )
    if saw_atk:
        _mark_treated("pretooluse", "bash_atk_output_loss")
    return None


def _check_bash_unquoted_heredoc_substitution(command: str) -> str | None:
    """`$(…)`は展開を意図した使い方なので止めない。
    Markdownのコード表記は本文の文字列のつもりで書くことが多く、警告では同じ呼び出しでの誤実行を防げないため
    遮断する。 pyfltr: allow-comment(判断の理由)
    """
    found = heredoc_command_substitutions(command)
    if not any(text.startswith("`") for text in found):
        return None
    reason, details = blocked_unquoted_heredoc(substitutions=found)
    return _block_notice(reason, details=details, check=Check.MISTAKE)


_DRIVE_LETTER_ELEMENT_PATTERN = re.compile(r"(?:^|(?<=:))[A-Za-z]:[/\\][^:]*")


def _exports(tokens: Sequence[str]) -> bool:
    return tokens[:1] == ("export",)


def _warn_windows_drive_letter_path(command: str, *, is_codex: bool) -> str | None:
    """Git Bash（MSYS2）のPATHはコロン区切りでドライブ文字形式を変換しないため、`C:/x`は`C`と`/x`の2要素に分かれ、意図し
    たディレクトリが検索されない。 pyfltr: allow-comment(外部制約)
    """
    if sys.platform != "win32" or is_codex:
        return None
    found = [
        element
        for invocation in extract_bash_effects(command)
        for assignment in (*invocation.assignments, *invocation.variable_tokens[1:] * _exports(invocation.variable_tokens))
        if assignment.startswith("PATH=")
        for element in _DRIVE_LETTER_ELEMENT_PATTERN.findall(assignment.removeprefix("PATH="))
    ]
    if not found:
        return None
    return _llm_notice(
        git_bash_path(entries=found),
        tag=_WARN_TAG,
        subject=command,
    )
