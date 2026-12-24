from __future__ import annotations

import dataclasses
import re
from collections.abc import Sequence

from agent_toolkit._common.heredocs import mask_heredoc_bodies
from agent_toolkit._common.shell_tokens import redirection_kind, split_words
from agent_toolkit._common.uv_arguments import (
    is_agent_toolkit_script_invocation,
    is_python_token,
    resolve_runtime_invocation,
    resolve_uv_execution_index,
)

ENV_ASSIGN_PATTERN = re.compile(r"^[A-Za-z_]\w*=")


# --- Bash: 実行位置のトークン列抽出（助言の判定に共通して使う関数）---

# 本ヘルパーはPreToolUseで助言するかの判定とPostToolUseの実行済みコマンド記録が共有する。
# 遮断を伴う`_check_bash_process_kill_by_pattern`は、コマンド置換・サブシェル・改行・未知の前置語を
# 保持しない本解析を使わない。入力文字列上で安全な検索リテラルと確定できる場合だけ遮断を緩める
# （解析の不足で既存の保護を外さないため）。

_EXEC_PREFIX_WITH_ENV_ASSIGNMENTS: frozenset[str] = frozenset({"sudo"})
"""続く`KEY=VALUE`形式の代入を走査対象から除く実行前置語。  pyfltr: allow-comment

`-`始まりトークンが続く場合は、引数を取るか否かがコマンドの実装やバージョンにより異なり値の境界を確定できないため、
その区間を実行位置未確定として扱う。`env`は`_skip_env_prefix`が既知のオプションだけを実行位置の走査から除く。
"""

_ENV_SHORT_FLAGS = frozenset("i0v")
_ENV_SHORT_VALUED = frozenset("u")
_ENV_LONG_FLAGS = frozenset(
    {
        "--ignore-environment",
        "--null",
        "--debug",
        "--list-signal-handling",
        "--block-signal",
        "--default-signal",
        "--ignore-signal",
    }
)
_ENV_LONG_VALUED = frozenset({"--unset"})
"""GNU coreutilsの`env`のオプションのうち、実行位置の確定で走査から除くもの。  pyfltr: allow-comment

`-S`・`--split-string`は値が実行するコマンドそのものであり、走査から除くと実行されるコマンドが実行位置から外れるため含めない。
`-C`・`--chdir`は実行するコマンドの作業ディレクトリを変え、作業ディレクトリで判定する検査が元の作業ディレクトリを前提に判定してしまうため含めない。
シグナルのオプションは値を`=`でだけ取る。
"""

_EXEC_PREFIX_WITHOUT_OPTIONS: frozenset[str] = frozenset({"command", "nohup", "uvx", "xargs"})
"""次のトークンを実行位置候補とする実行前置語。

`-`始まりトークンが続く場合は`_EXEC_PREFIX_WITH_ENV_ASSIGNMENTS`と同じ理由で実行位置未確定とする。
"""

_TIMEOUT_DURATION_RE = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")

_SHELL_TOKENS: frozenset[str] = frozenset({"sh", "bash", "dash", "zsh"})
"""`-c`の文字列を1段だけ展開するシェルの実行ファイル名。絶対パスで起動した場合も名前で判定する。"""


PIPE_SEPARATORS: frozenset[str] = frozenset({"|", "|&"})
"""前後の区間を同一パイプラインへ属させる区切り演算子。

`;`・`&&`・`||`・`&`は前段の標準出力を後段へ渡さないため、別のパイプラインの開始として扱う。
"""


@dataclasses.dataclass(frozen=True)
class ExecutionSegment:
    tokens: tuple[str, ...]
    resolved: bool
    is_agent_toolkit_script: bool = False
    raw_tokens: tuple[str, ...] = ()
    invocation_kind: str = "command"
    directories: tuple[str, ...] = ()


def split_bash_commands(command: str) -> list[tuple[str, str]]:
    commands: list[tuple[str, str]] = []
    segments = split_bash_segments(command)
    position = 0
    for index, segment in enumerate(segments):
        start = command.find(segment, position)
        separator_text = command[position:start] if start >= 0 else ""
        previous = segments[index - 1] if index > 0 else ""
        if commands and _is_redirection_continuation(previous, separator_text, segment):
            connector, text = commands[-1]
            commands[-1] = (connector, text + separator_text + segment)
        else:
            separator = separator_text.strip(" \t\r")
            commands.append((separator.strip() or ("\n" if "\n" in separator else separator), segment))
        position = (start if start >= 0 else position) + len(segment)
    return commands


