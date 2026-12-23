from __future__ import annotations

import contextvars
import dataclasses
import enum
import functools
import pathlib
import re
import shlex
from collections.abc import Iterable, Iterator, Sequence

from agent_toolkit._common.heredocs import heredoc_bodies, mask_heredoc_bodies
from agent_toolkit._common.shell_segments import (
    ENV_ASSIGN_PATTERN,
    PIPE_SEPARATORS,
    ExecutionSegment,
    resolve_execution_segment,
    shell_c_argument,
)
from agent_toolkit._common.shell_tokens import ShellWord, is_atk_command


class _BashOutput(enum.Enum):
    PIPE = "pipe"
    UNKNOWN = "unknown"


type _OutputTarget = str | int | _BashOutput


@dataclasses.dataclass(frozen=True)
class BashInvocation:
    """静的に得た外側の引数と、その実行へ作用する出力接続を保持する。

    展開を含む引数は`arguments_known`を偽にし、値を実行して求めない。
    出力の整数は囲むシェルから継承するファイル記述子を表す。
    `cwd_scope`は同じ解析内の子環境を階層ごとに識別し、共通cwd解決が親からの継承と移動の局所性に使う。
    助言と実行記録が共有する`ExecutionSegment`の既存解析は変更しない。
    """

    segment: ExecutionSegment
    arguments_known: bool
    outputs: tuple[_OutputTarget, _OutputTarget] = (1, 2)
    background: bool = False
    captured: bool = False
    static_tokens: tuple[str, ...] = ()
    static_outputs: tuple[_OutputTarget, _OutputTarget] = (1, 2)
    cwd_scope: tuple[object, ...] = ()
    inline_input: bool = False
    """同じコマンドか上流パイプが、heredoc・here-stringを標準入力として持つ。"""
    execution_known: bool = True
    """実行するコマンドを静的に確定できたかを表す。

    `extract_bash_invocations`は確定した呼出しだけを返すため常に真である。
    `extract_bash_effects`は、実行するコマンドが未知の文（`$COMMAND > out`、リダイレクトだけの文、前置代入だけの文）も
    偽として返す。出力接続はコマンドの確定と独立して構文から決まるため、書込先を求める消費側はこの値によらず
    `static_outputs`を使える。コマンド種別や本文の取得を確定する用途は、この値が真の呼出しだけを使う。
    """

    environment_assignments: tuple[str, ...] = ()
    """実行前置語または単独の代入。前置代入は子シェルの呼び出しにも継承する。"""

    variable_tokens: tuple[str, ...] = ()
    variable_outputs: tuple[_OutputTarget, _OutputTarget] = (1, 2)
    standalone_assignments: tuple[str, ...] = ()
    assignments_definite: bool = True
    outputs_without_pipes: tuple[_OutputTarget, _OutputTarget] = (1, 2)
    stdin_text: str | None = None
    """標準入力になるheredoc・here-stringの本文。`cat <<E |`で渡るものを含む。なければ`None`。  pyfltr: allow-comment"""

    stdin_expands: bool = False
    """`stdin_text`が展開を含みうり、実行時の値と一致すると確定できないか。  pyfltr: allow-comment"""

    @property
    def output_pipe(self) -> bool:
        return _BashOutput.PIPE in self.outputs

    @property
    def output_redirected(self) -> bool:
        return self.outputs != (1, 2)


@dataclasses.dataclass(frozen=True)
class _BashToken:
    value: str
    operator: bool = False
    known: bool = True
    nested: tuple[str, ...] = ()
    assignment: bool = False
    static_value: str = ""
    reserved: bool = False
    unquoted: str = ""
    variable_value: str = ""
    unknown_word_source: str = ""
    heredoc: tuple[str, bool] | None = None


_BASH_REDIRECTION = re.compile(r"[0-9]*(?:&>>|&>|<<-|<<<|>>|<<|<>|<&|>&|>\||>|<)")


_BASH_OPERATORS = ("&&", "||", "|&", ";;&", ";;", ";&", ";", "&", "|", "(", ")", "{", "}", "\n")


_ARRAY_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=")


_UNKNOWN_BASH_WORD = "\x00"
STATIC_UNKNOWN = "\ue000"


def is_unknown_word(token: str) -> bool:
    return _UNKNOWN_BASH_WORD in token


