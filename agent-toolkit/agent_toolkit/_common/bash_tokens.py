from __future__ import annotations

import dataclasses
import re
import shlex
from collections.abc import Iterator, Sequence

from agent_toolkit._common.heredocs import heredoc_bodies, mask_heredoc_bodies
from agent_toolkit._common.shell_segments import ENV_ASSIGN_PATTERN


@dataclasses.dataclass(frozen=True)
class BashToken:
    value: str
    operator: bool = False
    known: bool = True
    nested: tuple[str, ...] = ()
    assignment: bool = False
    static_value: str = ""
    reserved: bool = False
    unquoted: str = ""
    variable_value: str = ""
    source: str = ""
    literal: str = ""
    heredoc: tuple[str, bool, tuple[str, ...]] | None = None


BASH_REDIRECTION = re.compile(r"[0-9]*(?:&>>|&>|<<-|<<<|>>|<<|<>|<&|>&|>\||>|<)")


_BASH_OPERATORS = ("&&", "||", "|&", ";;&", ";;", ";&", ";", "&", "|", "(", ")", "{", "}", "\n")


_PLAIN_WORD = re.compile(r"[\w@%+=:,./-]+(?=[\s;&|)]|[<>](?!\()|\Z)")


_ARRAY_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=")


UNKNOWN_BASH_WORD = "\x00"


STATIC_UNKNOWN = "\ue000"


def bash_tokens(command: str) -> list[BashToken]:
    heredocs = {body.operator_start: body for body in heredoc_bodies(command)}
    heredoc_substitutions = {
        start: tuple(active_substitutions(command[body.start : body.end])) for start, body in heredocs.items() if body.expands
    }
    masked = mask_heredoc_bodies(command)
    tokens: list[BashToken] = []
    index = 0
    while index < len(masked):
        if masked[index] in " \t\r":
            index += 1
            continue
        if masked.startswith("\\\n", index):
            index += 2
            continue
        if masked[index] == "#":
            end = masked.find("\n", index)
            index = len(masked) if end < 0 else end
            continue
        if masked.startswith("((", index):
            _, index = bash_substitution(command, index)
            tokens.append(BashToken(UNKNOWN_BASH_WORD, known=False))
            continue

        redirect = None if masked[index : index + 2] in {"<(", ">("} else BASH_REDIRECTION.match(masked, index)
        operator = next((value for value in _BASH_OPERATORS if masked.startswith(value, index)), None)
        if operator in {"{", "}"} and not _is_brace_group_boundary(masked, index, tokens):
            operator = None
        if redirect is not None or operator is not None:
            value = redirect.group() if redirect is not None else operator
            assert value is not None
            operator_start = index + len(value) - len(value.lstrip("0123456789"))
            found = heredoc_substitutions.get(operator_start, ()) if redirect else ()
            displays, nested = (tuple(item[index] for item in found) for index in (0, 1))
            body = heredocs.get(operator_start) if redirect else None
            heredoc = None
            if body is not None:
                text = command[body.start : body.end]
                heredoc = text, body.expands and re.search(r"[$`\\]", text) is not None, displays
            tokens.append(BashToken(value, operator=True, nested=nested, heredoc=heredoc))
            index += len(value)
            continue
        word_start = index
        word, index = _bash_word(command, index)
        tokens.append(word)
        if command[word_start:index] == "[[" and (len(tokens) == 1 or tokens[-2].operator or tokens[-2].reserved):
            index = _bash_conditional(command, index, tokens)
    return tokens


def _bash_conditional(command: str, start: int, tokens: list[BashToken]) -> int:
    index = start
    while index < len(command):
        if command[index].isspace() or command[index] in ";&|()<>" and command[index : index + 2] not in {"<(", ">("}:
            index += 1
            continue
        word, end = _bash_word(command, index)
        tokens.append(word)
        if command[index:end] == "]]":
            return end
        index = end
    raise ValueError("閉じない条件式")


