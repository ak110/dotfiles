"""列挙の結果を受けて読む操作が、役割文書を読み得ないかを判定する。

振り返りの準備は、`ls`・`find`・`grep -l`の結果をコマンド置換か`while read`で受けて読む操作を、
列挙の条件（globや`-name`の固定の末尾、列挙するディレクトリ）から`.subagent.md`になり得ないと判定できる時だけ
未確定から外す。値の解決は`session_evidence_static.StaticValues`の固定の代入と`for`の展開を使う。

pyfltr: allow-comment
"""

from __future__ import annotations

import dataclasses
import posixpath
import re
from collections.abc import Callable, Sequence

import session_evidence_execution
import session_evidence_static

MARK = session_evidence_static.SUBSTITUTION_MARK
_FILTERS = frozenset({"head", "tail", "sort", "uniq", "grep"})
_PATTERN_OPTIONS = frozenset({"-name", "-iname", "-path", "-ipath", "-wholename"})
_WHILE_READ = re.compile(r"\|\s*while\s+(?:IFS=\S*\s+)?read\s+(?:-\w+\s+)*([A-Za-z_]\w*)\s*;\s*do\b")
_VARIABLE = re.compile(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)")
_GLOB_CHARS = "*?["


@dataclasses.dataclass(frozen=True)
class Safety:
    substitutions_safe: bool
    read_variables: dict[str, frozenset[str]]
    commands: frozenset[tuple[str, tuple[str, ...]]]


def _base_directory(words_list: Sequence[Sequence[str]]) -> str | None:
    base = None
    for words in words_list:
        if len(words) == 2 and words[0] == "cd" and words[1].startswith("/") and not _dynamic(words[1]):
            base = words[1]
    return base


def _dynamic(word: str) -> bool:
    return any(char in word for char in "$`" + _GLOB_CHARS + "{}~" + MARK)


def _outside_role_directories(directory: str, base: str | None, role_directories: tuple[str, ...]) -> bool:
    if _dynamic(directory):
        return False
    if not directory.startswith("/"):
        if base is None:
            return False
        directory = posixpath.join(base, directory)
    normalized = posixpath.normpath(directory)
    return not normalized.endswith(role_directories) and not normalized.endswith(".subagent.md")


def _pattern_safe(pattern: str, may_name: Callable[[str], bool]) -> bool:
    return not may_name(pattern)


def _enumerator_safe(
    words: Sequence[str], base: str | None, may_name: Callable[[str], bool], role_directories: tuple[str, ...]
) -> bool:
    if not words:
        return False
    executable = posixpath.basename(words[0])
    args = list(words[1:])
    if executable == "ls":
        operands = [arg for arg in args if not arg.startswith("-")]
        if not operands:
            return base is not None and _outside_role_directories(base, None, role_directories)
        return all(
            _pattern_safe(operand, may_name)
            if any(char in operand for char in _GLOB_CHARS)
            else _outside_role_directories(operand, base, role_directories)
            for operand in operands
        )
    if executable == "find":
        index = 0
        while index < len(args) and not args[index].startswith(("-", "(", "!")):
            index += 1
        paths, expression = args[:index], args[index:]
        if any(token in {"-o", "-or", "!", "-not"} for token in expression):
            return False
        patterns = [expression[position + 1] for position, token in enumerate(expression[:-1]) if token in _PATTERN_OPTIONS]
        if patterns:
            return all(_pattern_safe(pattern, may_name) for pattern in patterns)
        return bool(paths) and all(_outside_role_directories(path, base, role_directories) for path in paths)
    if executable == "grep":
        listing = any(arg in {"--files-with-matches", "--files-without-match"} or re.match(r"^-[^-]*[lL]", arg) for arg in args)
        if not listing:
            return False
        includes = [arg.split("=", 1)[1] for arg in args if arg.startswith("--include=")]
        if includes:
            return all(_pattern_safe(pattern, may_name) for pattern in includes)
        targets = session_evidence_execution.command_file_inputs(executable, tuple(args))
        return bool(targets) and all(
            _pattern_safe(target, may_name)
            if any(char in target for char in _GLOB_CHARS)
            else _outside_role_directories(target, base, role_directories)
            for target in targets
        )
    return False


def _filter(words: Sequence[str]) -> bool:
    if not words or posixpath.basename(words[0]) not in _FILTERS:
        return False
    operands = [arg for arg in words[1:] if not arg.startswith("-") and not arg.isdigit()]
    if words[0] == "grep":
        return len(operands) <= 1 and not any(
            arg in {"-o", "--only-matching"} or re.match(r"^-[^-]*[lLrR]", arg) for arg in words[1:]
        )
    return not operands