def is_unknown_output(target: object) -> bool:
    """出力接続の先を静的に決められない（展開を含むリダイレクト先など）かを返す。  pyfltr: allow-comment"""
    return target is _BashOutput.UNKNOWN


def is_read_predicate(args: Sequence[str]) -> bool:
    if not args:
        return False
    executable = pathlib.Path(args[0]).name
    if executable in {"rg", "grep", "git-grep"}:
        return True
    if executable in {"test", "["}:
        return any(flag in args for flag in ("-e", "-f", "-d", "-L"))
    if executable == "command":
        return len(args) >= 3 and args[1] == "-v"
    if executable == "cmp":
        return "-s" in args or "--silent" in args
    if executable != "git":
        return False
    git_args = args[1:]
    while git_args:
        if git_args[0] in {"-C", "-c", "--git-dir", "--work-tree"} and len(git_args) >= 2:
            git_args = git_args[2:]
        elif git_args[0] == "--no-pager":
            git_args = git_args[1:]
        else:
            break
    if not git_args:
        return False
    if git_args[0] == "grep":
        return True
    if git_args[0] == "config":
        return any(option in git_args[1:] for option in ("--get", "--get-all", "--get-regexp"))
    return git_args[0] == "merge-base" and "--is-ancestor" in git_args[1:]


_INCLUDE_UNKNOWN_EXECUTIONS: contextvars.ContextVar[bool] = contextvars.ContextVar("include_unknown_executions", default=False)
_REFERENCE_SOURCES: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("reference_sources", default=None)
# 参照候補の観測で、構文から参照の候補を確定できる語のidと、代わりに観測する値（Noneは参照しない語）。  pyfltr: allow-comment
_REFERENCE_REPLACEMENTS: contextvars.ContextVar[dict[int, str | None] | None] = contextvars.ContextVar(
    "reference_replacements", default=None
)
_DECLARATION_COMMANDS = frozenset({"export", "declare", "local", "typeset", "readonly"})
# 自己追記として確定する展開の形。名前だけの展開と、代替値が空白と同じ名前の展開だけの`${X:+$X }`に限る。  pyfltr: allow-comment
_SELF_EXPANSION = r"\$(?:{name}\b|\{{{name}\}})"


def extract_bash_effects(command: str) -> list[BashInvocation]:
    return list(_cached_bash_invocations(command, True, resolve_variables=True))


def atk_advisory_tokens(invocation: BashInvocation) -> tuple[str, ...]:
    if invocation.segment.resolved:
        tokens = invocation.segment.tokens
    elif invocation.segment.tokens[:1] == (_UNKNOWN_BASH_WORD,):
        tokens = invocation.variable_tokens
        if not tokens or STATIC_UNKNOWN in tokens[0]:
            return ()
    else:
        return ()
    return tokens if is_atk_command(tokens) else ()


def extract_bash_invocations(command: str) -> list[BashInvocation]:
    return list(_cached_bash_invocations(command, _INCLUDE_UNKNOWN_EXECUTIONS.get()))


@functools.lru_cache(maxsize=256)
def _cached_bash_invocations(
    command: str, include_unknown: bool, *, resolve_variables: bool = False
) -> tuple[BashInvocation, ...]:
    token = _INCLUDE_UNKNOWN_EXECUTIONS.set(include_unknown)
    try:
        tokens = _bash_tokens(command)
        invocations, end = _bash_command_list(tokens, 0)
    except ValueError:
        return ()
    finally:
        _INCLUDE_UNKNOWN_EXECUTIONS.reset(token)
    if end != len(tokens):
        return ()
    if resolve_variables and "$" in command:
        return tuple(_resolve_path_variables(invocations))
    return tuple(invocations)


def _forget_modified_variables(tokens: tuple[str, ...], values: dict[str, str]) -> None:
    if not tokens or not values:
        return
    command, *args = tokens
    if command in {"source", ".", "eval", "let"}:
        values.clear()
    elif command in {"unset", "read", "export", "declare", "local", "typeset", "readonly", "readarray", "mapfile"} or (
        command == "printf" and args[:1] == ["-v"]
    ):
        if any(STATIC_UNKNOWN in arg or "[" in arg for arg in args):
            values.clear()
        else:
            for arg in args:
                name, equals, _ = arg.partition("=")
                if command != "export" or equals:
                    values.pop(name, None)