def _split_bash_pipelines(command: str) -> list[list[str]]:
    pipelines: list[list[str]] = []
    previous = ""
    for index, (separator, segment) in enumerate(split_bash_commands(command)):
        if index == 0 or not _is_pipeline_continuation(previous, separator, segment):
            pipelines.append([])
        pipelines[-1].append(segment)
        previous = segment
    return pipelines


def _is_pipeline_continuation(previous: str, separator: str, following: str) -> bool:
    if separator in PIPE_SEPARATORS:
        return True

    return separator == "&" and (previous.endswith((">", "<")) or following.startswith(">"))


def _is_redirection_continuation(previous: str, separator: str, following: str) -> bool:
    if separator.strip() != "&":
        return False
    if previous.endswith((">", "<")):
        return True
    return following.startswith(">") and separator.endswith("&")


def extract_execution_pipelines(command: str, *, expand_shell: bool = True) -> list[list[ExecutionSegment]]:
    """Bashコマンドをパイプライン単位へ分割し、各パイプラインの区間列を実行順で返す。

    1つのパイプラインは`|`だけで連結された一続きの区間列であり、前段の標準出力が後段へ渡る。
    `;`・`&&`・`||`・`&`は出力を渡さないため別のパイプラインとして分ける。
    前段の出力が後段へ渡るかを判定する処理は、同じパイプライン内の前後関係だけを見ればよい。

    区間分割は`split_bash_segments`（`;`・`&&`・`||`・`|`・`&`で分割し、クォート内のメタ文字を除く）、
    トークン化は`shell_tokens.split_words`を使い、各トークンは引用とリダイレクトの構文情報を持つ`ShellWord`である。
    実行前置語（`sudo`・`env`・`uv run`など）を解決した後の実行位置が`sh -c`・`bash -c`
    （`-lc`等の結合形を含む）である場合、続く文字列引数を1段だけ同じ手順で展開する。
    2段以上の入れ子は展開せず実行位置未確定とする。
    展開結果が1つのパイプラインへ収まる場合は、上流・下流とも呼び出し元のパイプラインへ連結する。
    内側が`;`・`&&`などにより複数の文へ分かれる場合、上流と下流を非対称に扱う。

    - 下流（`sh -c '...' | 後続`）は連結する。内側の各文は同じ標準出力を継承し実行順に書き込むため、
      どの文の出力も後続へ渡る。内側の各文それぞれの末尾へ後続の区間列を複製して連結する
    - 上流（`前段 | sh -c '...'`）は連結しない。渡された標準入力をどの文が消費するかは
      実行時の消費順で決まり、静的なトークン列の解析では確定できないため、その区間を実行位置未確定とする

    本ヘルパーはコマンド置換・サブシェル・`--`によるオプション終端・前置語の値境界を解決しない。
    この解析水準で成立するのは、実行を止めない助言用の判定に限る。
    """
    pipelines: list[list[ExecutionSegment]] = []
    for raw_pipeline in _split_bash_pipelines(command):
        pipelines.extend(_resolve_pipeline(raw_pipeline, expand_shell=expand_shell))
    return [pipeline for pipeline in pipelines if pipeline]


def _resolve_pipeline(raw_segments: Sequence[str], *, expand_shell: bool) -> list[list[ExecutionSegment]]:
    current: list[ExecutionSegment] = []
    for index, raw_segment in enumerate(raw_segments):
        try:
            tokens: list[str] = list(split_words(raw_segment))
        except ValueError:
            current.append(ExecutionSegment((), False))
            continue
        segment = dataclasses.replace(resolve_execution_segment(tokens), raw_tokens=tuple(tokens))
        shell_argument = shell_c_argument(segment.tokens) if segment.resolved else None
        if shell_argument is None:
            current.append(segment)
            continue
        if not expand_shell:
            current.append(ExecutionSegment((), False))
            continue
        inner = extract_execution_pipelines(shell_argument, expand_shell=False)
        if len(inner) <= 1:
            current.extend(inner[0] if inner else ())
            continue
        # 内側が複数の文へ分かれる場合、上流は接続せずその区間を実行位置未確定とする。
        # 下流の区間列は内側の各文へ複製して連結し、それぞれを独立したパイプラインとする。
        current.append(ExecutionSegment((), False))
        rest = _resolve_pipeline(raw_segments[index + 1 :], expand_shell=expand_shell)
        downstream = rest[0] if rest else []
        return [current, *(inner_pipeline + downstream for inner_pipeline in inner), *rest[1:]]
    return [current]


def extract_execution_segments(command: str) -> list[ExecutionSegment]:
    return [segment for pipeline in extract_execution_pipelines(command) for segment in pipeline]


