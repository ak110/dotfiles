r"""PreToolUse統合フックのBashコマンドに対する実害保護と手順支援。"""

from __future__ import annotations

import os
import re
import sys
lazy from collections.abc import Sequence

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._common import wait_schedule
lazy from agent_toolkit._common.bash_invocations import (
    atk_advisory_tokens,
    extract_bash_effects,
    extract_bash_invocations,
    heredoc_command_substitutions,
    is_read_predicate,
)
lazy from agent_toolkit._common.shell_segments import extract_execution_segments
lazy from agent_toolkit._hooks.notice import _WARN_TAG
lazy from agent_toolkit._hooks.notice import mark_treated as _mark_treated
lazy from agent_toolkit._hooks.notice_render import atk_output_loss, blocked_unquoted_heredoc, git_bash_path, unquoted_heredoc
lazy from agent_toolkit._hooks.notice_text import SHELL_READ_DROPS_ERRORS
lazy from agent_toolkit._hooks.pretooluse.notices import _block_notice, _llm_notice
lazy from agent_toolkit._hooks.pretooluse.shell_checks_container import (
    _warn_container_root_bind_mount,
)
lazy from agent_toolkit._hooks.pretooluse.shell_checks_git import (
    _GIT_GREP_PATTERN_FILE_OPTIONS,
    _GIT_GREP_PATTERN_OPTIONS,
    _GLOBAL_OPTIONS_LOCATING_REPOSITORY,
    _GLOBAL_OPTIONS_POSSIBLY_AFFECTING_MESSAGE,
    _GLOBAL_OPTIONS_WITH_VALUE,
    _git_commit_messages,
    _git_commit_warning,
    _git_subcommand_tokens,
    _warn_git_rev_parse_short_multiple,
    git_commit_options,
    git_subcommand_tokens,
)
lazy from agent_toolkit._hooks.pretooluse.shell_checks_process import (
    _check_bash_process_kill_by_pattern,
    _check_bash_self_matching_pgrep,
)
lazy from agent_toolkit._hooks.pretooluse.shell_checks_search import (
    _GIT_GREP_VALUED_OPTIONS,
    _check_bash_option_after_terminator,
)

__all__ = [
    "_GIT_GREP_PATTERN_FILE_OPTIONS",
    "_GIT_GREP_PATTERN_OPTIONS",
    "_GIT_GREP_VALUED_OPTIONS",
    "_GLOBAL_OPTIONS_LOCATING_REPOSITORY",
    "_GLOBAL_OPTIONS_POSSIBLY_AFFECTING_MESSAGE",
    "_GLOBAL_OPTIONS_WITH_VALUE",
    "_check_bash_option_after_terminator",
    "_check_bash_process_kill_by_pattern",
    "_check_bash_self_matching_pgrep",
    "_git_commit_warning",
    "_git_commit_messages",
    "_git_subcommand_tokens",
    "_warn_container_root_bind_mount",
    "_warn_git_rev_parse_short_multiple",
    "git_commit_options",
    "git_subcommand_tokens",
]


def _check_read_predicate_stderr_discard(command: str) -> str | None:
    for invocation in extract_bash_invocations(command):
        if is_read_predicate(invocation.segment.tokens) and invocation.outputs[1] == "/dev/null":
            return _llm_notice(SHELL_READ_DROPS_ERRORS, tag=_WARN_TAG, subject=command, removable_cause=True)
    return None


_ATK_PROCESS_LOOP_CONTROL_SUBCOMMANDS = frozenset({"status", "tell", "handoff", "stop"})


"""`atk wi process-loop`のうち常駐を起動せずに結果を返すサブコマンド。"""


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
    """atkの出力接続とwaitの背景化へ、結果を受領する手段を警告する。 pyfltr: allow-comment

    `atk`はエージェント環境で短い出力を直接表示し、長い出力を自ら保存して保存先を示す。
    パイプかリダイレクトを介すと終了コードと警告を同じ呼び出しで観測できず、保存先の行が後段かファイルへ渡り、
    結果を得るまでに再読の呼び出しが増える。出力の接続先はファイル（`/dev/null`を含む）、別のファイル記述子、
    未確定のパスを区別せず、標準出力と標準エラーの最終的な接続先が呼び出し元から引き継いだ1と2から変わったかだけで判定する。
    常駐と追従の表示は保存の対象外のため、リダイレクトの判定から除く。
    引数やheredoc本文のリテラル、未知の実行位置は判定せず、ホストが管理する背景実行は通す。
    保存結果や状態の再照会で受領を回復できる手順支援のため、警告とする。
    """
    saw_atk = False
    for invocation in extract_bash_effects(command):
        tokens = atk_advisory_tokens(invocation)
        if not tokens:
            continue
        saw_atk = True
        is_wait = tokens[1:3] == ("agents", "wait")
        shell_background = is_wait and invocation.background
        redirected = invocation.outputs_without_pipes != (1, 2) and not _is_atk_resident_display(tokens)
        if not (shell_background or invocation.output_pipe or redirected):
            continue
        claude_bash = is_claude and "CLAUDECODE" in os.environ
        return _llm_notice(
            atk_output_loss(
                is_wait=is_wait,
                shell_background=shell_background,
                output_pipe=invocation.output_pipe,
                redirected=redirected,
                host_background=claude_bash and not wait_schedule.background_tasks_disabled(),
                claude_bash=claude_bash,
            ),
            tag=_WARN_TAG,
            subject=command,
            removable_cause=True,
            count_repeats=True,
        )
    if saw_atk:
        _mark_treated("pretooluse", "bash_atk_output_loss")
    return None


