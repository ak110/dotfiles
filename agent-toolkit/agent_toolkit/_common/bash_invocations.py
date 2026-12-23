from __future__ import annotations

import contextvars
import dataclasses
import enum
import functools
import pathlib
import re
import shlex
from collections.abc import Iterator, Sequence

from agent_toolkit._common.bash_tokens import (
    BASH_REDIRECTION,
    STATIC_UNKNOWN,
    UNKNOWN_BASH_WORD,
    BashToken,
    active_substitutions,
    bash_tokens,
)
from agent_toolkit._common.heredocs import heredoc_bodies
from agent_toolkit._common.shell_segments import (
    ENV_ASSIGN_PATTERN,
    PIPE_SEPARATORS,
    ExecutionSegment,
    resolve_execution_segment,
    shell_c_argument,
    shell_execution_target,
)
from agent_toolkit._common.shell_tokens import ShellWord, is_atk_command


class _BashOutput(enum.Enum):
    PIPE = "pipe"
    UNKNOWN = "unknown"


type _OutputTarget = str | int | _BashOutput
type _Conditions = frozenset[object]


@dataclasses.dataclass(frozen=True, eq=False)
class SubstitutionScope:
    """1つのコマンド置換。出力を引数や標準入力へ渡す先と対応付ける。  pyfltr: allow-comment"""

    process: bool = False
    """`<(…)`のように、出力ではなく出力を読むパスへ展開されるか。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True, eq=False)
class StdoutConnection:
    """リダイレクトかパイプ1つ。同じ実体を持つ呼び出しは、出力を順に同じ先へ書く。  pyfltr: allow-comment"""

    append: bool


@dataclasses.dataclass(frozen=True)
class _StdinText:
    text: str
    expands: bool = False
    substitutions: tuple[tuple[str, SubstitutionScope], ...] = ()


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

    stdin_substitutions: tuple[tuple[str, SubstitutionScope], ...] = ()
    """`stdin_text`の中のコマンド置換の表記と、その実行の範囲。  pyfltr: allow-comment"""

    token_substitutions: tuple[tuple[SubstitutionScope, ...], ...] = ()
    """`variable_tokens`の各語に含まれるコマンド置換。  pyfltr: allow-comment"""

    stdout_connection: StdoutConnection | None = None
    """標準出力のリダイレクトかパイプ。囲むシェルの標準出力を継承するなら`None`。  pyfltr: allow-comment"""

    conditions: _Conditions = frozenset()
    """実行に要る条件。前の呼び出しの条件が後の呼び出しの条件に全部含まれる時だけ、後の実行時に前も実行済みである。

    条件は、`&&`・`||`の後ろ、分岐・繰り返しの本体、途中で終わりうる子シェルと関数、背景実行で加わる。  pyfltr: allow-comment
    """

    stdout_conditions: _Conditions = frozenset()
    """`stdout_connection`を開くのに要る条件。  pyfltr: allow-comment"""

    function_call: bool = False
    """関数の呼び出しの語。本体の実行も続けて返すため、出力と書き込みは本体の側だけが持つ。  pyfltr: allow-comment"""

    @property
    def output_pipe(self) -> bool:
        return _BashOutput.PIPE in self.outputs

    @property
    def output_redirected(self) -> bool:
        return self.outputs != (1, 2)


def is_unknown_word(token: str) -> bool:
    return UNKNOWN_BASH_WORD in token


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


# 呼び出しの位置で読む、関数の全ての定義（本体の始まる語の並びと位置）。Noneなら本体を読まない。  pyfltr: allow-comment
_FUNCTIONS: contextvars.ContextVar[dict[str, tuple[tuple[Sequence[BashToken], int], ...]] | None] = contextvars.ContextVar(
    "functions", default=None
)


def extract_bash_effects(command: str, *, script_bodies: bool = False) -> list[BashInvocation]:
    """`script_bodies`が真なら、呼び出した関数の本体と、シェルが標準入力から読む本文の中の実行も返す。  pyfltr: allow-comment"""
    return list(_cached_bash_invocations(command, True, resolve_variables=True, script_bodies=script_bodies))


def atk_advisory_tokens(invocation: BashInvocation) -> tuple[str, ...]:
    if invocation.segment.resolved:
        tokens = invocation.segment.tokens
    elif invocation.segment.tokens[:1] == (UNKNOWN_BASH_WORD,):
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
    command: str, include_unknown: bool, *, resolve_variables: bool = False, script_bodies: bool = False
) -> tuple[BashInvocation, ...]:
    functions = _FUNCTIONS.set({} if script_bodies else None)
    token = _INCLUDE_UNKNOWN_EXECUTIONS.set(include_unknown)
    try:
        tokens = bash_tokens(command)
        invocations, end = _bash_command_list(tokens, 0)
    except ValueError:
        return ()
    finally:
        _INCLUDE_UNKNOWN_EXECUTIONS.reset(token)
        _FUNCTIONS.reset(functions)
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
        tokens = bash_tokens(pending.pop())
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


def _bash_command_list(
    tokens: Sequence[BashToken], start: int, closing: str | frozenset[str] | None = None
) -> tuple[list[BashInvocation], int]:
    result: list[BashInvocation] = []
    pipeline_start = 0
    list_start = 0
    conditional = ""
    succeeded: _Conditions = frozenset()
    failed: _Conditions = frozenset()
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
            words: list[BashToken] = []
        elif function:
            assert function_body is not None
            index = _define_function(tokens, index, function_body)
            current, words = [], []
        elif grouped:
            subshell = tokens[index].value == "("
            inner_closing = ")" if tokens[index].value == "(" else "}"
            current, index = _bash_command_list(tokens, index + 1, inner_closing)
            if subshell:
                current = _subshell(current)
            words = []
        else:
            current = []
            words = []
        redirects: list[tuple[str, BashToken]] = []
        stdin: _StdinText | None = None
        heredoc_commands: list[BashInvocation] = []
        while index < len(tokens):
            token = tokens[index]
            if token.operator:
                if BASH_REDIRECTION.fullmatch(token.value):
                    if index + 1 >= len(tokens) or tokens[index + 1].operator:
                        raise ValueError("リダイレクト先がない")
                    redirects.append((token.value, tokens[index + 1]))
                    scopes = [SubstitutionScope() for _ in token.nested]
                    if token.value.lstrip("0").startswith("<"):
                        stdin = None
                        if token.heredoc is not None:
                            text, expands, displays = token.heredoc
                            stdin = _StdinText(text, expands, tuple(zip(displays, scopes, strict=True)))
                        elif token.value.lstrip("0") == "<<<" and tokens[index + 1].known:
                            stdin = _StdinText(tokens[index + 1].value)
                    heredoc_commands.extend(_captured_invocations(token.nested, scopes))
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
        operators = [raw.lstrip("0123456789") for raw, _ in redirects if not raw.startswith("2") and "<" not in raw]
        connection = StdoutConnection(operators[-1:] in ([">>"], ["&>>"])) if variable_outputs[0] != 1 else None
        current = [
            _inherit_bash_outputs(item, outputs, static_outputs, variable_outputs, outputs_without_pipes, connection)
            for item in current
        ]
        current = [*heredoc_commands, *current]
        # `&&`・`||`の並びが成功した時と失敗した時に、実行済みと分かる条件を求める。  # pyfltr: allow-comment
        own: _Conditions = frozenset({object()}) if conditional else frozenset()
        if conditional:
            required = succeeded if conditional == "&&" else failed
            current = _conditional([dataclasses.replace(item, assignments_definite=False) for item in current], required | own)
        succeeded, failed = (
            (succeeded & (failed | own), failed | own) if conditional == "||" else (succeeded | own, failed & (succeeded | own))
        )
        inline_input = False
        for raw, _operand in redirects:
            operator = raw.lstrip("0123456789")
            if operator.startswith("<") and raw[: len(raw) - len(operator)] in {"", "0"}:
                inline_input = operator in {"<<", "<<-", "<<<"}
        if pipeline_start < len(result):
            inline_input |= any(item.inline_input for item in result[pipeline_start:])
            upstream = result[-1]
            if not any(raw.lstrip("0").startswith("<") for raw, _ in redirects) and upstream.segment.tokens == ("cat",):
                stdin = (
                    _StdinText(upstream.stdin_text, upstream.stdin_expands, upstream.stdin_substitutions)
                    if upstream.stdin_text is not None
                    else None
                )
        if stdin is not None:
            # グループ全体の入力は、読むコマンドを確定できないため、単独のコマンドだけに持たせる。  # pyfltr: allow-comment
            current = [
                item
                if grouped or item.captured or item.stdin_text is not None
                else dataclasses.replace(
                    item, stdin_text=stdin.text, stdin_expands=stdin.expands, stdin_substitutions=stdin.substitutions
                )
                for item in current
            ]
            current = [script for item in current for script in _stdin_script_invocations(item)]
        if inline_input:
            current = [dataclasses.replace(item, inline_input=True) for item in current]
        if coprocess or separator in PIPE_SEPARATORS or pipeline_start < len(result):
            current = _subshell(current) if grouped or coprocess else _isolated_cwd_scope(current)
        if coprocess:
            current = [dataclasses.replace(item, background=True) for item in current]
        result.extend(current)
        if separator == "&":
            result[pipeline_start:] = _isolated_cwd_scope(
                [dataclasses.replace(item, background=True) for item in result[pipeline_start:]]
            )
            result[list_start:] = _conditional(result[list_start:], frozenset({object()}))
        if separator in {";", "\n", "&&", "||", "&"}:
            pipeline_start = len(result)
        if separator in {";", "\n", "&"}:
            list_start = len(result)
            conditional = ""
            succeeded = failed = frozenset()
        elif separator in {"&&", "||"}:
            conditional = separator
        if index < len(tokens) and _bash_closes(tokens[index], closing):
            return result, index + 1
        if not separator:
            break
        index += 1
    if closing is not None:
        raise ValueError("閉じないグループ")
    return result, index


def _bash_pipeline_prefixes(tokens: Sequence[BashToken], start: int) -> tuple[int, bool]:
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


def _bash_prefixed_compound(tokens: Sequence[BashToken], start: int) -> bool:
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


def _bash_closes(token: BashToken, closing: str | frozenset[str] | None) -> bool:
    values = frozenset({closing}) if isinstance(closing, str) else closing or frozenset()
    return (token.operator or token.reserved) and token.value in values


def _bash_function_body(tokens: Sequence[BashToken], start: int) -> int | None:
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


def _bash_compound(tokens: Sequence[BashToken], start: int) -> tuple[list[BashInvocation], int]:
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
            result.extend(_conditional(branch, frozenset({object()})))
            if tokens[index - 1].value == "esac":
                return result, index
        raise ValueError("閉じないcase文")
    if kind == "if":
        reached: _Conditions = frozenset()
        while True:
            condition, index = _bash_command_list(tokens, index, "then")
            result.extend(_conditional(condition, reached))
            branch, index = _bash_command_list(tokens, index, frozenset({"elif", "else", "fi"}))
            result.extend(_conditional(branch, reached | {object()}))
            reached |= {object()}
            ending = tokens[index - 1].value
            if ending == "elif":
                continue
            if ending == "else":
                branch, index = _bash_command_list(tokens, index, "fi")
                result.extend(_conditional(branch, reached))
            return result, index
    if kind in {"while", "until"}:
        condition, index = _bash_command_list(tokens, index, "do")
        result.extend(condition)
    body, index = _bash_command_list(tokens, index, "done")
    return [*result, *_conditional(body, frozenset({object()}))], index


def _bash_word_invocations(words: Sequence[BashToken]) -> list[BashInvocation]:
    result: list[BashInvocation] = []
    scopes = [tuple(SubstitutionScope(word.unknown_word_source.startswith("<(")) for _ in word.nested) for word in words]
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
    known = not any(UNKNOWN_BASH_WORD in token for token in segment.tokens)
    if segment.resolved and segment.tokens and UNKNOWN_BASH_WORD not in segment.tokens[0]:
        assignments = tuple(value for value in values[: len(values) - len(segment.tokens)] if ENV_ASSIGN_PATTERN.match(value))
        shell = shell_c_argument(segment.tokens)

        body = _function_invocations(segment.tokens[0])
        nested: list[BashInvocation] = []
        if shell is not None and UNKNOWN_BASH_WORD not in shell:
            if (references := _REFERENCE_SOURCES.get()) is not None:
                references.append(shell)
            else:
                nested = _script_invocations(shell) if _INCLUDE_UNKNOWN_EXECUTIONS.get() else extract_bash_invocations(shell)
                result.extend(
                    dataclasses.replace(item, environment_assignments=(*assignments, *item.environment_assignments))
                    for item in _subshell(nested)
                )
        # 読めた本文を実行に置き換える。関数の本体と、読めない本文は、呼び出しの語に置き換わらない。  # pyfltr: allow-comment
        if shell is None or UNKNOWN_BASH_WORD in shell or not nested and _FUNCTIONS.get() is not None:
            result.append(
                BashInvocation(
                    segment,
                    known,
                    static_tokens=tuple(word.static_value for word in words[-len(segment.tokens) :]),
                    variable_tokens=tuple(word.variable_value for word in words[-len(segment.tokens) :]),
                    token_substitutions=tuple(scopes[-len(segment.tokens) :]),
                    environment_assignments=assignments,
                    function_call=body is not None,
                )
            )
        result.extend(body or ())
    elif _INCLUDE_UNKNOWN_EXECUTIONS.get():
        result.append(
            BashInvocation(
                ExecutionSegment(tuple(values[prefix:]), False),
                False,
                static_tokens=tuple(word.static_value for word in words[prefix:]),
                variable_tokens=tuple(word.variable_value for word in words[prefix:]),
                token_substitutions=tuple(scopes[prefix:]),
                standalone_assignments=tuple(word.variable_value for word in words[:prefix]) if prefix == len(words) else (),
                execution_known=False,
                environment_assignments=tuple(values[:prefix]),
            )
        )
    sources = [body for word in words for body in word.nested]
    return [*_captured_invocations(sources, [scope for found in scopes for scope in found]), *result]


def _define_function(tokens: Sequence[BashToken], start: int, body: int) -> int:
    """関数の定義を読み飛ばして次の位置を返す。本体を読む時は、名前と本体を覚える。  pyfltr: allow-comment"""
    functions = _FUNCTIONS.get()
    token = _FUNCTIONS.set(None)
    try:
        _, end = _bash_command_list(tokens, body + 1, ")" if tokens[body].value == "(" else "}")
    finally:
        _FUNCTIONS.reset(token)
    if functions is not None:
        name = tokens[start + (tokens[start].value == "function")].value
        functions[name] = *functions.get(name, ()), (tokens, body)
    return end


def _function_invocations(name: str) -> list[BashInvocation] | None:
    """定義済みの関数の本体を、呼び出した位置の実行として返す。関数でなければ`None`。  pyfltr: allow-comment

    どの定義が有効かは実行しないと決まらないことがあるため、同じ名前の定義は全部読む。
    """
    functions = _FUNCTIONS.get()
    if functions is None or name not in functions:
        return None
    # 本体の中の同じ名前は読まず、自分を呼ぶ関数でも終わるようにする。  # pyfltr: allow-comment
    token = _FUNCTIONS.set({key: value for key, value in functions.items() if key != name})
    result: list[BashInvocation] = []
    try:
        for tokens, body in functions[name]:
            subshell = tokens[body].value == "("
            found, _ = _bash_command_list(tokens, body + 1, ")" if subshell else "}")
            result.extend(_subshell(found) if subshell else _conditional(found, frozenset({object()})))
    finally:
        _FUNCTIONS.reset(token)
    return result


def _script_invocations(script: str) -> list[BashInvocation]:
    return extract_bash_effects(script, script_bodies=_FUNCTIONS.get() is not None)


def _stdin_script_invocations(item: BashInvocation) -> list[BashInvocation]:
    """本体を読む時、標準入力の本文を実行するシェルを、読めた本文の中の実行へ置き換える。  pyfltr: allow-comment"""
    tokens = item.segment.tokens
    if (
        _FUNCTIONS.get() is None
        or item.stdin_text is None
        or shell_execution_target((*tokens[:1], "script")) is None
        or shell_execution_target(tokens) is not None
    ):
        return [item]
    outputs = item.outputs, item.static_outputs, item.variable_outputs, item.outputs_without_pipes, item.stdout_connection
    return [_inherit_bash_outputs(nested, *outputs) for nested in _subshell(_script_invocations(item.stdin_text))] or [item]


def _replace_reference(token: BashToken, replacement: str | None) -> None:
    """参照候補の観測中なら、語の代わりに観測する値を記録する。展開でコマンドを実行する語は対象外。  pyfltr: allow-comment"""
    if (replacements := _REFERENCE_REPLACEMENTS.get()) is not None and not token.operator and not token.nested:
        replacements[id(token)] = replacement


def _replace_self_appending_assignment(token: BashToken) -> None:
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


def _captured_invocations(
    sources: Sequence[str], scopes: Sequence[SubstitutionScope] | None = None
) -> Iterator[BashInvocation]:
    if (references := _REFERENCE_SOURCES.get()) is not None:
        references.extend(sources)
        return
    for source, scope in zip(sources, scopes or [SubstitutionScope() for _ in sources], strict=True):
        found = _substitution_invocations(source)
        yield from _subshell([dataclasses.replace(item, captured=True) for item in found], scope)


def _substitution_invocations(source: str) -> list[BashInvocation]:
    if _FUNCTIONS.get() is None:
        return extract_bash_invocations(source)
    try:
        # 置換の中では、外側で定義した関数も呼べる。  # pyfltr: allow-comment
        return _bash_command_list(bash_tokens(source), 0)[0]
    except ValueError:
        return []


def _isolated_cwd_scope(invocations: list[BashInvocation], scope: object | None = None) -> list[BashInvocation]:
    scope = scope or object()
    return [dataclasses.replace(item, cwd_scope=(scope, *item.cwd_scope)) for item in invocations]


def _conditional(invocations: Sequence[BashInvocation], conditions: _Conditions) -> list[BashInvocation]:
    return [
        dataclasses.replace(
            item, conditions=item.conditions | conditions, stdout_conditions=item.stdout_conditions | conditions
        )
        for item in invocations
    ]


def _subshell(invocations: list[BashInvocation], scope: object | None = None) -> list[BashInvocation]:
    """子シェルの実行として返す。中の`exit`で途中で終わっても外側は続くため、条件付きにする。  pyfltr: allow-comment"""
    return _isolated_cwd_scope(_conditional(invocations, frozenset({object()})), scope)


def _bash_output_targets(
    redirects: Sequence[tuple[str, BashToken]], separator: str, *, coprocess: bool = False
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
    connection: StdoutConnection | None,
) -> BashInvocation:
    inherits_stdout = invocation.variable_outputs[0] == 1 and not invocation.captured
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
        stdout_connection=connection if inherits_stdout else invocation.stdout_connection,
        stdout_conditions=frozenset() if inherits_stdout else invocation.stdout_conditions,
    )


def heredoc_command_substitutions(command: str) -> list[str]:
    return list(dict.fromkeys(display for display, _ in _heredoc_substitutions(command)))


def heredoc_substitution_commands(command: str) -> Iterator[str]:
    return (source for _, source in _heredoc_substitutions(command) if source)


def _heredoc_substitutions(command: str) -> Iterator[tuple[str, str]]:
    if "<<" not in command:
        return
    for body in heredoc_bodies(command):
        if body.expands:
            for display, source in active_substitutions(command[body.start : body.end]):
                yield display, source
                if source:
                    yield from _heredoc_substitutions(source)
    try:
        tokens = bash_tokens(command)
    except ValueError:
        tokens = []
    for nested in _nested_shell_texts(tokens):
        yield from _heredoc_substitutions(nested)


def _nested_shell_texts(tokens: Sequence[BashToken]) -> list[str]:
    texts: list[str] = []
    words: list[BashToken] = []
    for token in [*tokens, BashToken(";", operator=True)]:
        if not token.operator:
            words.append(token)
            texts.extend(token.nested)
            continue
        segment = resolve_execution_segment([word.value for word in words])
        words = []
        if not segment.resolved or not segment.tokens:
            continue
        shell = shell_c_argument(segment.tokens)
        if shell is not None and UNKNOWN_BASH_WORD not in shell:
            texts.append(shell)
    return texts
