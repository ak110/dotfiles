from __future__ import annotations

import dataclasses
import functools


@dataclasses.dataclass(frozen=True)
class HeredocDeclaration:
    operator_start: int
    delimiter: str
    strip_tabs: bool
    expands: bool


@dataclasses.dataclass(frozen=True)
class HeredocBody:
    operator_start: int
    start: int
    end: int
    terminator_end: int
    expands: bool


_HEREDOC_DELIMITER_END = frozenset(" \t\r\n;|&<>()")


_DOUBLE_QUOTE_ESCAPABLE = frozenset('$`"\\\n')


def _heredoc_delimiter(line: str, start: int) -> tuple[str, bool, int] | None:
    pieces: list[str] = []
    quoted = False
    index = start
    while index < len(line) and line[index] not in _HEREDOC_DELIMITER_END:
        char = line[index]
        if char == "\\":
            if index + 1 >= len(line):
                return None
            pieces.append(line[index + 1])
            quoted = True
            index += 2
        elif char == "'":
            end = line.find("'", index + 1)
            if end < 0:
                return None
            pieces.append(line[index + 1 : end])
            quoted = True
            index = end + 1
        elif char == '"':
            index += 1
            while index < len(line) and line[index] != '"':
                if line[index] == "\\" and index + 1 < len(line) and line[index + 1] in _DOUBLE_QUOTE_ESCAPABLE:
                    index += 1
                pieces.append(line[index])
                index += 1
            if index >= len(line):
                return None
            quoted = True
            index += 1
        else:
            pieces.append(char)
            index += 1
    return "".join(pieces), quoted, index


_COMMAND_FRAMES = frozenset({"", "(", "`"})


def _read_bodies(command: str, start: int, declarations: list[HeredocDeclaration]) -> tuple[list[HeredocBody], int]:
    bodies: list[HeredocBody] = []
    cursor = start
    for declaration in declarations:
        body_start = cursor
        body_end = terminator_end = len(command)
        while cursor < len(command):
            line_end = command.find("\n", cursor)
            if line_end < 0:
                line_end = len(command)
            content_end = line_end - (line_end > cursor and command[line_end - 1] == "\r")
            content = command[cursor:content_end]
            candidate = content.lstrip("\t") if declaration.strip_tabs else content
            line_head = cursor
            cursor = line_end + (line_end < len(command))
            if candidate == declaration.delimiter:
                body_end, terminator_end = line_head, line_end
                break
        bodies.append(HeredocBody(declaration.operator_start, body_start, body_end, terminator_end, declaration.expands))
    return bodies, cursor


def heredoc_bodies(command: str) -> list[HeredocBody]:
    return list(_cached_heredoc_bodies(command))


@functools.lru_cache(maxsize=256)
def _cached_heredoc_bodies(command: str) -> tuple[HeredocBody, ...]:
    """引用と置換の入れ子を行をまたいで保ち、コマンドの位置にあるheredocだけを返す。  pyfltr: allow-comment"""
    if "<<" not in command:
        return ()
    bodies: list[HeredocBody] = []
    pending: list[HeredocDeclaration] = []
    frames = [""]
    word_boundary = True
    index = 0
    while index < len(command):
        char = command[index]
        frame = frames[-1]
        at_boundary, word_boundary = word_boundary, False
        if frame in {"'", "$'"}:
            if char == "\\" and frame == "$'":
                index += 1
            elif char == "'":
                frames.pop()
            index += 1
        elif char == "\\":
            index += 2
        elif frame == "`" and char == "`" or frame == '"' and char == '"' or frame == "{" and char == "}":
            frames.pop()
            index += 1
        elif char == "`":
            frames.append("`")
            word_boundary = True
            index += 1
        elif command.startswith("$((", index) or frame in _COMMAND_FRAMES and command.startswith("((", index):
            frames.extend(("+", "+"))
            index += 3 if char == "$" else 2
        elif command.startswith("$(", index):
            frames.append("(")
            word_boundary = True
            index += 2
        elif command.startswith("${", index):
            frames.append("{")
            index += 2
        elif frame == '"':
            index += 1
        elif char == '"':
            frames.append('"')
            index += 1
        elif char == "'" and not (frame == "{" and '"' in frames[:-1]):
            frames.append("$'" if index and command[index - 1] == "$" else "'")
            index += 1
        elif frame == "+" and char in "()":
            if char == "(":
                frames.append("+")
            else:
                frames.pop()
            index += 1
        elif frame not in _COMMAND_FRAMES:
            index += 1
        elif char == "#" and at_boundary:
            line_end = command.find("\n", index)
            index = len(command) if line_end < 0 else line_end
        elif char == "\n":
            word_boundary = True
            found, index = _read_bodies(command, index + 1, pending)
            bodies.extend(found)
            pending = []
        elif command.startswith("<<<", index):
            word_boundary = True
            index += 3
        elif command.startswith("<<", index):
            strip_tabs = command.startswith("-", index + 2)
            line_end = command.find("\n", index)
            line = command[index : len(command) if line_end < 0 else line_end]
            cursor = 2 + strip_tabs
            while cursor < len(line) and line[cursor] in " \t":
                cursor += 1
            parsed = _heredoc_delimiter(line, cursor)
            if parsed is not None and parsed[0]:
                pending.append(HeredocDeclaration(index, parsed[0], strip_tabs, expands=not parsed[1]))
            index += 2 if parsed is None else parsed[2]
        else:
            if char == "(":
                frames.append("(")
            elif char == ")" and frame == "(":
                frames.pop()
            word_boundary = char in " \t;&|()"
            index += 1
    bodies.extend(_read_bodies(command, len(command), pending)[0])
    return tuple(sorted(bodies, key=lambda body: body.operator_start))


def _blank_line(masked: list[str], start: int, end: int, *, separator: bool = False) -> None:
    for index in range(start, end):
        if masked[index] not in {"\r", "\n"}:
            masked[index] = " "
    if separator and start < end:
        masked[start] = ";"


def mask_heredoc_bodies(command: str) -> str:
    """heredocの本文と終端行を空白に置き換える。

    本文の文書の文字列（`pkill`などの禁止語）を実行するコマンドとみなして誤って遮断しないためである。

    pyfltr: allow-comment
    """
    masked = list(command)
    for body in heredoc_bodies(command):
        _blank_line(masked, body.start, body.end)
        _blank_line(masked, body.end, body.terminator_end, separator=True)
    return "".join(masked)