def _check_bash_unquoted_heredoc_substitution(command: str) -> tuple[str, bool] | None:
    """本文のバッククォート置換は遮断し、それ以外のコマンド置換は警告する。

    Markdownのコード表記は本文の文字列のつもりで書くことが多く、警告では同じ呼び出しでの誤実行を防げないため遮断する。

    pyfltr: allow-comment
    """
    found = heredoc_command_substitutions(command)
    if not found:
        return None
    if any(text.startswith("`") for text in found):
        reason, details = blocked_unquoted_heredoc(substitutions=found)
        return _block_notice(reason, details=details, check=Check.MISTAKE), True
    return _llm_notice(unquoted_heredoc(substitutions=found), tag=_WARN_TAG, removable_cause=True), False


_SHELL_ASSIGNMENT_PATTERN = re.compile(r"^([A-Za-z_]\w*)=(.*)$", re.DOTALL)


_DRIVE_LETTER_PATH_PATTERN = re.compile(r"[A-Za-z]:[/\\]")


_PATH_ELEMENT_VARIABLE_PATTERN = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")


def _segment_assignments(raw_tokens: Sequence[str]) -> list[tuple[str, str]]:
    assignments: list[tuple[str, str]] = []
    index = 0
    while index < len(raw_tokens) and (match := _SHELL_ASSIGNMENT_PATTERN.match(raw_tokens[index])):
        assignments.append((match.group(1), match.group(2)))
        index += 1
    if index < len(raw_tokens) and raw_tokens[index] == "export":
        for token in raw_tokens[index + 1 :]:
            if match := _SHELL_ASSIGNMENT_PATTERN.match(token):
                assignments.append((match.group(1), match.group(2)))
    return assignments


def _drive_letter_path_elements(value: str, assigned: dict[str, str]) -> list[str]:
    found: list[str] = []
    for position in range(len(value)):
        if position > 0 and value[position - 1] != ":":
            continue
        rest = value[position:]
        if _DRIVE_LETTER_PATH_PATTERN.match(rest):
            end = rest.find(":", 2)
            found.append(rest if end < 0 else rest[:end])
            continue
        variable = _PATH_ELEMENT_VARIABLE_PATTERN.match(rest)
        if variable is None:
            continue
        name = variable.group(1) or variable.group(2)
        assigned_value = assigned.get(name)
        if assigned_value is not None and _DRIVE_LETTER_PATH_PATTERN.match(assigned_value):
            found.append(f"${name}（代入値: {assigned_value}）")
    return found


def _warn_windows_drive_letter_path(command: str, *, is_codex: bool) -> str | None:
    """WindowsのGit BashでPATHへドライブ文字形式の要素を加えるコマンドへ警告本文を返す。

    Git Bash（MSYS2）のPATHはコロン区切りでドライブ文字形式を変換しないため、`C:/x`は`C`と`/x`の2要素に分かれ、
    意図したディレクトリが検索されない。その結果を根拠に結論を下す前に気付けるよう、実行の直前に判定する。

    判定の結論は警告とする。根拠は`agent-basics:agent-hook-design/references/claude-hooks-block-warn.md`
    「遮断と警告の選択」にある。誤ったPATHはコマンドを失敗させずに誤った結果を返し、
    その結果が誤った結論の根拠になる。判定はコマンド文字列から機械的に確定でき、実行を止めないため誤検出の費用も小さい。
    影響はそのコマンドのプロセス環境に閉じ、正しい形式で再実行すれば是正できるため遮断はしない。
    反復しても母集団の欠落や工程の停止を招かないため、反復時の昇格もしない。

    対象はWindows上のClaude CodeのBashツールに限る。CodexはPowerShell（PATHはセミコロン区切り）で
    シェルを実行し、Windows以外ではドライブ文字形式のパスが通常の操作で現れない。
    継承した環境変数の展開、コマンド置換および別のBash呼び出しで代入した変数は、値をhookの入力から
    確定できないため判定しない。
    """
    if sys.platform != "win32" or is_codex:
        return None
    assigned: dict[str, str] = {}
    found: list[str] = []
    for segment in extract_execution_segments(command):
        for name, value in _segment_assignments(segment.raw_tokens):
            if name == "PATH":
                found.extend(_drive_letter_path_elements(value, assigned))
            assigned[name] = value
    if not found:
        return None
    return _llm_notice(
        git_bash_path(entries=found),
        tag=_WARN_TAG,
        removable_cause=True,
        subject=command,
    )