def _pipeline_safe(
    pipeline: Sequence[Sequence[str]],
    values: session_evidence_static.StaticValues,
    base: str | None,
    may_name: Callable[[str], bool],
    role_directories: tuple[str, ...],
) -> bool:
    if not pipeline:
        return False
    first, *rest = pipeline
    variants = values.variants(first)
    return all(_enumerator_safe(words, base, may_name, role_directories) for words in variants) and all(
        _filter(words) for words in rest
    )


def _split(commands: Sequence[session_evidence_execution.SimpleCommand]) -> tuple[str | None, list[str]]:
    sources = list(dict.fromkeys(command.source for command in commands))
    parents = [source for source in sources if MARK in source]
    if len(parents) != 1:
        return None, [] if not parents else sources
    return parents[0], [source for source in sources if source != parents[0]]


def substitution_values(
    commands: Sequence[session_evidence_execution.SimpleCommand],
) -> dict[str, session_evidence_static.StaticValues]:
    parent, children = _split(commands)
    if parent is None:
        return {}
    before: list[tuple[str, ...]] = []
    for command in commands:
        if command.source != parent:
            continue
        if any(MARK in word for word in command.words):
            break
        before.append(command.words)
    return {
        child: session_evidence_static.StaticValues(
            [*before, *(command.words for command in commands if command.source == child)], f"{parent}\n{child}"
        )
        for child in children
    }


def analyze(
    commands: Sequence[session_evidence_execution.SimpleCommand],
    values: dict[str, session_evidence_static.StaticValues],
    may_name: Callable[[str], bool],
    role_directories: tuple[str, ...],
) -> Safety:
    sources = list(dict.fromkeys(command.source for command in commands))
    parent, children = _split(commands)
    safe_commands: set[tuple[str, tuple[str, ...]]] = set()
    substitutions_safe = parent is not None or not any(MARK in source for source in sources)
    parent_words = [command.words for command in commands if command.source == parent]
    for child in children if parent is not None else []:
        words_list = [command.words for command in commands if command.source == child]
        if re.search(r";|&&|\|\||\n", child) or not _pipeline_safe(
            words_list, values[child], _base_directory(parent_words), may_name, role_directories
        ):
            substitutions_safe = False
            continue
        safe_commands.update((child, tuple(words)) for words in words_list)
    read_variables: dict[str, frozenset[str]] = {}
    for source in sources:
        names = set()
        words_list = [command.words for command in commands if command.source == source]
        # 名前だけを出す列挙（`find … -name X | wc -l`）も、条件が役割文書になり得なければ外す。  pyfltr: allow-comment
        base = _base_directory(words_list)
        safe_commands.update(
            (source, tuple(words))
            for words in words_list
            if all(_enumerator_safe(variant, base, may_name, role_directories) for variant in values[source].variants(words))
        )
        for match in _WHILE_READ.finditer(source):
            head = re.split(r";|&&|\|\||\n", source[: match.start()])[-1]
            pipeline = [command.words for command in session_evidence_execution.shell_simple_commands(head)]
            if not _pipeline_safe(pipeline, values[source], _base_directory(words_list), may_name, role_directories):
                continue
            names.add(match[1])
            safe_commands.update((source, tuple(words)) for words in pipeline)
            safe_commands.add((source, ("read", match[1])))
        read_variables[source] = frozenset(names)
    return Safety(substitutions_safe, read_variables, frozenset(safe_commands))


def target_safe(
    target: str,
    source: str,
    safety: Safety,
    values: session_evidence_static.StaticValues,
    may_name: Callable[[str], bool],
) -> bool:
    replaced = target
    for _ in range(4):
        match = _VARIABLE.search(replaced)
        if match is None:
            break
        name = match[1] or match[2]
        if name in safety.read_variables.get(source, frozenset()):
            value = "x"
        else:
            supplies = values.supplies(name)
            # `for x in $f`の`x`は、置換を受けた`f`の値を1語ずつ受けるため、`f`をたどって判定する。  pyfltr: allow-comment
            if not supplies or len(set(supplies)) != 1 or (MARK not in supplies[0] and not _VARIABLE.fullmatch(supplies[0])):
                return False
            value = supplies[0]
        replaced = replaced[: match.start()] + value + replaced[match.end() :]
    if MARK in replaced:
        if not safety.substitutions_safe:
            return False
        replaced = replaced.replace(MARK, "x")
    replaced = replaced.replace('"', "")
    if _dynamic(replaced):
        return False
    return not may_name(replaced) and not replaced.endswith(".subagent.md")