def _is_brace_group_boundary(command: str, index: int, tokens: Sequence[BashToken]) -> bool:
    following = command[index + 1 : index + 2]
    if command[index] == "{":
        return not following or following.isspace()
    previous = tokens[-1] if tokens else None
    return (not following or following in " \t\r\n;&|()<>") and (
        previous is None or previous.operator or previous.reserved and previous.value in {"done", "fi", "esac"}
    )


def _bash_word(command: str, start: int) -> tuple[BashToken, int]:
    if (plain := _PLAIN_WORD.match(command, start)) is not None:
        value = plain.group()
        return BashToken(
            value,
            assignment=ENV_ASSIGN_PATTERN.match(value) is not None,
            static_value=value,
            reserved=True,
            unquoted=value,
            variable_value=value,
            source=value,
            literal=value,
        ), plain.end()
    pieces: list[str] = []
    static_pieces: list[str] = []
    variable_pieces: list[str] = []
    nested: list[str] = []
    unquoted: list[str] = []
    quote: str | None = None
    known = True
    index = start
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'":
            if index + 1 >= len(command):
                raise ValueError("閉じないエスケープ")
            if command[index + 1] != "\n":
                pieces.append(command[index : index + 2])
                static_pieces.append(command[index : index + 2])
                variable_pieces.append(command[index : index + 2])
            index += 2
            continue
        if quote is None and command.startswith("$'", index):
            end = index + 2
            while end < len(command) and command[end] != "'":
                end += 2 if command[end] == "\\" else 1
            if end >= len(command):
                raise ValueError("閉じない引用")
            literal = "$'" + command[index + 2 : end].replace("\\'", "'\"'\"'") + "'"
            pieces.append(literal)
            static_pieces.append(literal)
            variable_pieces.append(literal)
            index = end + 1
            continue
        if quote is None and char == "(" and _ARRAY_ASSIGNMENT.fullmatch("".join(unquoted)):
            body, index = bash_substitution(command, index - 1)
            nested.extend(source for token in bash_tokens(body or "") for source in token.nested)
            pieces.append(UNKNOWN_BASH_WORD)
            static_pieces.append(STATIC_UNKNOWN)
            variable_pieces.append(STATIC_UNKNOWN)
            known = False
            continue
        if char == quote:
            quote = None
            pieces.append(char)
            static_pieces.append(char)
            variable_pieces.append(char)
            index += 1
            continue
        if quote != "'" and (
            command.startswith(("$(", "${"), index)
            or char == "`"
            or (quote is None and command[index : index + 2] in {"<(", ">("})
        ):
            start_expansion = index
            body, index = bash_substitution(command, index)
            if body is not None:
                nested.append(body)
            pieces.append(UNKNOWN_BASH_WORD)
            static_pieces.append(STATIC_UNKNOWN)
            reference = re.fullmatch(r"\$\{([a-zA-Z_][a-zA-Z_0-9]*)\}", command[start_expansion:index])
            variable_pieces.append(f"\x00{'!' if quote is None else ''}{reference[1]}\x00" if reference else STATIC_UNKNOWN)
            known = False
            continue
        if (
            quote != "'"
            and char == "$"
            and index + 1 < len(command)
            and (command[index + 1].isalnum() or command[index + 1] in "_@*#?!-$")
        ):
            end = index + 2
            if command[index + 1].isalpha() or command[index + 1] == "_":
                while end < len(command) and (command[end].isalnum() or command[end] == "_"):
                    end += 1
            pieces.append(command[index:end])
            static_pieces.append(STATIC_UNKNOWN)
            reference = command[index + 1 : end]
            variable_pieces.append(
                f"\x00{'!' if quote is None else ''}{reference}\x00"
                if re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", reference)
                else STATIC_UNKNOWN
            )
            known = False
            index = end
            continue
        if quote is None and char in {"'", '"'}:
            quote = char
        elif quote is None and (char.isspace() or char in ";&|()<>"):
            break
        elif (
            quote != "'"
            and char == "$"
            and index + 1 < len(command)
            and (command[index + 1].isalnum() or command[index + 1] in "{_@*#?!-$")
            or quote is None
            and (char in "*?[" or (char == "~" and index == start))
        ):
            known = False
        if quote is None:
            unquoted.append(char)
        pieces.append(char)
        static_pieces.append(STATIC_UNKNOWN if quote is None and (char in "*?[" or (char == "~" and index == start)) else char)
        variable_pieces.append(
            STATIC_UNKNOWN if quote is None and (char in "*?[" or (char == "~" and index == start)) else char
        )
        index += 1
    if quote is not None or not pieces:
        raise ValueError("閉じない引用または未対応の語")
    values = shlex.split("".join(pieces), posix=True)
    if len(values) != 1:
        raise ValueError("シェル語を確定できない")
    value = values[0]
    if value in {"[", "[["}:
        known = True
        static_pieces = variable_pieces = [value]
    if not known:
        assignment = ENV_ASSIGN_PATTERN.match(value)
        value = (assignment.group() if assignment else "") + UNKNOWN_BASH_WORD
    static_value = variable_value = values[0]
    if static_pieces != pieces:
        static_value = shlex.split("".join(static_pieces), posix=True)[0]
        variable_value = shlex.split("".join(variable_pieces), posix=True)[0]
    return BashToken(
        value,
        known=known,
        nested=tuple(nested),
        assignment=ENV_ASSIGN_PATTERN.match("".join(pieces)) is not None,
        static_value=static_value,
        reserved="".join(pieces) == value,
        unquoted="".join(unquoted),
        variable_value=variable_value,
        source=command[start:index],
        literal=values[0],
    ), index


