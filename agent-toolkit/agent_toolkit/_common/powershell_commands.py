from __future__ import annotations

import re

from agent_toolkit._common.bash_invocations import bash_commands, unread_sources
from agent_toolkit._common.bash_tokens import STATIC_UNKNOWN
from agent_toolkit._common.shell_segments import resolve_execution_segment, shell_c_argument

# 引用の中の記号を区切りと読まないよう、先に1文字の印へ置き換える。 pyfltr: allow-comment(判断の理由)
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


def powershell_unread_sources(command: str) -> tuple[str, ...]:
    if re.search("['\"]", _LITERAL.sub(" ", command)):
        return (command,)
    scripts = [script for tokens in _statements(command)[0] if (script := shell_c_argument(tokens)) is not None]
    return tuple(source for script in scripts for source in unread_sources(script))


def powershell_commands(command: str) -> tuple[list[tuple[str, ...]], list[str]]:
    commands: list[tuple[str, ...]] = []
    statements, outputs = _statements(command)
    for tokens in statements:
        script = shell_c_argument(tokens)
        commands.extend([tokens] if script is None else bash_commands(script))
    return commands, outputs


def _statements(command: str) -> tuple[list[tuple[str, ...]], list[str]]:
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
            if segment.resolved:
                commands.append(segment.tokens)
    return commands, outputs