def _resolve_path_word(word: str, values: dict[str, str], *, assignment: bool = False) -> str:
    def substitute(match: re.Match[str]) -> str:
        replacement = values.get(match["name"], STATIC_UNKNOWN)
        if match["unquoted"] and not assignment and re.search(r"[\s*?\[]", replacement):
            return STATIC_UNKNOWN
        return replacement

    return re.sub(r"\x00(?P<unquoted>!?)(?P<name>[a-zA-Z_][a-zA-Z_0-9]*)\x00", substitute, word)


def _resolve_path_variables(invocations: Sequence[BashInvocation]) -> Iterator[BashInvocation]:
    assignments: dict[tuple[object, ...], dict[str, str]] = {(): {}}
    for invocation in invocations:
        scope = invocation.cwd_scope
        for length in range(1, len(scope) + 1):
            assignments.setdefault(scope[:length], assignments[scope[: length - 1]].copy())
        values = assignments[scope]

        stdout, stderr = invocation.variable_outputs
        tokens = tuple(_resolve_path_word(token, values) for token in invocation.variable_tokens)
        yield dataclasses.replace(
            invocation,
            variable_tokens=tokens,
            variable_outputs=(
                _resolve_path_word(stdout, values) if isinstance(stdout, str) else stdout,
                _resolve_path_word(stderr, values) if isinstance(stderr, str) else stderr,
            ),
        )
        _forget_modified_variables(tokens, values)
        for assignment in invocation.standalone_assignments:
            name, _, value = assignment.partition("=")
            values[name] = (
                _resolve_path_word(value, values, assignment=True) if invocation.assignments_definite else STATIC_UNKNOWN
            )


def bash_reference_words(command: str) -> tuple[str | None, ...]:
    """シェル本文と静的な子シェル本文の語を、リダイレクト合成前に観測する。  pyfltr: allow-comment"""
    words: list[str | None] = []
    pending = [command]
    seen = {command}
    while pending:
        tokens = _bash_tokens(pending.pop())
        sources: list[str] = []
        replacements: dict[int, str | None] = {}
        token = _REFERENCE_SOURCES.set(sources)
        replacing = _REFERENCE_REPLACEMENTS.set(replacements)
        try:
            _, end = _bash_command_list(tokens, 0)
        finally:
            _REFERENCE_REPLACEMENTS.reset(replacing)
            _REFERENCE_SOURCES.reset(token)
        if end != len(tokens):
            raise ValueError("本文全体の参照候補を確定できない")
        for item in tokens:
            if item.operator and not item.nested:
                continue
            if id(item) not in replacements:
                words.append(item.value if item.known and not item.nested else None)
            elif (replacement := replacements[id(item)]) is not None:
                words.append(replacement)
        for nested in sources:
            if nested not in seen:
                seen.add(nested)
                pending.append(nested)
    return tuple(words)


def _bash_tokens(command: str) -> list[_BashToken]:
    heredocs = {body.operator_start: body for body in heredoc_bodies(command)}
    heredoc_substitutions = {
        start: tuple(source for _, source in _active_substitutions(command[body.start : body.end]))
        for start, body in heredocs.items()
        if body.expands
    }
    masked = mask_heredoc_bodies(command)
    tokens: list[_BashToken] = []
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
            _, index = _bash_substitution(command, index)
            tokens.append(_BashToken(_UNKNOWN_BASH_WORD, known=False))
            continue

        redirect = None if masked[index : index + 2] in {"<(", ">("} else _BASH_REDIRECTION.match(masked, index)
        operator = next((value for value in _BASH_OPERATORS if masked.startswith(value, index)), None)
        if operator in {"{", "}"} and not _is_brace_group_boundary(masked, index, tokens):
            operator = None
        if redirect is not None or operator is not None:
            value = redirect.group() if redirect is not None else operator
            assert value is not None
            operator_start = index + len(value) - len(value.lstrip("0123456789"))
            nested = heredoc_substitutions.get(operator_start, ()) if redirect else ()
            body = heredocs.get(operator_start) if redirect else None
            heredoc = None
            if body is not None:
                text = command[body.start : body.end]
                heredoc = text, body.expands and re.search(r"[$`\\]", text) is not None
            tokens.append(_BashToken(value, operator=True, nested=nested, heredoc=heredoc))
            index += len(value)
            continue
        word_start = index
        word, index = _bash_word(command, index)
        tokens.append(word)
        if command[word_start:index] == "[[" and (len(tokens) == 1 or tokens[-2].operator or tokens[-2].reserved):
            index = _bash_conditional(command, index, tokens)
    return tokens