def bash_substitution(command: str, start: int) -> tuple[str | None, int]:
    backtick = command[start] == "`"
    parameter = command.startswith("${", start)
    arithmetic = command.startswith("((", start)
    opening, closing = ("{", "}") if parameter else ("(", ")")
    cursor = start + (1 if backtick else 2)
    body_start = cursor
    heredoc_ends = (
        {body_start + body.start: body_start + body.terminator_end for body in heredoc_bodies(command[body_start:])}
        if not (backtick or parameter or arithmetic) and "<<" in command[body_start:]
        else {}
    )
    depth = 2 if arithmetic else 1
    quote: str | None = None
    while cursor < len(command):
        if quote is None and (body_end := heredoc_ends.get(cursor, cursor)) > cursor:
            cursor = body_end
            continue
        char = command[cursor]
        if char == "\\" and quote != "'":
            cursor += 2
            continue
        if backtick and char == "`":
            return command[body_start:cursor], cursor + 1
        if char == quote:
            quote = None
        elif quote is None and char in {"'", '"'}:
            quote = char
        elif quote != "'" and (command.startswith(("$(", "${"), cursor) or (char == "`" and not backtick)):
            _, cursor = bash_substitution(command, cursor)
            continue
        elif quote is None and char == opening:
            depth += 1
        elif quote is None and char == closing:
            depth -= 1
            if depth == 0:
                body = command[body_start:cursor]
                return (None if parameter or arithmetic or body.startswith("(") else body), cursor + 1
        cursor += 1
    raise ValueError("閉じない置換")


def active_substitutions(body: str) -> Iterator[tuple[str, str]]:
    body = re.sub(r"\\[^\n]|\\\n", lambda match: "" if match[0].endswith("\n") else match[0], body)
    index = 0
    while index < len(body):
        char = body[index]
        if char == "\\":
            index += 2
            continue
        if char == "`" or (body.startswith("$(", index) and not body.startswith("$((", index)):
            try:
                source, end = bash_substitution(body, index)
            except ValueError:
                line_end = body.find("\n", index)
                end = len(body) if line_end < 0 else line_end
                source = ""
            if source is not None:
                yield body[index:end], source
            index = end
            continue
        index += 1
