"""評価の被験のBashのうち、書込先を静的に確かめられない命令を見分ける。  pyfltr: allow-comment

OSの仕組みで書き込める範囲を保証できない被験（Claude Code）では、書込先を静的に求められない命令を
作業領域の外へ書きうるものとして扱う。書き込まないと分かっている命令と、書込先を静的に求められる命令だけを
通し、それ以外（任意のコードを実行するインタープリタ・ビルドツール、未知の展開を書込先に含む命令など）を拒否する。
"""

from __future__ import annotations

import os
import pathlib
import re
from collections.abc import Collection, Sequence

from agent_toolkit._common import shell_cwd
from agent_toolkit._common.bash_invocations import STATIC_UNKNOWN, is_unknown_output, is_unknown_word

# 引数によらずファイルへ書き込まない命令。標準出力のリダイレクトは別に確かめる。  pyfltr: allow-comment
_READ_ONLY = frozenset(
    {
        ":", "[", "[[", "basename", "cat", "cd", "cmp", "column", "comm", "cut", "date", "df", "diff", "dirname",
        "du", "echo", "env", "exit", "expand", "export", "false", "file", "fmt", "fold", "free", "grep", "head",
        "hexdump", "id", "jq", "ls", "md5sum", "nl", "nproc", "od", "paste", "popd", "printenv", "printf", "ps",
        "pushd", "pwd", "readlink", "realpath", "rev", "rg", "seq", "set", "sha1sum", "sha256sum", "sha512sum",
        "sleep", "stat", "tac", "tail", "test", "tr", "true", "type", "uname", "unset", "uptime", "wc", "which",
        "whoami",
    }
)  # fmt: skip
# 書込先を静的に求められる命令。書込先は`subject_write_guard.written_paths`が求める。  pyfltr: allow-comment
_WRITE_ANALYZED = frozenset(
    {"chmod", "chown", "cp", "dd", "ln", "mkdir", "mv", "rm", "rmdir", "shred", "sponge", "tee", "touch", "truncate", "unlink"}
)
_FIND_WRITES = frozenset({"-delete", "-exec", "-execdir", "-fls", "-fprint", "-fprint0", "-fprintf", "-ok", "-okdir"})
_GIT_READ = frozenset(
    {
        "blame", "cat-file", "describe", "diff", "grep", "log", "ls-files", "ls-tree", "merge-base", "rev-list",
        "rev-parse", "shortlog", "show", "status",
    }
)  # fmt: skip
_GIT_LIST_OPTIONS = frozenset({"-a", "-r", "-v", "-vv", "--all", "--list", "--remotes", "--show-current", "--no-color"})
# 標準出力・標準エラー以外の記述子への書込と、読み書きで開くリダイレクト。  pyfltr: allow-comment
# 解析が出力先を追跡しないため未解決とする。  pyfltr: allow-comment
_OTHER_FD_REDIRECT = re.compile(r"(?<![\w&$])(?:[03-9]|\d{2,})(?:>>|>\||>)|<>")
_XARGS = re.compile(r"(?<![\w.-])xargs(?![\w.-])")
_SED_ADDRESS = re.compile(r"^(?:\d+|\$|/(?:[^/\\]|\\.)*/|\\(.)(?:(?!\1).)*\1)(?:[~,+](?:\d+|\$|/(?:[^/\\]|\\.)*/))?\s*!?\s*")


def _unknown(value: str) -> bool:
    return is_unknown_word(value) or STATIC_UNKNOWN in value


def _sed_scripts(arguments: Sequence[str]) -> list[str] | None:
    """sedの命令の本文を返す。本文をファイルから読む場合はNone。  pyfltr: allow-comment"""
    scripts: list[str] = []
    operands: list[str] = []
    explicit = False
    index = 0
    while index < len(arguments):
        arg = arguments[index]
        index += 1
        if arg == "--":
            operands.extend(arguments[index:])
            break
        if arg in {"-f", "--file"} or arg.startswith("--file="):
            return None
        if arg in {"-e", "--expression"}:
            explicit = True
            scripts.append(arguments[index] if index < len(arguments) else "")
            index += 1
        elif arg.startswith("--expression="):
            explicit = True
            scripts.append(arg.split("=", 1)[1])
        elif arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            for position, char in enumerate(arg[1:], 1):
                if char == "f":
                    return None
                if char == "e":
                    explicit = True
                    rest = arg[position + 1 :]
                    scripts.append(rest or (arguments[index] if index < len(arguments) else ""))
                    index += 0 if rest else 1
                    break
                if char in "il":
                    break
        elif not arg.startswith("-"):
            operands.append(arg)
    if not explicit and operands:
        scripts.append(operands[0])
    return scripts


def _sed_writes(script: str) -> bool:
    """sedの本文がファイルへ書く（`w`・`W`）か命令を実行する（`e`、`s`の`w`・`e`フラグ）かを返す。  pyfltr: allow-comment

    構文を解釈できない本文は書く側として扱う。
    """
    if _unknown(script):
        return True
    rest = script
    while rest:
        rest = rest.lstrip(" \t\n;{}")
        if not rest:
            return False
        address = _SED_ADDRESS.match(rest)
        if address is not None:
            rest = rest[address.end() :]
        command, rest = rest[:1], rest[1:]
        if command in {"w", "W", "e"}:
            return True
        if command in {"s", "y"}:
            if not rest:
                return True
            delimiter, parts, index = rest[0], 0, 1
            while index < len(rest) and parts < 2:
                if rest[index] == "\\":
                    index += 1
                elif rest[index] == delimiter:
                    parts += 1
                index += 1
            if parts < 2:
                return True
            flags = re.match(r"[^;\n}]*", rest[index:])
            if command == "s" and flags is not None and re.search(r"[we]", flags[0]):
                return True
            rest = rest[index + (len(flags[0]) if flags is not None else 0) :]
        elif command in {"a", "i", "c", "r", "R", "b", "t", "T", ":", "q", "Q", "l", "L"}:
            # 行の終わりまでを命令の引数として扱い、次の命令へ進む。  pyfltr: allow-comment
            newline = rest.find("\n")
            semicolon = rest.find(";") if command in {"b", "t", "T", "q", "Q", "l", "L"} else -1
            ends = [position for position in (newline, semicolon) if position >= 0]
            rest = rest[min(ends) :] if ends else ""
        elif command not in set("=dDgGhHnNpPxz#"):
            return True
    return False