def shell_c_argument(tokens: Sequence[str]) -> str | None:
    target = shell_execution_target(tokens)
    return target[1] if target is not None and target[0] == "command" else None


def shell_execution_target(tokens: Sequence[str]) -> tuple[str, str] | None:
    target = shell_execution_target_index(tokens)
    return (target[0], tokens[target[1]]) if target is not None else None


def shell_execution_target_index(tokens: Sequence[str]) -> tuple[str, int] | None:
    if not tokens or (name := tokens[0].rsplit("/", 1)[-1]) not in _SHELL_TOKENS:
        return None
    command = False
    stdin = False
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            index += 1
            break
        if token == "-":
            return None
        if not token.startswith(("-", "+")):
            break
        if token.startswith("--"):
            if name != "bash":
                return None
            if token in {"--rcfile", "--init-file"}:
                if index + 1 >= len(tokens):
                    return None
                index += 2
                continue
            if token not in {"--noprofile", "--norc", "--posix", "--restricted", "--verbose", "--login", "--debugger"}:
                return None
        else:
            for option in token[1:]:
                if option == "c" and token[0] == "-":
                    command = True
                elif option == "s":
                    stdin = token[0] == "-"
                elif option in {"o", "O"}:
                    if option == "O" and name != "bash":
                        return None
                    if index + 1 >= len(tokens):
                        return None
                    index += 1
                elif option not in ("abefhkmnptuvxBCEHPTilrD" if name == "bash" else "abefhimnuvxl"):
                    return None
        index += 1
    if index >= len(tokens) or stdin and not command:
        return None
    return ("command" if command else "script", index)


def resolve_execution_segment(tokens: list[str], *, runtime_options: bool = False) -> ExecutionSegment:
    """トークン列の実行位置を求め、実行位置以降のトークン列と確定可否を返す。

    先頭の`KEY=VALUE`形式の環境変数代入の次の位置から、既知の実行前置語を順に走査対象から除く。
    除いた後の位置が存在しない場合、またはそのトークンが`-`で始まる場合は、
    前置語の引数境界を確定できていないため実行位置未確定とする。

    生のargvの起動方式を確定する消費側はruntime_optionsを指定する。省略時は助言用の
    既存の未確定扱いを保ち、指定時はuv・uvx・Pythonの解析結果とcwd変更を返す。
    その他の実行ファイルのオプションは解釈しない。
    """
    if runtime_options:
        invocation = resolve_runtime_invocation(tokens)
        return ExecutionSegment(
            invocation.tokens,
            invocation.kind != "unresolved",
            invocation_kind=invocation.kind,
            directories=invocation.directories,
        )
    index = skip_env_assignments(tokens, 0)
    is_agent_toolkit_script = False
    while index < len(tokens):
        token = tokens[index]
        if token in _EXEC_PREFIX_WITH_ENV_ASSIGNMENTS:
            index = skip_env_assignments(tokens, index + 1)
            continue
        if token == "env":
            env_index = _skip_env_prefix(tokens, index + 1)
            if env_index is None:
                return ExecutionSegment((), False)
            index = env_index
            continue
        if token == "exec":
            # コマンドのない`exec > file`は、シェル自身の出力先を変えるだけの組み込みとして残す。  # pyfltr: allow-comment
            if index + 1 == len(tokens) or tokens[index + 1].startswith("-") or redirection_kind(tokens[index + 1]):
                break
            index += 1
            continue
        if token in _EXEC_PREFIX_WITHOUT_OPTIONS:
            index += 1
            continue
        if token == "timeout":
            index += 1
            if index < len(tokens) and _TIMEOUT_DURATION_RE.match(tokens[index]):
                index += 1
            continue
        if token == "uv":
            uv_index = resolve_uv_execution_index(tokens, index)
            if uv_index is None:
                return ExecutionSegment((), False)
            if uv_index == index:
                break
            is_agent_toolkit_script = is_agent_toolkit_script_invocation(tokens, index, uv_index)
            index = uv_index
            continue
        if is_python_token(token) and index + 1 < len(tokens) and tokens[index + 1] == "-m":
            index += 2
            continue
        break
    if index >= len(tokens) or tokens[index].startswith("-"):
        return ExecutionSegment((), False)
    return ExecutionSegment(tuple(tokens[index:]), True, is_agent_toolkit_script)