def _bash_conditional(command: str, start: int, tokens: list[_BashToken]) -> int:
    """`[[`から`]]`までの語を加える。中の括弧と記号は条件式の演算子であり、コマンドの区切りにしない。  pyfltr: allow-comment"""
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


def _is_brace_group_boundary(command: str, index: int, tokens: Sequence[_BashToken]) -> bool:
    """波括弧がグループの境界かを返す。`{}`や`{a,b}`のような引数の語では偽を返す。  pyfltr: allow-comment"""
    following = command[index + 1 : index + 2]
    if command[index] == "{":
        return not following or following.isspace()
    previous = tokens[-1] if tokens else None
    return (not following or following in " \t\r\n;&|()<>") and (
        previous is None or previous.operator or previous.reserved and previous.value in {"done", "fi", "esac"}
    )


def _bash_word(command: str, start: int) -> tuple[_BashToken, int]:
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
            body, index = _bash_substitution(command, index - 1)
            nested.extend(source for token in _bash_tokens(body or "") for source in token.nested)
            pieces.append(_UNKNOWN_BASH_WORD)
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
            body, index = _bash_substitution(command, index)
            if body is not None:
                nested.append(body)
            pieces.append(_UNKNOWN_BASH_WORD)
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
        value = (assignment.group() if assignment else "") + _UNKNOWN_BASH_WORD
    return _BashToken(
        value,
        known=known,
        nested=tuple(nested),
        assignment=ENV_ASSIGN_PATTERN.match("".join(pieces)) is not None,
        static_value=shlex.split("".join(static_pieces), posix=True)[0],
        reserved="".join(pieces) == value,
        unquoted="".join(unquoted),
        variable_value=shlex.split("".join(variable_pieces), posix=True)[0],
        unknown_word_source=command[start:index] if not known else "",
    ), index


def _bash_substitution(command: str, start: int) -> tuple[str | None, int]:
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
            _, cursor = _bash_substitution(command, cursor)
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


