"""PowerShellのコマンドを、制御構文は解釈せずに、実行ごとの語へ分ける。  pyfltr: allow-comment"""

from __future__ import annotations

import re

from agent_toolkit._common.bash_tokens import STATIC_UNKNOWN
from agent_toolkit._common.shell_segments import extract_execution_segments, resolve_execution_segment, shell_c_argument

# 引用の中の記号を区切りと読まないよう、先に1文字の印へ置き換える。  # pyfltr: allow-comment
_FIRST_MARK = 0xF0000
_LITERAL = re.compile(
    r"""@'[ \t]*\r?\n(?P<here>.*?)\r?\n'@"""
    r"""|@"[ \t]*\r?\n(?P<expanding_here>.*?)\r?\n"@"""
    r"""|'(?P<single>(?:[^']|'')*)'"""
    r"""|"(?P<double>(?:`.|""|[^"`])*)\""""
    r"""|(?P<blank>`\r?\n|<\#.*?\#>|(?<![^\s;{}()|&])\#[^\n]*)"""
    r"""|`(?P<escaped>.)""",
    re.DOTALL,
)
_VARIABLE = r"\$\{[^}]*\}|\$[\w?^$](?:\w|:(?=\w))*"
_EXPANSION = re.compile(rf"`(?P<escaped>.)|(?P<quote>\"\")|\$\((?:[^()]|\([^()]*\))*\)|{_VARIABLE}", re.DOTALL)
_GROUP = re.compile(r"[$@]?\(([^()]*)\)")
_REDIRECTION = re.compile(r"[\d*]?>&\d|[\d*]?>>?\s*(?P<target>[^\s;|&{}()]+)")
_SEPARATOR = re.compile(r"[;\n{}()|&]")
_PREFIX = re.compile(rf"\s*(?:(?:\[[^\]]*\]\s*)?{STATIC_UNKNOWN}(?:\.\w+|\[[^\]]*\])*\s*[-+*/]?=\s*|return\s+|\.\s+)")


def _expand(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        if (escaped := match["escaped"]) is not None:
            return {"n": "\n", "r": "\r", "t": "\t"}.get(escaped, escaped)
        return '"' if match["quote"] else STATIC_UNKNOWN

    return _EXPANSION.sub(replace, text)


def powershell_commands(command: str) -> tuple[list[tuple[str, ...]], list[str]]:
    """括弧と波括弧の中と代入の右辺も含む各コマンドの語と、リダイレクトで書くファイルを返す。  pyfltr: allow-comment

    括弧の中は外側のコマンドの引数としては読めない値になる。変数の値は、同じコマンドで入れたものも読まず、`STATIC_UNKNOWN`にする。
    """
    literals: list[str] = []

    def stash(match: re.Match[str]) -> str:
        if match["blank"] is not None:
            return " "
        kind = match.lastgroup
        text = match[kind] if kind is not None else ""
        if kind in {"double", "expanding_here"}:
            text = _expand(text if kind == "double" else text.replace('"', '`"'))
        literals.append(text.replace("''", "'") if kind == "single" else text)
        return chr(_FIRST_MARK + len(literals) - 1)

    def restore(text: str) -> str:
        return re.sub(r"[\U000f0000-\U000ffffd]", lambda match: literals[ord(match[0]) - _FIRST_MARK], text)

    text = re.sub(_VARIABLE, STATIC_UNKNOWN, _LITERAL.sub(stash, command))
    sources: list[str] = []
    while (group := _GROUP.search(text)) is not None:
        sources.append(group[1])
        text = text[: group.start()] + STATIC_UNKNOWN + text[group.end() :]
    commands: list[tuple[str, ...]] = []
    outputs: list[str] = []
    for source in [*sources, text]:
        outputs.extend(restore(match["target"]) for match in _REDIRECTION.finditer(source) if match["target"])
        for statement in _SEPARATOR.split(_REDIRECTION.sub(" ", source)):
            words = [restore(word) for word in _PREFIX.sub("", statement, count=1).split()]
            segment = resolve_execution_segment(words)
            if not segment.resolved:
                continue
            script = shell_c_argument(segment.tokens)
            if script is None:
                commands.append(segment.tokens)
            else:
                commands.extend(inner.tokens for inner in extract_execution_segments(script) if inner.resolved)
    return commands, outputs