def _git_reason(arguments: Sequence[str]) -> str | None:
    index = 0
    while index < len(arguments):
        arg = arguments[index]
        if arg in {"-c", "--config-env"} or arg.startswith(("--config-env=", "--exec-path")):
            return "`git -c`などの設定の差し替えは命令の実行を変えうる"
        if arg == "-C":
            index += 2
        elif arg in {"--no-pager", "-P"} or arg.startswith(("--git-dir=", "--work-tree=")):
            index += 1
        else:
            break
    subcommand = arguments[index] if index < len(arguments) else ""
    rest = arguments[index + 1 :]
    if any(arg.startswith("--output") for arg in rest):
        return "`git --output`はファイルへ書き込む"
    if subcommand in _GIT_READ:
        return None
    if subcommand in {"branch", "tag", "remote"} and all(arg in _GIT_LIST_OPTIONS for arg in rest):
        return None
    if subcommand == "stash" and list(rest[:1]) == ["list"]:
        return None
    return f"`git {subcommand}`は書き込まないと確かめられない"


def _command_reason(name: str, arguments: Sequence[str]) -> str | None:
    """命令が書き込みうるのに書込先を静的に求められないとき、その理由を返す。  pyfltr: allow-comment"""
    if name in _READ_ONLY:
        return None
    if name == "find":
        return (
            f"`find {next(arg for arg in arguments if arg in _FIND_WRITES)}`は書込先を決められない"
            if (_FIND_WRITES.intersection(arguments))
            else None
        )
    if name == "sed":
        scripts = _sed_scripts(arguments)
        return "`sed`の本文に書込か命令の実行がある" if scripts is None or any(map(_sed_writes, scripts)) else None
    if name == "sort":
        writes = any(
            arg.startswith("--output") or (arg.startswith("-") and not arg.startswith("--") and "o" in arg) for arg in arguments
        )
        return "`sort -o`はファイルへ書き込む" if writes else None
    if name == "uniq":
        return "`uniq`の2つ目の引数は書込先になる" if len([arg for arg in arguments if not arg.startswith("-")]) > 1 else None
    if name == "tree":
        return "`tree -o`はファイルへ書き込む" if "-o" in arguments else None
    if name == "command":
        return None if list(arguments[:1]) in (["-v"], ["-V"]) else "`command`の実行先を確かめられない"
    if name == "git":
        return _git_reason(arguments)
    return f"`{name}`は書込先を静的に決められない"


def unresolved_reasons(command: str, cwd: str, mocks: Collection[str] = ()) -> list[str]:
    """書込先を静的に確かめられない理由を返す。空ならすべての書込先を`written_paths`で求められる。  pyfltr: allow-comment

    `mocks`は、外へ書き込まないと試行の用意をした側が保証する模擬コマンドの絶対パスで、実行を許す。
    """
    reasons: list[str] = []
    if _XARGS.search(command):
        reasons.append("`xargs`は標準入力から書込先を受け取る")
    if _OTHER_FD_REDIRECT.search(command):
        reasons.append("標準出力・標準エラー以外の記述子へのリダイレクトは書込先を追跡できない")
    invocations = list(shell_cwd.bash_invocation_cwds(command, cwd, effects=True))
    if not invocations and command.strip():
        reasons.append("命令を構文として解析できない")
    for invocation, current in invocations:
        writes = False
        for target in invocation.variable_outputs:
            if is_unknown_output(target) or isinstance(target, str) and _unknown(target):
                reasons.append("リダイレクト先を静的に決められない")
            elif isinstance(target, str):
                writes = writes or not pathlib.PurePath(target).is_absolute()
        tokens = invocation.variable_tokens
        if not invocation.execution_known:
            # `[[ … ]]`は条件式で、書き込む展開は別の呼び出しとして列挙される。  pyfltr: allow-comment
            conditional = invocation.static_tokens[:1] == (STATIC_UNKNOWN * 2,) and invocation.segment.tokens[-1:] == ("]]",)
            if invocation.segment.tokens and not conditional:
                reasons.append(f"実行する命令`{invocation.segment.tokens[0]}`を静的に決められない")
        elif tokens:
            name = pathlib.PurePath(invocation.segment.tokens[0]).name
            if name in _WRITE_ANALYZED:
                writes = True
                if any(_unknown(arg) for arg in tokens[1:]):
                    reasons.append(f"`{name}`の書込先に展開を含む")
            elif current.resolved and os.path.normpath(pathlib.Path(current.path) / tokens[0]) in mocks:
                pass
            elif (reason := _command_reason(name, tokens[1:])) is not None:
                reasons.append(reason)
        if writes and not current.resolved:
            reasons.append("作業ディレクトリを静的に決められない位置で相対パスへ書き込む")
    return list(dict.fromkeys(reasons))
