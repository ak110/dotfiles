from __future__ import annotations

import collections
import json
import pathlib
import re
from typing import Any, Literal, NamedTuple

import session_evidence_enumeration
import session_evidence_execution
import session_evidence_powershell
import session_evidence_static
from agent_toolkit._common import codex_execution_inputs, shell_segments, shell_tokens, task_documents
from session_evidence_extract import _CollectedRecord, _role_document
from session_evidence_tool_calls_records import _record_tool_calls, _recorded_input, _ToolCall


def _definition_read_targets(tool: str, inputs: dict[str, Any], text: str) -> list[str]:
    reads, _unresolved = _definition_read_operations(tool, inputs, text)
    return list(dict.fromkeys(target for row in reads for target in row["targets"]))


def _definition_read_operations(
    tool: str, inputs: dict[str, Any], text: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    name = tool.rsplit("__", 1)[-1].rsplit(".", 1)[-1]
    if name in {"Read", "read_file", "read"}:
        path = inputs.get("file_path", inputs.get("filePath", inputs.get("path", inputs.get("Path"))))
        direct_reads = [{"input": inputs, "targets": [path]}] if isinstance(path, str) and path.endswith(".subagent.md") else []
        return direct_reads, []
    if name.casefold() != "exec" and name not in {"Bash", "bash", "shell", "exec_command", "CommandExecution", "run_command"}:
        return [], []
    if name in {"Bash", "bash", "shell", "exec_command", "run_command"} and not any(
        key in inputs for key in ("command", "cmd", "CommandLine")
    ):
        return [], []
    command = inputs.get("command", inputs.get("cmd", inputs.get("CommandLine", text)))
    if name in {"CommandExecution", "shell", "exec_command"}:
        if isinstance(command, list) and all(isinstance(arg, str) for arg in command):
            invocation = " ".join(command)
        else:
            invocation = command
        if isinstance(invocation, str) and (prefix := session_evidence_powershell.COMMAND.match(invocation)):
            original = {"operation": 1, "input": invocation, "command": invocation}
            return session_evidence_powershell.definition_reads(invocation[prefix.end() :], original)
    if not isinstance(command, str):
        return [], [{"input": inputs, "reason": "実行入力が文字列として記録されていない"}]
    reads: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    observations = session_evidence_execution.command_input_observations(tool, command)
    resolved = _cell_command_values(command) if name.casefold() == "exec" else []
    if len(resolved) != len(observations):
        resolved = [None] * len(observations)
    for operation, (observation, values) in enumerate(zip(observations, resolved, strict=True), 1):
        value = observation["command"]
        template = observation.get("command_template")
        if value is None and template is not None:
            value = template
        if value is None:
            operation_reads: list[dict[str, Any]] = []
            operation_unresolved: list[dict[str, Any]] = [{"operation": operation, **observation}]
        else:
            original = {"operation": operation, "input": observation["input"]}
            operation_reads, operation_unresolved = _command_reads(value, original, template=template is not None)
        if operation_unresolved and values is not None:
            # 現行で未確定の操作だけを、同じセルの文字列で確定した値で判定し直す。  # pyfltr: allow-comment
            operation_reads, operation_unresolved = [], []
            for element, resolved_value in values:
                original = {"operation": operation, "input": observation["input"], "resolution": _CELL_RESOLUTION}
                if element is not None:
                    original["element"] = element
                element_reads, element_unresolved = _command_reads(resolved_value, original, template=False, confirmed=True)
                operation_reads.extend(element_reads)
                operation_unresolved.extend(element_unresolved)
        reads.extend(operation_reads)
        unresolved.extend(operation_unresolved)
    return reads, unresolved


def _command_reads(
    value: str, original: dict[str, Any], *, template: bool, confirmed: bool = False
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    reads: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    commands = session_evidence_execution.shell_simple_commands(value)
    values = {
        source: session_evidence_static.StaticValues([simple.words for simple in commands if simple.source == source], source)
        for source in {simple.source for simple in commands}
    }
    values.update(session_evidence_enumeration.substitution_values(commands))
    safety = session_evidence_enumeration.analyze(commands, values, _may_name_definition, _ROLE_DOCUMENT_DIRECTORIES)
    for position, simple in enumerate(commands, 1):
        segment = {**original, "segment": position, "command": value}
        if not simple.parsed:
            unresolved.append({**segment, "reason": "シェル区間の構文を静的に解析できない"})
            continue
        for words in values[simple.source].variants(simple.words):
            simple_reads, simple_unresolved = _simple_command_reads(
                list(words), value, segment, template=template, confirmed=confirmed
            )
            if template and simple_reads:
                unresolved.extend({**row, "reason": "読取を含む実行引数に動的展開がある"} for row in simple_reads)
            else:
                reads.extend(simple_reads)
            unresolved.extend(row for row in simple_unresolved if not _enumerated(row, simple, safety, values[simple.source]))
    return reads, unresolved


_ENUMERATION_REASONS = frozenset({"検索がたどるディレクトリ内の対象を静的に確定できない"})


def _enumerated(
    row: dict[str, Any],
    simple: session_evidence_execution.SimpleCommand,
    safety: session_evidence_enumeration.Safety,
    values: session_evidence_static.StaticValues,
) -> bool:
    if row["reason"] in _ENUMERATION_REASONS | {_CONFIRMED_UNKNOWN_READ}:
        return (simple.source, tuple(simple.words)) in safety.commands
    if row["reason"] == "読取対象に動的展開がある":
        return session_evidence_enumeration.target_safe(
            row["target_input"], simple.source, safety, values, _may_name_definition
        )
    return False


_CELL_RESOLUTION = "同じセルの文字列リテラルから確定したコマンド"
"""Codexのセルで、補間・短縮記法・配列の`map`の値を同じセルの文字列だけで確定した操作に付ける印。

pyfltr: allow-comment
"""

_NON_READING_COMMANDS = frozenset({"ls", "pwd", "echo", "printf", "true", "date", "which", "cd"})
"""同じセルで確定したコマンドのうち、ファイルの本文を出力しないと扱う実行ファイル。

pyfltr: allow-comment
"""

_CONFIRMED_UNKNOWN_READ = "同じセルで確定したコマンドが読む対象を静的に確定できない"


def _confirmed_non_reading(executable: str, args: Any, tokens: Any) -> bool:
    """同じセルで確定したコマンドが、ファイルの本文を読まないと分かっている呼び出しかを返す。

    入力のリダイレクトがある呼び出しは読み得るとする。`atk`は引数がすべて固定の語で`--help`か`-h`を含む呼び出しだけを、
    ヘルプの表示で終わるため読まないとする。他の実行ファイルの`--help`は実装によらず一律には扱わない。

    pyfltr: allow-comment
    """
    if any(str(token).startswith("<") for token in tokens):
        return False
    if executable == "atk":
        return any(arg in {"--help", "-h"} for arg in args) and not any(
            char in str(arg) for arg in args for char in _DYNAMIC_CHARS
        )
    if executable in {"cut", "wc"}:
        return all(str(arg).startswith("-") for arg in args)
    return executable in _NON_READING_COMMANDS


_JS_IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")
_JS_KEYWORDS = frozenset(
    {"if", "while", "for", "switch", "catch", "with", "function", "return", "typeof", "await", "async", "new", "of", "in"}
)
_INTERPOLATION_PART = re.compile(r"(?<!\\)\$\{([^{}]*)\}")


def _matching(tokens: list[str], start: int) -> int | None:
    depth = 0
    for index in range(start, len(tokens)):
        depth += (tokens[index] in {"(", "[", "{"}) - (tokens[index] in {")", "]", "}"})
        if not depth:
            return index
    return None


def _cell_bindings(tokens: list[str]) -> collections.Counter[str]:
    """セルの中で名前を束縛する位置を名前ごとに数える。

    宣言（`const`・`let`・`var`とその分割代入・複数の宣言子）、関数・メソッド・アロー関数・`catch`の引数、
    関数名とクラス名を数える。数え過ぎは解決を減らすだけで誤った除外を生まないため、境界の曖昧な位置も数える。

    pyfltr: allow-comment
    """
    bindings: collections.Counter[str] = collections.Counter()

    def bind_range(start: int, end: int) -> None:
        bindings.update(token for token in tokens[start:end] if _JS_IDENTIFIER.fullmatch(token))

    declaration_depth: int | None = None
    depth = 0
    for index, token in enumerate(tokens):
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        if token in {"const", "let", "var"}:
            declaration_depth = depth
            if following in {"{", "["} and (end := _matching(tokens, index + 1)) is not None:
                bind_range(index + 2, end)
            elif _JS_IDENTIFIER.fullmatch(following):
                bindings[following] += 1
        elif token in {"function", "class"} and _JS_IDENTIFIER.fullmatch(following):
            bindings[following] += 1
        elif token == "=>":
            previous = tokens[index - 1] if index else ""
            if previous == ")":
                start = next((i for i in range(index - 1, -1, -1) if _matching(tokens, i) == index - 1), None)
                if start is not None:
                    bind_range(start, index)
            elif _JS_IDENTIFIER.fullmatch(previous):
                bindings[previous] += 1
        elif token == "(" and (end := _matching(tokens, index)) is not None:
            previous = tokens[index - 1] if index else ""
            after = tokens[end + 1] if end + 1 < len(tokens) else ""
            if (
                previous in {"catch", "function"}
                or (after == "{" and _JS_IDENTIFIER.fullmatch(previous) and previous not in _JS_KEYWORDS)
                or index >= 2
                and tokens[index - 2] == "function"
            ):
                bind_range(index + 1, end)
        elif token == "," and declaration_depth == depth and _JS_IDENTIFIER.fullmatch(following):
            bindings[following] += 1
        if token in {"(", "[", "{"}:
            depth += 1
        elif token in {")", "]", "}"}:
            depth -= 1
            if declaration_depth is not None and depth < declaration_depth:
                declaration_depth = None
        elif token == ";" and declaration_depth == depth:
            declaration_depth = None
    return bindings


def _cell_operand(token: str, strings: dict[str, str]) -> str | None:
    if token.startswith("`") and "${" in token:
        parts = _INTERPOLATION_PART.split(token[1:-1])
        rendered = []
        for index, part in enumerate(parts):
            if index % 2:
                if part.strip() not in strings:
                    return None
                rendered.append(strings[part.strip()])
            elif (literal := codex_execution_inputs.javascript_string(f"`{part}`")) is not None:
                rendered.append(literal)
            else:
                return None
        return "".join(rendered)
    if token[:1] in {'"', "'", "`"}:
        return codex_execution_inputs.javascript_string(token)
    return strings.get(token)


def _cell_expression(tokens: list[str], strings: dict[str, str]) -> str | None:
    if len(tokens) % 2 == 0 or any(token != "+" for token in tokens[1::2]):
        return None
    operands = []
    for token in tokens[::2]:
        if (operand := _cell_operand(token, strings)) is None:
            return None
        operands.append(operand)
    return "".join(operands)


def _cell_constants(tokens: list[str], bindings: collections.Counter[str]) -> tuple[dict[str, str], dict[str, list[str]]]:
    """セルの最上位で1回だけ束縛された`const`のうち、同じセルの文字列だけで値が決まる文字列と配列を返す。

    pyfltr: allow-comment
    """
    strings: dict[str, str] = {}
    arrays: dict[str, list[str]] = {}
    depth = 0
    for index, token in enumerate(tokens):
        if token in {"(", "[", "{"}:
            depth += 1
        elif token in {")", "]", "}"}:
            depth -= 1
        if depth or token != "const" or tokens[index + 2 : index + 3] != ["="]:
            continue
        name = tokens[index + 1]
        if not _JS_IDENTIFIER.fullmatch(name) or bindings[name] != 1:
            continue
        start = index + 3
        if tokens[start : start + 1] == ["["]:
            end = _matching(tokens, start)
            if end is None or not _cell_statement_end(tokens, end + 1):
                continue
            items = tokens[start + 1 : end]
            if items and items[-1] == ",":
                items = items[:-1]
            elements: list[list[str]] = [[]]
            for item in items:
                if item == ",":
                    elements.append([])
                else:
                    elements[-1].append(item)
            values = [value for element in elements if (value := _cell_expression(element, strings)) is not None]
            if items and len(values) == len(elements):
                arrays[name] = values
            continue
        end = start + 1
        while end < len(tokens) and not _cell_statement_end(tokens, end):
            end += 1
        if (value := _cell_expression(tokens[start:end], strings)) is not None:
            strings[name] = value
    return strings, arrays


def _cell_statement_end(tokens: list[str], index: int) -> bool:
    if index >= len(tokens):
        return True
    token = tokens[index]
    if token in {";", "}"}:
        return True
    return (
        bool(_JS_IDENTIFIER.fullmatch(token))
        and token not in {"in", "instanceof", "of"}
        and (index == 0 or tokens[index - 1] != "+")
    )


def _cell_mapped_parameter(tokens: list[str], call: int, arrays: dict[str, list[str]]) -> tuple[str, str, int] | None:
    """`ARRAY.map(PARAM => [await] tools.exec_command(...))`の形なら、配列名、引数名、`map`の閉じ括弧の位置を返す。

    pyfltr: allow-comment
    """
    start = call - 1 if call and tokens[call - 1] == "await" else call
    if tokens[start - 1 : start] != ["=>"]:
        return None
    cursor = start - 2
    if cursor >= 2 and tokens[cursor] == ")" and tokens[cursor - 2] == "(":
        parameter, cursor = tokens[cursor - 1], cursor - 3
    else:
        parameter, cursor = tokens[cursor], cursor - 1
    if cursor >= 0 and tokens[cursor] == "async":
        cursor -= 1
    if cursor < 3 or tokens[cursor - 3 : cursor + 1] != [tokens[cursor - 3], ".", "map", "("]:
        return None
    name = tokens[cursor - 3]
    if name not in arrays or not _JS_IDENTIFIER.fullmatch(parameter) or (cursor > 3 and tokens[cursor - 4] == "."):
        return None
    close = _matching(tokens, cursor)
    return None if close is None else (name, parameter, close)


def _cell_command_values(text: str) -> list[list[tuple[int | None, str]] | None]:
    """セルの`tools.exec_command(`の呼び出しごとに、同じセルの文字列だけで確定したコマンドを返す。

    `cmd`の値（短縮記法`{cmd}`を含む）が文字列リテラル、セルの最上位で1回だけ束縛した`const`の文字列、
    それらだけのテンプレート文字列と`+`で決まる呼び出しは、そのコマンドを返す。
    文字列リテラルの配列を`map`して各要素で実行する呼び出しは、配列を`map`の外で使わない場合に限り要素ごとに返す。
    確定できない呼び出しは`None`とし、呼び出しの順は`command_input_observations`と一致させる。

    pyfltr: allow-comment
    """
    tokens = _cell_tokens(text)
    calls = [index for index in range(len(tokens) - 3) if tokens[index : index + 4] == ["tools", ".", "exec_command", "("]]
    if any(token in {"eval", "with", "Function", "globalThis", "arguments"} for token in tokens):
        return [None] * len(calls)
    bindings = _cell_bindings(tokens)
    strings, arrays = _cell_constants(tokens, bindings)
    mapped = {index: _cell_mapped_parameter(tokens, index, arrays) for index in calls}
    for name in list(arrays):
        uses = [
            index
            for index, token in enumerate(tokens)
            if token == name and (not index or tokens[index - 1] != ".") and tokens[index - 1 : index] != ["const"]
        ]
        if len(uses) != sum(1 for row in mapped.values() if row is not None and row[0] == name):
            del arrays[name]
    results: list[list[tuple[int | None, str]] | None] = []
    for index in calls:
        results.append(_cell_call_values(tokens, index, strings, arrays, mapped[index], bindings))
    return results


def _cell_call_values(
    tokens: list[str],
    index: int,
    strings: dict[str, str],
    arrays: dict[str, list[str]],
    mapped: tuple[str, str, int] | None,
    bindings: collections.Counter[str],
) -> list[tuple[int | None, str]] | None:
    opening = index + 4
    if tokens[opening : opening + 1] != ["{"]:
        return None
    end = _matching(tokens, opening)
    if end is None or tokens[end + 1 : end + 2] != [")"]:
        return None
    fields: list[list[str]] = [[]]
    depth = 0
    for token in tokens[opening + 1 : end]:
        if token == "," and not depth:
            fields.append([])
            continue
        depth += (token in {"(", "[", "{"}) - (token in {")", "]", "}"})
        fields[-1].append(token)
    expression: list[str] | None = None
    for field in fields:
        if not field:
            continue
        if field[0] in {".", "[", "get", "set", "async", "*"}:
            return None
        key = codex_execution_inputs.javascript_string(field[0]) if field[0][:1] in {'"', "'"} else field[0]
        if len(field) > 1 and field[1] != ":":
            return None
        if key != "cmd":
            continue
        if expression is not None:
            return None
        expression = field[2:] if len(field) > 1 else field
    if expression is None:
        return None
    if mapped is not None and mapped[2] == end + 2 and mapped[0] in arrays and bindings[mapped[1]] == 1:
        rows: list[tuple[int | None, str]] = []
        for element, item in enumerate(arrays[mapped[0]], 1):
            value = _cell_expression(expression, {**strings, mapped[1]: item})
            if value is None:
                return None
            rows.append((element, value))
        return rows
    value = _cell_expression(expression, strings)
    return None if value is None else [(None, value)]


_DYNAMIC_CHARS = "$`*?[]{}~" + session_evidence_execution.SUBSTITUTION_MARK
"""読取対象やコマンド名を静的に確定できない展開を示す文字。"""


_SUBAGENT_SUFFIX = ".subagent.md"

_ROLE_DOCUMENT_DIRECTORIES = ("/share", "/skills/atk-mode/roles", f"/{task_documents.ROLE_DOCUMENT_DIRECTORY}")
"""役割文書を置くディレクトリの末尾。移行前の記録は`share/`の役割文書を読むため、旧所在も含める。"""


def _may_name_definition(target: str) -> bool:
    """動的展開を含む読取対象が、`.subagent.md`で終わるパスになり得るかを返す。

    最後の動的展開より後ろの固定の末尾が`.subagent.md`で終わるか、`.subagent.md`の末尾部分（空、`.md`など）であれば
    読み得るとする。`$d/test-linux.log`のように固定の末尾から手順書になり得ない対象を未確定へ出さないためである。
    """
    if target.endswith(_SUBAGENT_SUFFIX):
        return True
    if "**" not in target:
        parts = target.split("/")
        patterned = [index for index, part in enumerate(parts) if any(char in part for char in "*?[")]
        if patterned:
            directory = parts[: patterned[-1]]
            static = "/".join(directory)
            if (
                directory
                and not any(char in static for char in _DYNAMIC_CHARS)
                and not f"/{static}".endswith(_ROLE_DOCUMENT_DIRECTORIES)
            ):
                return False
    tail_start = 0
    index = 0
    while index < len(target):
        char = target[index]
        if char == "$" and target.startswith("${", index):
            end = target.find("}", index + 2)
            index = len(target) if end < 0 else end + 1
            tail_start = index
            continue
        if char == "$":
            match = re.match(r"\$(?:[A-Za-z_]\w*|.)?", target[index:])
            assert match is not None
            index += len(match[0])
            tail_start = index
            continue
        index += 1
        if char in _DYNAMIC_CHARS:
            tail_start = index
    tail = target[tail_start:]
    return tail.endswith(_SUBAGENT_SUFFIX) or _SUBAGENT_SUFFIX.endswith(tail)


def _xargs_only_other_suffixes(value: str) -> bool:
    pipelines = shell_segments.extract_execution_pipelines(value, expand_shell=False)
    if len(pipelines) != 1 or len(pipelines[0]) != 2:
        return False
    producer, consumer = (segment.raw_tokens for segment in pipelines[0])
    if consumer not in {("xargs", "-0", "cat", "--"), ("xargs", "-0", "-r", "cat", "--")}:
        return False
    if producer[:2] != ("git", "diff") or "--" not in producer:
        return False
    end = producer.index("--")
    if set(producer[2:end]) != {"--name-only", "-z"}:
        return False
    pathspecs = producer[end + 1 :]
    return bool(pathspecs) and all(
        isinstance(item, shell_tokens.ShellWord)
        and not item.expansion
        and not item.unquoted
        and re.fullmatch(r"[*]\.[A-Za-z0-9]+", item)
        and not _may_name_definition(item)
        for item in pathspecs
    )


def _strip_env_prefix(words: list[str]) -> list[str] | None:
    index = 1
    while index < len(words):
        word = words[index]
        if word in {"-i", "-", "--ignore-environment"} or shell_segments.ENV_ASSIGN_PATTERN.match(word):
            index += 1
        elif word == "-u" and index + 1 < len(words):
            index += 2
        elif (word.startswith("-u") and len(word) > 2) or word.startswith("--unset="):
            index += 1
        elif word.startswith("-"):
            return None
        else:
            break
    return words[index:]


def _simple_command_reads(
    words: list[str], value: str, original: dict[str, Any], *, template: bool, confirmed: bool = False
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    index = 0
    while index < len(words) and shell_segments.ENV_ASSIGN_PATTERN.match(words[index]):
        index += 1
    words = words[index:]
    if not words or words[0] in {"for", "select", "[", "[["}:
        return [], []
    if words[0] == "env":
        stripped = _strip_env_prefix(words)
        if stripped is None:
            if not confirmed and not any(
                pathlib.PurePosixPath(word).name == "xargs" or _may_name_definition(word) for word in words
            ):
                return [], []
            return [], [{**original, "reason": "シェル区間の実行位置を静的に確定できない"}]
        words = stripped
        if not words:
            return [], []
    if words[0] == "command" and len(words) > 1 and words[1] in {"-v", "-V"}:
        return [], []
    segment = shell_segments.resolve_execution_segment(list(words))
    if not segment.resolved:
        if words[0] == "xargs" and _xargs_only_other_suffixes(value):
            return [], []
        if not confirmed and not any(
            pathlib.PurePosixPath(word).name == "xargs" or _may_name_definition(word) for word in words
        ):
            return [], []
        return [], [{**original, "reason": "シェル区間の実行位置を静的に確定できない"}]
    tokens = shell_tokens.strip_redirections(segment.tokens)
    if not tokens:
        return [], []
    executable = pathlib.PurePosixPath(tokens[0]).name.casefold()
    args = tokens[1:]
    if any(char in tokens[0] for char in _DYNAMIC_CHARS):
        return [], [{**original, "reason": "実行するコマンドに動的展開がある"}]
    unresolved: list[dict[str, Any]] = []
    if shell_tokens.is_atk_command(tokens):
        if args[:1] != ("read-file",):
            if confirmed and not _confirmed_non_reading("atk", args, segment.tokens):
                return [], [{**original, "reason": _CONFIRMED_UNKNOWN_READ}]
            return [], []
        args = args[1:]
        targets = list(args[args.index("--") + 1 :]) if "--" in args else []
        if not targets:
            unresolved.append({**original, "reason": "read-fileの対象境界を静的に確定できない"})
    elif executable in {"cat", "head", "tail", "more", "less", "sed", "awk", "gawk", "grep", "rg"}:
        if not session_evidence_execution.prints_file_body(executable, args):
            return [], []
        targets = session_evidence_execution.command_file_inputs(executable, args)
        recursive_search = executable == "rg" or (
            executable == "grep"
            and any(arg in {"--recursive", "--dereference-recursive"} or re.match(r"^-[^-]*[rR]", arg) for arg in args)
        )
        known_skill_files = targets and all(
            re.fullmatch(r"(?:.*/)?skills/[\w-]+/SKILL\.md", target) and not any(char in target for char in _DYNAMIC_CHARS)
            for target in targets
        )
        if confirmed and recursive_search and not known_skill_files:
            unresolved.append({**original, "reason": "検索がたどるディレクトリ内の対象を静的に確定できない"})
        for position, token in enumerate(segment.tokens):
            if token == "<" and position + 1 < len(segment.tokens):
                targets.append(segment.tokens[position + 1])
            elif token.startswith("<") and not token.startswith("<<"):
                targets.append(token[1:])
    elif executable == "get-content":
        targets, reason = session_evidence_execution.get_content_targets(args)
        if reason is not None:
            return [], [{**original, "reason": reason}]
    else:
        rendered = " ".join(tokens)
        if template and codex_execution_inputs.DYNAMIC_COMMAND_FRAGMENT in rendered:
            unresolved.append({**original, "reason": "補間されたコマンドの読取を静的に確定できない"})
        elif _SUBAGENT_SUFFIX in rendered and re.search(r"read_text|readFile|open\s*\(|\.read\s*\(", rendered):
            unresolved.append({**original, "reason": "コード内の読取と対象の対応は静的抽出の対象外"})
        elif confirmed and not _confirmed_non_reading(executable, args, segment.tokens):
            unresolved.append({**original, "reason": _CONFIRMED_UNKNOWN_READ})
        return [], unresolved
    static = []
    for target in targets:
        if any(char in target for char in _DYNAMIC_CHARS):
            if _may_name_definition(target):
                unresolved.append({**original, "target_input": target, "reason": "読取対象に動的展開がある"})
        elif target.endswith(_SUBAGENT_SUFFIX):
            static.append(target)
    return ([{**original, "targets": static}] if static else []), unresolved


_START_TOOLS = frozenset({"start", "start_submit"})
"""`agents_server`の起動。Codexは`start_submit`で非同期に起動し、引数は`arguments`の中に`start`と同じ形で持つ。

pyfltr: allow-comment
"""

_CELL_TOKEN = re.compile(
    r'//[^\n]*|/\*[\s\S]*?(?:\*/|$)|"(?:\\[\s\S]|[^"\\])*"|'
    r"'(?:\\[\s\S]|[^'\\])*'|`(?:\\[\s\S]|[^`\\])*`|&&|\|\||\?\?|=>|[$\w]+|[^\s]"
)
_CELL_LAUNCH = frozenset({"mcp__agents_server__start", "mcp__agents_server__start_submit", "spawn_agent"})


_CELL_REGEXP = re.compile(r"/(?:\\[^\n]|\[(?:\\[^\n]|[^\]\n\\])*\]|[^/\[\n\\])+/[a-zA-Z]*")
_REGEXP_CONTEXT = frozenset({"=", "(", ":", "{", ",", "[", "!", "?", ";", "return", "=>", ">", "&&", "||", "??"})


def _cell_tokens(source: str) -> list[str]:
    tokens: list[str] = []
    offset = 0
    while match := _CELL_TOKEN.search(source, offset):
        token = match[0]
        offset = match.end()
        if token.startswith(("//", "/*")):
            continue
        if (
            token == "/"
            and (not tokens or tokens[-1] in _REGEXP_CONTEXT)
            and (literal := _CELL_REGEXP.match(source, match.start()))
        ):
            token, offset = literal[0], literal.end()
        tokens.append(token)
    return tokens


def _cell_object_fields(tokens: list[str]) -> tuple[dict[str, list[str]], bool]:
    if not tokens or tokens[0] != "{":
        return {}, True
    uncertain = False
    fields: dict[str, list[str]] = {}
    depth = 0
    start = 1
    for idx, token in enumerate(tokens[1:], 1):
        if depth == 0 and token in {",", "}"}:
            field = tokens[start:idx]
            if len(field) >= 3 and field[1] == ":":
                fields[field[0].strip("\"'")] = field[2:]
            elif field:
                uncertain = True
            if token == "}":
                return fields, uncertain or idx != len(tokens) - 1
            start = idx + 1
        depth += (token in {"{", "(", "["}) - (token in {"}", ")", "]"})
    return fields, True


class _CallOperations(NamedTuple):
    """1回の呼び出しから静的に読み取った起動と編集。

    `launch`は起動あり（`launched`）・起動なし（`not-launched`）・起動未確定（`unresolved`）の3値で、
    起動未確定は呼ぶツールを静的に決められない参照（`tools[式]`など）だけがある呼び出しを表す。
    `roles`は起動引数から確定した役割、`unresolved_roles`は役割を確定できなかった起動のツール名で、
    空なら起動した役割はすべて確定している。未特定を全役割の集合で代用しない。

    pyfltr: allow-comment
    """

    launch: Literal["launched", "not-launched", "unresolved"]
    roles: frozenset[str] = frozenset()
    unresolved_roles: frozenset[str] = frozenset()
    edit: bool = False


_COMPUTED_TOOL_CONTEXT = frozenset({"[", "?", ")", ";", ",", "}", "]", "&&", "||", "??"})


def _cell_string(values: list[str]) -> str | None:
    if len(values) == 1 and values[0].startswith(('"', "'", "`")) and "${" not in values[0]:
        return values[0][1:-1]
    return None


def _cell_role_path(values: list[str]) -> str | None:
    """起動引数の手順書パスのうち、ファイル名が静的に決まる値を返す。

    `dir + "/x.subagent.md"`やテンプレート文字列の`${dir}/x.subagent.md`は、
    最後の`/`以降が固定ならファイル名から役割を確定できる。

    pyfltr: allow-comment
    """
    if (literal := _cell_string(values)) is not None:
        return literal
    last = values[-1] if values and values[-1][:1] in {'"', "'", "`"} else None
    if last is None or (len(values) > 1 and values[-2] != "+"):
        return None
    tail = last[1:-1].rsplit("}", 1)[-1]
    return tail if "/" in tail else None


def _cell_operations(source: str, definitions: set[str]) -> _CallOperations:
    tokens = _cell_tokens(source)
    roles: set[str] = set()
    unresolved_roles: set[str] = set()
    launched = computed = edit = False
    for idx, token in enumerate(tokens):
        if token != "tools":
            continue
        member = tokens[idx + 1 : idx + 4]
        if member[:1] == ["."] and len(member) >= 2:
            name, call_at = member[1], idx + 3
        elif len(member) == 3 and member[0] == "[" and member[1][:1] in {'"', "'"} and member[2] == "]":
            name, call_at = member[1][1:-1], idx + 4
        else:
            computed |= member[:1] == [] or member[0] in _COMPUTED_TOOL_CONTEXT
            continue
        if name == "apply_patch":
            edit |= tokens[call_at : call_at + 1] == ["("]
        if name not in _CELL_LAUNCH:
            continue
        if tokens[call_at : call_at + 1] != ["("]:
            computed = True
            continue
        launched = True
        depth = 1
        for end in range(call_at + 1, len(tokens)):
            depth += (tokens[end] == "(") - (tokens[end] == ")")
            if not depth:
                break
        else:
            unresolved_roles.add(name)
            continue
        fields, dynamic = _cell_object_fields(tokens[call_at + 1 : end])
        if name == "spawn_agent":
            texts = [_cell_string(fields[field]) for field in ("message", "prompt", "items") if field in fields]
            literals = [value for value in texts if value is not None]
            role_field = _cell_string(fields["agent_type"]) if "agent_type" in fields else None
            static = not dynamic and len(literals) == len(texts) and ("agent_type" not in fields or role_field is not None)
            text = " ".join(literals) if static else None
            found, unresolved = _builtin_launch_roles(role_field, text, definitions)
        else:
            if name.endswith("_submit"):
                fields, dynamic = _cell_object_fields(fields.get("arguments", []))
            role = _cell_role_path(fields.get("subagent_md_path", []))
            found, unresolved = ({_role_name(role)}, False) if role is not None else (set(), True)
        roles |= found
        if unresolved:
            unresolved_roles.add(name)
    launch = "launched" if launched else "unresolved" if computed else "not-launched"
    return _CallOperations(launch, frozenset(roles), frozenset(unresolved_roles), edit)


def _builtin_launch_roles(role: str | None, text: str | None, definitions: set[str]) -> tuple[set[str], bool]:
    """ホスト組み込みの起動の役割と、役割を確定できないかを返す。

    役割欄（`subagent_type`・`agent_type`）が記録中で読んだ手順書の役割を指せばその役割とする。
    依頼本文に手順書名があるだけでは、起動した役割の指定か参考資料かを区別できないため役割未特定とする。
    手順書名のない依頼は役割欄の値を役割とし、役割欄もなければ役割未特定とする。

    pyfltr: allow-comment
    """
    if role is not None and _role_name(role) in {_role_name(definition) for definition in definitions}:
        return {_role_name(role)}, False
    if text is None or role is None or any(definition in text for definition in definitions):
        return set(), True
    return {_role_name(role)}, False


def _role_name(value: str) -> str:
    """役割名、`<役割名>.subagent.md`のファイル名、そのパスのいずれからも役割名を返す。"""
    return pathlib.PurePath(value).name.removesuffix(".md").removesuffix(".subagent")


def _call_operations(call: _ToolCall, inputs: dict[str, Any], definitions: set[str]) -> _CallOperations:
    name = call.tool.rsplit("__", 1)[-1].rsplit(".", 1)[-1]
    if name.casefold() == "exec":
        return _cell_operations(call.text, definitions)
    if name in _START_TOOLS:
        arguments = inputs.get("arguments") if name == "start_submit" else inputs
        role = arguments.get("subagent_md_path") if isinstance(arguments, dict) else None
        if isinstance(role, str):
            return _CallOperations("launched", frozenset({_role_name(role)}))
        return _CallOperations("launched", unresolved_roles=frozenset({name}))
    if name in {"Agent", "Task", "spawn_agent"}:
        role = inputs.get("subagent_type", inputs.get("agent_type"))
        text = json.dumps(inputs, ensure_ascii=False) if inputs else call.text
        roles, unresolved = _builtin_launch_roles(role if isinstance(role, str) else None, text, definitions)
        return _CallOperations("launched", frozenset(roles), frozenset({name}) if unresolved else frozenset())
    return _CallOperations("not-launched", edit=name in {"Edit", "Write", "apply_patch"})


def _submitted_roles(calls: list[_ToolCall], entries: dict[int, dict[str, Any]]) -> dict[str, str]:
    submitted: dict[str, str] = {}
    for call in calls:
        if call.tool.rsplit("__", 1)[-1] != "start_submit":
            continue
        inputs = _recorded_input(entries[call.line], call.call_id)
        arguments = inputs.get("arguments")
        role = arguments.get("subagent_md_path") if isinstance(arguments, dict) else None
        if isinstance(inputs.get("request_id"), str) and isinstance(role, str):
            submitted[inputs["request_id"]] = _role_name(role)
    return submitted


def _attributed_cell(
    call: _ToolCall, operations: _CallOperations, entries: dict[int, dict[str, Any]], submitted: dict[str, str]
) -> _CallOperations:
    """役割を確定できない`start_submit`を含むセルの役割を、セルの結果に現れる受付の識別子から確定する。

    記録の行順ではなく、外側セルと同じ`call_id`の結果が個別の受付と同じ識別子を返した場合だけ帰属させる。

    pyfltr: allow-comment
    """
    if operations.unresolved_roles != {"mcp__agents_server__start_submit"} or call.result_line is None:
        return operations
    result = json.dumps(entries[call.result_line], ensure_ascii=False)
    matched = {
        role for request_id, role in submitted.items() if re.search(rf"(?<![\w-]){re.escape(request_id)}(?![\w-])", result)
    }
    if not matched:
        return operations
    return operations._replace(roles=operations.roles | matched, unresolved_roles=frozenset())


_Observed = list[tuple[_ToolCall, _CallOperations]]


def _launch_check(call: _ToolCall, targets: list[str], role_document: str | None, observed: _Observed) -> dict[str, Any]:
    roles = {_role_name(target) for target in targets}
    if role_document is not None and roles <= {role_document}:
        return {
            "status": "cleared",
            "reason": "読む主体の役割文書と同じ手順書（自身が受領した定義）",
            "launch_lines": [],
            "role_unresolved_launch_lines": [],
        }
    wanted = roles - {role_document}
    after = [
        (other, operations)
        for other, operations in observed
        if operations.launch == "launched" and (other.line > call.line or other is call)
    ]
    same = [other.line for other, operations in after if operations.roles & wanted]
    unknown = [other.line for other, operations in after if operations.unresolved_roles and not operations.roles & wanted]
    lines = {"launch_lines": same, "role_unresolved_launch_lines": unknown}
    if same:
        return {"status": "suspected", "reason": "読取の後に同じ役割を起動した", **lines}
    if unknown:
        return {"status": "suspected", "reason": "読取の後に役割を特定できない起動がある（同じ役割かは未確定）", **lines}
    return {"status": "cleared", "reason": "読取の後に同じ役割の起動も役割を特定できない起動も無い", **lines}


def _unresolved_launch_check(call: _ToolCall, observed: _Observed) -> dict[str, Any]:
    after = [(other, operations) for other, operations in observed if other.line > call.line or other is call]
    lines = {
        "launch_lines": [other.line for other, operations in after if operations.launch == "launched"],
        "unresolved_launch_lines": [other.line for other, operations in after if operations.launch == "unresolved"],
    }
    if lines["launch_lines"]:
        return {"status": "suspected", "reason": "取得を確定できない読取の後に担当を起動した", **lines}
    if lines["unresolved_launch_lines"]:
        return {
            "status": "suspected",
            "reason": "取得を確定できない読取の後に起動を否定できない呼び出しがある（起動は未確定）",
            **lines,
        }
    return {"status": "cleared", "reason": "取得を確定できない読取の後に担当の起動も起動を否定できない呼び出しも無い", **lines}


def definition_body_read_events(collected: list[_CollectedRecord]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for item in collected:
        entries = {record.line: record.entry for record in item.records}
        calls = _record_tool_calls(item.records)
        role_document = _role_document(item)
        definitions = {
            pathlib.PurePath(target).name
            for call in calls
            for target in _definition_read_targets(call.tool, _recorded_input(entries[call.line], call.call_id), call.text)
        }
        submitted = _submitted_roles(calls, entries)
        observed: _Observed = []
        related = []
        for call in calls:
            operations = _attributed_cell(
                call, _call_operations(call, _recorded_input(entries[call.line], call.call_id), definitions), entries, submitted
            )
            if operations.launch != "not-launched" or operations.edit:
                related.append(call)
            if operations.launch != "not-launched":
                observed.append((call, operations))
        for call in calls:
            inputs = _recorded_input(entries[call.line], call.call_id)

            reads, unresolved = _definition_read_operations(call.tool, inputs, call.text)
            if not reads and not unresolved:
                continue
            before = [other for other in related if other.line < call.line]
            after = [other for other in related if other.line > call.line]
            neighbors = [*(before[-1:]), *(after[:1])]
            targets = list(dict.fromkeys(target for row in reads for target in row["targets"]))
            for kind, operations in (("definition-body-read", reads), ("definition-read-unresolved", unresolved)):
                if not operations:
                    continue
                events.append(
                    {
                        "kind": kind,
                        "record": item.record_id,
                        "role": item.role,
                        "role_document": role_document,
                        "line": call.line,
                        "timestamp": call.timestamp,
                        "tool": call.tool,
                        "targets": targets if kind == "definition-body-read" else [],
                        "acquisition": "読取操作と対象を静的に対応付けた"
                        if kind == "definition-body-read"
                        else "取得の有無は未確定",
                        "operations": operations,
                        "recorded_input": inputs or call.text,
                        "read_range": {key: inputs[key] for key in ("offset", "limit", "start", "max_bytes") if key in inputs},
                        "text": call.text,
                        "result_line": call.result_line,
                        "result_observation": "記録あり・成否は原記録で判定"
                        if call.result_line is not None
                        else "結果記録なし",
                        "purpose": "未判定",
                        "launch_check": _launch_check(call, targets, role_document, observed)
                        if kind == "definition-body-read"
                        else _unresolved_launch_check(call, observed),
                        "related_operations": [
                            {"line": other.line, "tool": other.tool, "result_line": other.result_line} for other in neighbors
                        ],
                    }
                )
    return events


def _expected_body_read(tool: str, inputs: dict[str, Any]) -> bool:
    name = tool.rsplit("__", 1)[-1].rsplit(".", 1)[-1]
    if name in {"Read", "read_file", "Skill", "read", "skill"}:
        return True
    if name not in {"Bash", "bash", "shell", "exec_command", "CommandExecution"}:
        return False
    command = inputs.get("command", inputs.get("cmd"))
    if not isinstance(command, str):
        return False
    commands = shell_segments.split_bash_commands(command)
    if len(commands) != 1:
        return False
    try:
        words = shell_tokens.split_words(commands[0][1])
    except ValueError:
        return False

    if any(word.redirection or set("()<>") & set(word.unquoted) for word in words):
        return False
    argv = list(words)
    if not argv:
        return False
    executable = pathlib.PurePosixPath(argv[0]).name
    return executable == "cat" or shell_tokens.is_atk_command(argv) and argv[1:2] == ["read-file"]