def _bash_command_list(
    tokens: Sequence[_BashToken], start: int, closing: str | frozenset[str] | None = None
) -> tuple[list[BashInvocation], int]:
    result: list[BashInvocation] = []
    pipeline_start = 0
    conditional = False
    index = start
    while index < len(tokens):
        if _bash_closes(tokens[index], closing):
            return result, index + 1
        if tokens[index].operator and tokens[index].value in {";", "\n", "&&", "||"}:
            pipeline_start = len(result)
            index += 1
            continue
        index, coprocess = _bash_pipeline_prefixes(tokens, index)
        if index >= len(tokens) or _bash_closes(tokens[index], closing):
            raise ValueError("前置の後ろにコマンドがない")
        compound = tokens[index].reserved and tokens[index].value in {"for", "select", "while", "until", "if", "case"}
        function_body = _bash_function_body(tokens, index)
        function = function_body is not None
        grouped = compound or function or tokens[index].operator and tokens[index].value in {"(", "{"}
        if compound:
            current, index = _bash_compound(tokens, index)
            current = [dataclasses.replace(item, assignments_definite=False) for item in current]
            words: list[_BashToken] = []
        elif function:
            assert function_body is not None
            _, index = _bash_command_list(tokens, function_body + 1, ")" if tokens[function_body].value == "(" else "}")
            current, words = [], []
        elif grouped:
            subshell = tokens[index].value == "("
            inner_closing = ")" if tokens[index].value == "(" else "}"
            current, index = _bash_command_list(tokens, index + 1, inner_closing)
            if subshell:
                current = _isolated_cwd_scope(current)
            words = []
        else:
            current = []
            words = []
        redirects: list[tuple[str, _BashToken]] = []
        stdin: tuple[str, bool] | None = None
        heredoc_commands: list[BashInvocation] = []
        while index < len(tokens):
            token = tokens[index]
            if token.operator:
                if _BASH_REDIRECTION.fullmatch(token.value):
                    if index + 1 >= len(tokens) or tokens[index + 1].operator:
                        raise ValueError("リダイレクト先がない")
                    redirects.append((token.value, tokens[index + 1]))
                    if token.value.lstrip("0").startswith("<"):
                        stdin = token.heredoc
                        if token.value.lstrip("0") == "<<<" and tokens[index + 1].known:
                            stdin = tokens[index + 1].value, False
                    heredoc_commands.extend(_captured_invocations(token.nested))
                    index += 2
                    continue
                break
            if grouped:
                if _bash_closes(token, closing):
                    break
                raise ValueError("グループの後ろの未対応の語")
            words.append(token)
            index += 1
        separator = tokens[index].value if index < len(tokens) else ""
        if separator in {"(", "{", ")", "}"} and (index >= len(tokens) or not _bash_closes(tokens[index], closing)):
            raise ValueError("未対応のグループ境界")
        if not grouped:
            current = _bash_word_invocations(words)
        outputs = _bash_output_targets(redirects, separator, coprocess=coprocess)
        static_outputs = _bash_output_targets(
            [(operator, dataclasses.replace(word, value=word.static_value, known=True)) for operator, word in redirects],
            separator,
            coprocess=coprocess,
        )
        variable_outputs = _bash_output_targets(
            [(operator, dataclasses.replace(word, value=word.variable_value, known=True)) for operator, word in redirects],
            separator,
            coprocess=coprocess,
        )
        outputs_without_pipes = _bash_output_targets(redirects, "") if coprocess or separator in PIPE_SEPARATORS else outputs
        current = [
            _inherit_bash_outputs(item, outputs, static_outputs, variable_outputs, outputs_without_pipes) for item in current
        ]
        current = [*heredoc_commands, *current]
        if conditional:
            current = [dataclasses.replace(item, assignments_definite=False) for item in current]
        inline_input = False
        for raw, _operand in redirects:
            operator = raw.lstrip("0123456789")
            if operator.startswith("<") and raw[: len(raw) - len(operator)] in {"", "0"}:
                inline_input = operator in {"<<", "<<-", "<<<"}
        if pipeline_start < len(result):
            inline_input |= any(item.inline_input for item in result[pipeline_start:])
            upstream = result[-1]
            if not any(raw.lstrip("0").startswith("<") for raw, _ in redirects) and upstream.segment.tokens == ("cat",):
                stdin = (upstream.stdin_text, upstream.stdin_expands) if upstream.stdin_text is not None else None
        if stdin is not None:
            # グループ全体の入力は、読むコマンドを確定できないため、単独のコマンドだけに持たせる。  # pyfltr: allow-comment
            current = [
                dataclasses.replace(item, stdin_text=stdin[0], stdin_expands=stdin[1])
                if not grouped and not item.captured
                else item
                for item in current
            ]
        if inline_input:
            current = [dataclasses.replace(item, inline_input=True) for item in current]
        if coprocess or separator in PIPE_SEPARATORS or pipeline_start < len(result):
            current = _isolated_cwd_scope(current)
        if coprocess:
            current = [dataclasses.replace(item, background=True) for item in current]
        result.extend(current)
        if separator == "&":
            result[pipeline_start:] = _isolated_cwd_scope(
                [dataclasses.replace(item, background=True) for item in result[pipeline_start:]]
            )
        if separator in {";", "\n", "&&", "||", "&"}:
            pipeline_start = len(result)
        if separator in {";", "\n", "&"}:
            conditional = False
        elif separator in {"&&", "||"}:
            conditional = True
        if index < len(tokens) and _bash_closes(tokens[index], closing):
            return result, index + 1
        if not separator:
            break
        index += 1
    if closing is not None:
        raise ValueError("閉じないグループ")
    return result, index


def _bash_pipeline_prefixes(tokens: Sequence[_BashToken], start: int) -> tuple[int, bool]:
    index = start
    coprocess = False
    while index < len(tokens) and tokens[index].reserved and tokens[index].value in {"time", "!", "coproc"}:
        kind = tokens[index].value
        index += 1
        if kind == "time" and index < len(tokens) and tokens[index].reserved and tokens[index].value == "-p":
            index += 1
        if kind == "time" and index < len(tokens) and tokens[index].reserved and tokens[index].value == "--":
            index += 1
        if kind == "coproc":
            coprocess = True

            if index + 1 < len(tokens) and not tokens[index].operator and _bash_prefixed_compound(tokens, index + 1):
                index += 1
    return index, coprocess