def _skip_env_prefix(tokens: list[str], start: int) -> int | None:
    """`env`の後の代入と既知のオプションを走査から除き、実行位置を返す。  pyfltr: allow-comment

    未知のオプションと`-S`ではNoneを返す。
    """
    index = start
    while index < len(tokens):
        token = tokens[index]
        if ENV_ASSIGN_PATTERN.match(token) or token == "-":
            index += 1
        elif token == "--":
            return skip_env_assignments(tokens, index + 1)
        elif token.startswith("--"):
            name, has_value, _ = token.partition("=")
            if name in _ENV_LONG_FLAGS:
                index += 1
            elif name in _ENV_LONG_VALUED:
                index += 1 if has_value else 2
            else:
                return None
        elif token.startswith("-"):
            consumed = _env_short_option_width(token)
            if consumed is None:
                return None
            index += consumed
        else:
            return index
    return index


def _env_short_option_width(token: str) -> int | None:
    for position, letter in enumerate(token[1:], start=1):
        if letter in _ENV_SHORT_FLAGS:
            continue
        if letter in _ENV_SHORT_VALUED:
            return 1 if position + 1 < len(token) else 2
        return None
    return 1


def nested_shell_positions(command: str) -> frozenset[int]:
    masked = mask_heredoc_bodies(command)
    protected: set[int] = set()
    stack: list[int] = []
    quote: str | None = None
    backtick_start: int | None = None
    escaped = False
    index = 0
    while index < len(masked):
        char = masked[index]
        if escaped:
            if stack or backtick_start is not None:
                protected.add(index)
            escaped = False
            index += 1
            continue
        if char == "\\" and quote != "'":
            if stack or backtick_start is not None:
                protected.add(index)
            escaped = True
            index += 1
            continue
        if quote is not None:
            if stack or backtick_start is not None:
                protected.add(index)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in {"'", '"'}:
            if stack or backtick_start is not None:
                protected.add(index)
            quote = char
            index += 1
            continue
        if char == "`":
            protected.add(index)
            backtick_start = index if backtick_start is None else None
            index += 1
            continue
        if backtick_start is not None:
            protected.add(index)
            index += 1
            continue
        opens_nested = char == "(" and (
            bool(stack) or (index > 0 and masked[index - 1] in "$<>") or index == 0 or masked[index - 1].isspace()
        )
        if opens_nested:
            stack.append(index)
        if stack:
            protected.add(index)
            if char == ")":
                stack.pop()
        index += 1
    return frozenset(protected)


def split_bash_segments(command: str) -> list[str]:
    original = command
    command = mask_heredoc_bodies(command)
    nested = nested_shell_positions(original)
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    compound_depth = 0
    word: list[str] = []
    word_at_command_start = False
    command_start = True

    def finish_word() -> None:
        nonlocal command_start, compound_depth
        token = "".join(word)
        word.clear()
        if not token:
            return
        if word_at_command_start and token in {"for", "while", "until", "if", "case"}:
            compound_depth += 1
        elif word_at_command_start and token in {"done", "fi", "esac"} and compound_depth:
            compound_depth -= 1
        command_start = word_at_command_start and token in {"do", "then", "else", "elif"}

    i = 0
    while i < len(command):
        c = command[i]
        if i in nested:
            buf.append(original[i])
            i += 1
            continue
        if in_single:
            buf.append(c)
            if c == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(c)
            if c == "\\" and i + 1 < len(command) and command[i + 1] in '$`"\\\n':
                buf.append(command[i + 1])
                i += 2
                continue
            if c == '"':
                in_double = False
            i += 1
            continue
        if c == "'":
            in_single = True
            buf.append(c)
            i += 1
            continue
        if c == '"':
            in_double = True
            buf.append(c)
            i += 1
            continue
        if c == "\\" and i + 1 < len(command):
            if command[i + 1] != "\n":
                finish_word()
                command_start = False
            buf.extend((c, command[i + 1]))
            i += 2
            continue
        if c.isalnum() or c == "_":
            if not word:
                word_at_command_start = command_start
            word.append(c)
        else:
            finish_word()
        if c in ("&", "|") and i + 1 < len(command) and command[i + 1] == c:
            segments.append("".join(buf))
            buf = []
            command_start = True
            i += 2
            continue
        if c in (";", "&", "|"):
            segments.append("".join(buf))
            buf = []
            command_start = True
            i += 1
            continue
        if c == "\n" and compound_depth == 0:
            segments.append("".join(buf))
            buf = []
            command_start = True
            i += 1
            continue
        if c == "\n":
            command_start = True
        buf.append(c)
        i += 1
    if buf:
        segments.append("".join(buf))
    return [s.strip() for s in segments if s.strip()]


def skip_env_assignments(tokens: list[str], start: int) -> int:
    i = start
    while i < len(tokens) and ENV_ASSIGN_PATTERN.match(tokens[i]):
        i += 1
    return i