def _bash_prefixed_compound(tokens: Sequence[_BashToken], start: int) -> bool:
    index = start
    while index < len(tokens) and tokens[index].reserved and tokens[index].value in {"time", "!"}:
        kind = tokens[index].value
        index += 1
        if kind == "time" and index < len(tokens) and tokens[index].reserved and tokens[index].value == "-p":
            index += 1
        if kind == "time" and index < len(tokens) and tokens[index].reserved and tokens[index].value == "--":
            index += 1
    return index < len(tokens) and (
        tokens[index].operator
        and tokens[index].value in {"(", "{"}
        or tokens[index].reserved
        and tokens[index].value in {"for", "select", "while", "until", "if", "case"}
        or _bash_function_body(tokens, index) is not None
    )


def _bash_closes(token: _BashToken, closing: str | frozenset[str] | None) -> bool:
    values = frozenset({closing}) if isinstance(closing, str) else closing or frozenset()
    return (token.operator or token.reserved) and token.value in values


def _bash_function_body(tokens: Sequence[_BashToken], start: int) -> int | None:
    keyword = tokens[start].reserved and tokens[start].value == "function"
    index = start + int(keyword)
    if index >= len(tokens) or tokens[index].operator:
        return None
    index += 1
    parentheses = index + 1 < len(tokens) and [token.value for token in tokens[index : index + 2]] == ["(", ")"]
    if not keyword and not parentheses:
        return None
    if parentheses:
        index += 2
    while index < len(tokens) and tokens[index].value == "\n":
        index += 1
    return index if index < len(tokens) and tokens[index].operator and tokens[index].value in {"{", "("} else None


def _bash_compound(tokens: Sequence[_BashToken], start: int) -> tuple[list[BashInvocation], int]:
    kind = tokens[start].value
    index = start + 1
    result: list[BashInvocation] = []
    if kind in {"for", "select", "case"}:
        boundary = "in" if kind == "case" else "do"
        while index < len(tokens) and not _bash_closes(tokens[index], boundary):
            result.extend(_captured_invocations(tokens[index].nested))
            if kind == "case":
                _replace_reference(tokens[index], None)
            index += 1
        if index == len(tokens):
            raise ValueError("閉じない複合文の前置部")
        index += 1
    if kind == "case":
        while index < len(tokens):
            while index < len(tokens) and tokens[index].value in {";", "\n", ";;", ";&", ";;&"}:
                index += 1
            if index < len(tokens) and _bash_closes(tokens[index], "esac"):
                return result, index + 1
            while index < len(tokens) and not (tokens[index].operator and tokens[index].value == ")"):
                _replace_reference(tokens[index], None)
                index += 1
            if index == len(tokens):
                break
            branch, index = _bash_command_list(tokens, index + 1, frozenset({";;", ";&", ";;&", "esac"}))
            result.extend(branch)
            if tokens[index - 1].value == "esac":
                return result, index
        raise ValueError("閉じないcase文")
    if kind == "if":
        while True:
            condition, index = _bash_command_list(tokens, index, "then")
            result.extend(condition)
            branch, index = _bash_command_list(tokens, index, frozenset({"elif", "else", "fi"}))
            result.extend(branch)
            ending = tokens[index - 1].value
            if ending == "elif":
                continue
            if ending == "else":
                branch, index = _bash_command_list(tokens, index, "fi")
                result.extend(branch)
            return result, index
    if kind in {"while", "until"}:
        condition, index = _bash_command_list(tokens, index, "do")
        result.extend(condition)
    body, index = _bash_command_list(tokens, index, "done")
    return [*result, *body], index


def _bash_word_invocations(words: Sequence[_BashToken]) -> list[BashInvocation]:
    result: list[BashInvocation] = []

    values: list[str] = [
        ShellWord(word.value, expansion=not word.known, raw=shlex.quote(word.value), unquoted=word.unquoted) for word in words
    ]
    prefix = 0
    while prefix < len(words) and words[prefix].assignment:
        prefix += 1
    declared = prefix < len(words) and words[prefix].known and words[prefix].value in _DECLARATION_COMMANDS
    for position, word in enumerate(words):
        if word.assignment and not word.known and (position < prefix or declared):
            _replace_self_appending_assignment(word)

    quoted_assignment = prefix < len(words) and ENV_ASSIGN_PATTERN.match(values[prefix]) is not None
    segment = ExecutionSegment(tuple(values[prefix:]), True) if quoted_assignment else resolve_execution_segment(values)
    for position in range(prefix, len(values) - 1):
        if values[position : position + 2] == ["command", "-v"] and resolve_execution_segment(
            [*values[:position], "true"]
        ).tokens == ("true",):
            segment = ExecutionSegment(tuple(values[position:]), True)
            break
    known = not any(_UNKNOWN_BASH_WORD in token for token in segment.tokens)
    if segment.resolved and segment.tokens and _UNKNOWN_BASH_WORD not in segment.tokens[0]:
        assignments = tuple(value for value in values[: len(values) - len(segment.tokens)] if ENV_ASSIGN_PATTERN.match(value))
        shell = shell_c_argument(segment.tokens)

        if shell is not None and _UNKNOWN_BASH_WORD not in shell:
            if (references := _REFERENCE_SOURCES.get()) is not None:
                references.append(shell)
            else:
                nested = extract_bash_effects(shell) if _INCLUDE_UNKNOWN_EXECUTIONS.get() else extract_bash_invocations(shell)
                result.extend(
                    dataclasses.replace(item, environment_assignments=(*assignments, *item.environment_assignments))
                    for item in _isolated_cwd_scope(nested)
                )
        else:
            result.append(
                BashInvocation(
                    segment,
                    known,
                    static_tokens=tuple(word.static_value for word in words[-len(segment.tokens) :]),
                    variable_tokens=tuple(word.variable_value for word in words[-len(segment.tokens) :]),
                    environment_assignments=assignments,
                )
            )
    elif _INCLUDE_UNKNOWN_EXECUTIONS.get():
        result.append(
            BashInvocation(
                ExecutionSegment(tuple(values[prefix:]), False),
                False,
                static_tokens=tuple(word.static_value for word in words[prefix:]),
                variable_tokens=tuple(word.variable_value for word in words[prefix:]),
                standalone_assignments=tuple(word.variable_value for word in words[:prefix]) if prefix == len(words) else (),
                execution_known=False,
                environment_assignments=tuple(values[:prefix]),
            )
        )
    return [*_captured_invocations(body for word in words for body in word.nested), *result]


def _replace_reference(token: _BashToken, replacement: str | None) -> None:
    """参照候補の観測中なら、語の代わりに観測する値を記録する。展開でコマンドを実行する語は対象外。  pyfltr: allow-comment"""
    if (replacements := _REFERENCE_REPLACEMENTS.get()) is not None and not token.operator and not token.nested:
        replacements[id(token)] = replacement


def _replace_self_appending_assignment(token: _BashToken) -> None:
    """代入先の変数自身だけを展開する代入（`PATH=/bin:$PATH`など）は、文字どおりの部分だけを参照の候補にする。

    展開する値は代入前の同じ変数の値で、本文の前の代入として観測済みか、プロセスが受け取った環境の値である。
    他の変数・コマンドの展開を含む代入と、`${X:-/a}`・`${!X}`のように同じ名前の値以外を生みうる展開は、
    値を子へ環境として渡しうるため未確定のまま残す。
    pyfltr: allow-comment
    """
    name = token.value.partition("=")[0]
    source = token.unknown_word_source
    self_expansion = _SELF_EXPANSION.format(name=re.escape(name))
    allowed = re.compile(rf"{self_expansion}|\$\{{{re.escape(name)}:?[-+](?:\s|{self_expansion})*\}}")
    if "`" in source or "$" not in source or "$" in allowed.sub("", source):
        return
    _replace_reference(token, token.static_value.replace(STATIC_UNKNOWN, ""))


def _captured_invocations(sources: Iterable[str]) -> Iterator[BashInvocation]:
    if (references := _REFERENCE_SOURCES.get()) is not None:
        references.extend(sources)
        return
    for source in sources:
        yield from _isolated_cwd_scope([dataclasses.replace(item, captured=True) for item in extract_bash_invocations(source)])


def _isolated_cwd_scope(invocations: list[BashInvocation]) -> list[BashInvocation]:
    scope = object()
    return [dataclasses.replace(item, cwd_scope=(scope, *item.cwd_scope)) for item in invocations]


def _bash_output_targets(
    redirects: Sequence[tuple[str, _BashToken]], separator: str, *, coprocess: bool = False
) -> tuple[_OutputTarget, _OutputTarget]:
    outputs: dict[int, _OutputTarget] = {1: _BashOutput.PIPE if coprocess or separator in PIPE_SEPARATORS else 1, 2: 2}
    for raw, operand in redirects:
        operator = raw.lstrip("0123456789")
        fd = int(raw[: len(raw) - len(operator)] or ("0" if operator.startswith("<") else "1"))
        if operator.startswith("<") or fd not in {1, 2}:
            continue
        if not operand.known:
            target: _OutputTarget = _BashOutput.UNKNOWN
        elif operator == ">&":
            target = outputs.get(int(operand.value), _BashOutput.UNKNOWN) if operand.value.isdecimal() else _BashOutput.UNKNOWN
        else:
            target = operand.value
        outputs[fd] = target
        if operator.startswith("&>"):
            outputs[2] = target
    if separator == "|&":
        outputs[2] = outputs[1]
    return outputs[1], outputs[2]


def _inherit_bash_outputs(
    invocation: BashInvocation,
    outputs: tuple[_OutputTarget, _OutputTarget],
    static_outputs: tuple[_OutputTarget, _OutputTarget],
    variable_outputs: tuple[_OutputTarget, _OutputTarget],
    outputs_without_pipes: tuple[_OutputTarget, _OutputTarget],
) -> BashInvocation:
    inherited = tuple(
        outputs[value - 1] if isinstance(value, int) and not (invocation.captured and value == 1) else value
        for value in invocation.outputs
    )
    static_inherited = tuple(
        static_outputs[value - 1] if isinstance(value, int) and not (invocation.captured and value == 1) else value
        for value in invocation.static_outputs
    )
    variable_inherited = tuple(
        variable_outputs[value - 1] if isinstance(value, int) and not (invocation.captured and value == 1) else value
        for value in invocation.variable_outputs
    )
    inherited_without_pipes = tuple(
        outputs_without_pipes[value - 1] if isinstance(value, int) and not (invocation.captured and value == 1) else value
        for value in invocation.outputs_without_pipes
    )
    return dataclasses.replace(
        invocation,
        outputs=(inherited[0], inherited[1]),
        static_outputs=(static_inherited[0], static_inherited[1]),
        variable_outputs=(variable_inherited[0], variable_inherited[1]),
        outputs_without_pipes=(inherited_without_pipes[0], inherited_without_pipes[1]),
    )


def _active_substitutions(body: str) -> Iterator[tuple[str, str]]:
    body = re.sub(r"\\[^\n]|\\\n", lambda match: "" if match[0].endswith("\n") else match[0], body)
    index = 0
    while index < len(body):
        char = body[index]
        if char == "\\":
            index += 2
            continue
        if char == "`" or (body.startswith("$(", index) and not body.startswith("$((", index)):
            try:
                source, end = _bash_substitution(body, index)
            except ValueError:
                line_end = body.find("\n", index)
                end = len(body) if line_end < 0 else line_end
                source = ""
            if source is not None:
                yield body[index:end], source
            index = end
            continue
        index += 1


def heredoc_command_substitutions(command: str) -> list[str]:
    return list(dict.fromkeys(display for display, _ in _heredoc_substitutions(command)))


def heredoc_substitution_commands(command: str) -> Iterator[str]:
    return (source for _, source in _heredoc_substitutions(command) if source)


def _heredoc_substitutions(command: str) -> Iterator[tuple[str, str]]:
    if "<<" not in command:
        return
    for body in heredoc_bodies(command):
        if body.expands:
            for display, source in _active_substitutions(command[body.start : body.end]):
                yield display, source
                if source:
                    yield from _heredoc_substitutions(source)
    try:
        tokens = _bash_tokens(command)
    except ValueError:
        tokens = []
    for nested in _nested_shell_texts(tokens):
        yield from _heredoc_substitutions(nested)


def _nested_shell_texts(tokens: Sequence[_BashToken]) -> list[str]:
    texts: list[str] = []
    words: list[_BashToken] = []
    for token in [*tokens, _BashToken(";", operator=True)]:
        if not token.operator:
            words.append(token)
            texts.extend(token.nested)
            continue
        segment = resolve_execution_segment([word.value for word in words])
        words = []
        if not segment.resolved or not segment.tokens:
            continue
        shell = shell_c_argument(segment.tokens)
        if shell is not None and _UNKNOWN_BASH_WORD not in shell:
            texts.append(shell)
    return texts
